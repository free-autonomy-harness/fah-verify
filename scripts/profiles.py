#!/usr/bin/env python3
"""Режимы/профили внешней проверки: `site`, `app`, `python`, `bot`.

Контракт общий с `core/verify/profiles.py` (логика портирована копированием,
без кросс-импортов — external verifier независим):

- `mode:` — новый контракт: `site | app | python | bot`. Он приоритетен.
- `profile:`/`profiles:` — обратная совместимость: `static-site` -> `site`,
  `node-app`/`node-vite` -> `app`. Скаляр и список допустимы.
- Если ничего не объявлено — режим определяется по содержимому checkout'а
  (bot > python > app > site).
- Неизвестное имя режима/профиля — ошибка (fail-closed), а не «всё зелёное».

Проверки:
- `site` — статический сайт: структура HTML, локальные ссылки, live-URL.
- `app` — Node/Vite-приложение: `npm ci`, typecheck, unit-тесты, build,
  trusted browser smoke.
- `python` — Python-проект: компиляция, unittest, артефакты, секрет-гигиена.
- `bot` — Python-бот: то же плюс маркеры bot-репозитория и bot-секреты.
"""
from __future__ import annotations

import errno
import json
import os
import re
import shlex
import stat
from pathlib import Path
from typing import Any

from scripts.node_vite import (
    MAX_PACKAGE_JSON_BYTES,
    discover_checks,
    live_browser_check,
    package_metadata,
)
from scripts.static_site import html_pages

# Потолки чтения файлов недоверенного checkout'а: package.json — общий
# MAX_PACKAGE_JSON_BYTES из scripts/node_vite.py; скан bot-маркеров — 4 MiB,
# выровнен с MAX_RESPONSE_BYTES из scripts/stream_lease.py. Читаем limit + 1
# байт; симлинк/не-regular/превышение — OSError (существующий fail-closed
# путь), не unbounded read().
MAX_BOT_SCAN_FILE_BYTES = 4 * 1024 * 1024
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)


def _read_regular_bounded(path: Path, limit: int) -> bytes:
    """Прочитать обычный файл без следования симлинку, <= limit байт."""
    fd = os.open(path, os.O_RDONLY | _NOFOLLOW | getattr(os, "O_NONBLOCK", 0))
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(errno.EINVAL, f"{path.name} is not a regular file")
        if st.st_size > limit:
            raise OSError(errno.EFBIG, f"{path.name} exceeds {limit} bytes")
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            raw = fh.read(limit + 1)
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
    if len(raw) > limit:
        raise OSError(errno.EFBIG, f"{path.name} exceeds {limit} bytes")
    return raw

STATIC_SITE = "static-site"
NODE_APP = "node-app"
# Историческое имя профиля: остаётся валидным синонимом `node-app`.
NODE_VITE = "node-vite"
ALIASES: dict[str, str] = {NODE_VITE: NODE_APP}
KNOWN_PROFILES: tuple[str, ...] = (STATIC_SITE, NODE_APP)

# Универсальные режимы verify. `mode:` — новый контракт, `profile:`
# остаётся обратной совместимостью и маппится на режим.
SITE = "site"
APP = "app"
PYTHON = "python"
BOT = "bot"
PROFILE_TO_MODE: dict[str, str] = {
    STATIC_SITE: SITE,
    NODE_APP: APP,
    NODE_VITE: APP,
}
MODE_TO_PROFILE: dict[str, str] = {SITE: STATIC_SITE, APP: NODE_APP}
KNOWN_MODES: tuple[str, ...] = (SITE, APP, PYTHON, BOT)

VITE_CONFIGS = (
    "vite.config.ts",
    "vite.config.js",
    "vite.config.mts",
    "vite.config.mjs",
)

# Маркеры bot-репозитория (серверный бот, например Telegram-инфлюенсер).
BOT_FILES = ("bot.py", "run_bot.py")
BOT_DIRS = ("bot", "telegram", "discord")
BOT_ENV_RE = re.compile(r"(TELEGRAM|BOT|DISCORD)_(.*_)?(TOKEN|KEY|SECRET)")

# Мусор, который не должен попадать в проверку секретов/маркеров и компиляцию.
SKIP_DIRS = {
    ".git",
    "__pycache__",
    ".pytest_cache",
    "node_modules",
    "dist",
    "build",
    ".next",
    ".turbo",
    "coverage",
}
# Content-скан bot-маркеров: только код/конфиг. README/docs/тесты не делают
# репозиторий ботом (упоминания секретов в текстах и фикстурах — не маркер).
BOT_SCAN_CODE_EXTS = frozenset({
    ".py", ".js", ".mjs", ".cjs", ".jsx", ".ts", ".tsx", ".sh", ".yml", ".yaml", ".toml",
})
BOT_SCAN_SKIP_DIRS = SKIP_DIRS | {"tests", "test", "docs", "doc", "examples"}

# Паттерны hardcoded-секретов для grep (single-quoted через shlex.quote, так
# что кавычки внутри безопасны). Класс значения допускает спецсимволы реальных
# токенов (точки, двоеточия, слэши), а не только [A-Za-z0-9_-]. Кавычка вокруг
# значения ОПЦИОНАЛЬНА: некавыченное присваивание `NVIDIA_API_KEY=nvapi-...`
# раньше ускользало от скана (false negative, аудит F6).
SECRETS_ERE = (
    "(TELEGRAM|DISCORD|NVIDIA|OPENAI|ANTHROPIC)_[A-Z_]*(KEY|TOKEN|SECRET)"
    "[[:space:]]*[:=][[:space:]]*[\"']?[-A-Za-z0-9_.:/+=]{16,}[\"']?"
)
# Полные имена TELEGRAM_BOT_TOKEN/BOT_TOKEN/DISCORD_TOKEN матчатся сами по
# себе (плюс опциональный суффикс _...KEY/TOKEN/SECRET); раньше обязательный
# суффикс `_[A-Z_]*(KEY|TOKEN|SECRET)` съедал полное имя и пропускал
# `TELEGRAM_BOT_TOKEN = '...'` (false negative). Для NVIDIA/OPENAI/ANTHROPIC
# суффикс остаётся обязательным. TELEGRAM/DISCORD + суффикс (например
# `TELEGRAM_API_KEY`, `DISCORD_BOT_TOKEN`) ловятся отдельной альтернацией:
# без неё TELEGRAM_API_KEY в bot-режиме ускользал (P3-a).
BOT_SECRETS_ERE = (
    "((TELEGRAM_BOT_TOKEN|BOT_TOKEN|DISCORD_TOKEN)(_[A-Z_]*(KEY|TOKEN|SECRET))?"
    "|(TELEGRAM|DISCORD)_[A-Z_]*(KEY|TOKEN|SECRET)"
    "|(NVIDIA|OPENAI|ANTHROPIC)_[A-Z_]*(KEY|TOKEN|SECRET))"
    "[[:space:]]*[:=][[:space:]]*[\"']?[-A-Za-z0-9_.:/+=]{16,}[\"']?"
)
# tests/ исключены: dummy-токены в фикстурах — не утечка (FP).
SECRETS_EXCLUDES = (
    "--exclude-dir=.git",
    "--exclude-dir=__pycache__",
    "--exclude-dir=.pytest_cache",
    "--exclude-dir=node_modules",
    "--exclude-dir=dist",
    "--exclude-dir=build",
    "--exclude-dir=tests",
)


def fail_check(name: str, message: str, *, timeout_seconds: int = 60) -> dict[str, Any]:
    """Проверка-заглушка, которая всегда падает с понятным сообщением.

    Fail-closed: задекларированный режим обязан упасть, если окружение
    неполное, а не молча пройти.
    """
    return {
        "name": name,
        "run": f"echo {shlex.quote(message)} >&2; exit 1",
        "timeout_seconds": int(timeout_seconds),
        "fail_guard": True,
    }


def normalize_profile(name: str) -> str:
    """Каноническое имя профиля; неизвестное имя — ошибка (fail-closed)."""
    key = str(name or "").strip()
    key = ALIASES.get(key, key)
    if key not in KNOWN_PROFILES:
        raise RuntimeError(
            f"unknown verification profile {name!r}; known: {', '.join(KNOWN_PROFILES)}"
        )
    return key


def normalize_mode(name: str) -> str:
    """Канонический режим (site|app|python|bot); неизвестное — ошибка.

    Принимает и исторические имена профилей (static-site, node-app,
    node-vite), маппя их через PROFILE_TO_MODE.
    """
    key = str(name or "").strip()
    if key in PROFILE_TO_MODE:
        return PROFILE_TO_MODE[key]
    if key not in KNOWN_MODES:
        raise RuntimeError(
            f"unknown verification mode {name!r}; known: {', '.join(KNOWN_MODES)}"
        )
    return key


def _package(workdir: Path) -> dict[str, Any]:
    """package.json как объект; битый JSON/симлинк/не-regular — fail-closed."""
    path = workdir / "package.json"
    try:
        raw = _read_regular_bounded(path, MAX_PACKAGE_JSON_BYTES)
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise RuntimeError(
            f"cannot detect verification mode: invalid package.json: {exc}"
        ) from exc
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError) as exc:
        # ValueError покрывает JSONDecodeError, не-UTF-8 и int-лимит
        # (огромное число); RecursionError — глубокую вложенность.
        raise RuntimeError(
            f"cannot detect verification mode: invalid package.json: {exc}"
        ) from exc
    if not isinstance(data, dict):
        raise RuntimeError("cannot detect verification mode: package.json must be an object")
    return data


def _package_dependencies(package: dict[str, Any]) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    for field in ("dependencies", "devDependencies"):
        block = package.get(field)
        if block is None:
            continue
        if not isinstance(block, dict):
            raise RuntimeError(
                f"cannot detect verification mode: package.json {field} must be an object"
            )
        merged.update(block)
    return merged


def detect_profile(workdir: Path) -> str:
    """Auto-detect профиля по содержимому checkout'а (историческое API)."""
    package = _package(workdir)
    if not package:
        return STATIC_SITE
    dependencies = _package_dependencies(package)
    has_vite_config = any((workdir / name).exists() for name in VITE_CONFIGS)
    if "vite" in dependencies or has_vite_config:
        return NODE_APP
    return STATIC_SITE


def profile_conflict(workdir: Path, profile: str) -> str:
    """Конфликт явного профиля и содержимого checkout'а ('' — конфликта нет).

    Явный `static-site` на Node/Vite-проекте тихо выключил бы `npm ci`,
    typecheck и unit-тесты — это fail-closed ошибка, а не «уточнение».
    """
    if normalize_profile(profile) != STATIC_SITE:
        return ""
    if detect_profile(workdir) == NODE_APP:
        return (
            "profile static-site is declared, but the checkout looks like a Node/Vite app "
            "(vite in dependencies/devDependencies or vite.config.*) — declare profile node-app"
        )
    return ""


def _has_html(workdir: Path) -> bool:
    # Тот же обход, что у самих site-проверок (html_pages): детект и проверки
    # не расходятся на вложенных HTML.
    return bool(html_pages(Path(workdir)))


def _has_node_vite(workdir: Path) -> bool:
    try:
        package = _package(workdir)
    except RuntimeError:
        # Битый package.json: режим определить нельзя, но auto-detect не должен
        # молча уводить в «сайт». Пробрасываем ошибку.
        raise
    if not package:
        return False
    if "vite" in _package_dependencies(package):
        return True
    return any((workdir / name).exists() for name in VITE_CONFIGS)


def _has_python(workdir: Path) -> bool:
    return any(
        (workdir / name).is_file()
        for name in ("pyproject.toml", "requirements.txt", "requirements.in", "setup.py")
    )


def _has_bot_markers(workdir: Path) -> bool:
    for name in BOT_FILES:
        if (workdir / name).is_file():
            return True
    for name in BOT_DIRS:
        if (workdir / name).is_dir():
            return True
    # Ссылки на bot-секреты в коде/конфигах (без чтения значений — только
    # паттерн). Сканируем точечно: без .git/зависимостей/сборки/тестов/доков,
    # только файлы кода и конфигурации.
    try:
        for path in workdir.rglob("*"):
            if not path.is_file() or path.is_symlink():
                continue
            if path.suffix.lower() not in BOT_SCAN_CODE_EXTS:
                continue
            # Сравниваем относительный путь: workdir может сам лежать под
            # каталогом с именем build/tests/docs (<tmp>/build/repo), и
            # абсолютные parts ложно отбрасывали весь репозиторий.
            try:
                relative = path.relative_to(workdir)
            except ValueError:
                continue
            if any(part in BOT_SCAN_SKIP_DIRS for part in relative.parts[:-1]):
                continue
            try:
                text = _read_regular_bounded(
                    path, MAX_BOT_SCAN_FILE_BYTES
                ).decode("utf-8", errors="ignore")
            except (OSError, UnicodeDecodeError):
                continue
            if BOT_ENV_RE.search(text):
                return True
    except OSError:
        pass
    return False


def detect_mode(workdir: Path) -> str:
    """Автодетект режима по содержимому checkout'а.

    Приоритет: bot > python > app > site. Если ничего не подошло — site
    (без HTML в нестрогом режиме набор проверок пуст).
    """
    workdir = Path(workdir)
    if _has_bot_markers(workdir):
        return BOT
    if _has_python(workdir):
        return PYTHON
    if _has_node_vite(workdir):
        return APP
    if _has_html(workdir):
        return SITE
    return SITE


def resolve_mode(declared_mode: str, declared_profile: str, workdir: Path) -> str:
    """Эффективный режим: `mode:` > `profile:` (алиас) > auto-detect.

    Неизвестное объявленное значение — RuntimeError (fail-closed).
    """
    mode = str(declared_mode or "").strip()
    if mode:
        return normalize_mode(mode)
    profile = str(declared_profile or "").strip()
    if profile:
        return normalize_mode(profile)
    return detect_mode(Path(workdir))


def _helper() -> Path:
    return Path(__file__).with_name("static_site.py")


def static_site_checks(workdir: Path, *, strict: bool = False) -> list[dict[str, Any]]:
    """Проверки статического сайта: структура и локальные ссылки.

    `npm ci` здесь нет и не нужен. В авто-режиме репозиторий без HTML — не
    сайт, проверки не добавляются; при явном режиме отсутствие входной
    страницы — ошибка.
    """
    if not strict and not html_pages(Path(workdir)):
        return []
    helper = shlex.quote(str(_helper()))
    root = shlex.quote(str(workdir))
    strict_flag = " --strict" if strict else ""
    return [
        {
            "name": "static-site-structure",
            "run": f"python3 {helper} --workdir {root} --check structure{strict_flag}",
            "timeout_seconds": 120,
        },
        {
            "name": "static-site-links",
            "run": f"python3 {helper} --workdir {root} --check links",
            "timeout_seconds": 120,
        },
    ]


def node_app_checks(workdir: Path, target_repo: str) -> list[dict[str, Any]]:
    """Полный node-vite набор для Node-приложения.

    Режим объявлен явно, а репозиторий не похож на Node-приложение, —
    ошибка: молча пропустить проверки нельзя (fail-closed).
    """
    if package_metadata(workdir) is None:
        raise RuntimeError(
            "mode app (profile node-app) requires a Node application: package.json with "
            "'vite' in dependencies/devDependencies or a vite.config.* file in repo root"
        )
    return discover_checks(workdir, target_repo)


def _py_sources(workdir: Path) -> list[Path]:
    """Python-файлы для проверки компиляции (без артефактов и зависимостей)."""
    sources: list[Path] = []
    for path in Path(workdir).rglob("*.py"):
        # Symlink может указывать на файл вне checkout'а: не компилируем и
        # не тянем его содержимое в отчёт (как static_site.html_pages).
        if path.is_symlink():
            continue
        try:
            relative = path.relative_to(workdir)
        except ValueError:
            relative = path
        if any(part in SKIP_DIRS for part in relative.parts):
            continue
        sources.append(path)
    return sorted(sources)


# Компиляция пишет .pyc; уводим кэш из checkout'а, чтобы проверка артефактов
# не падала на собственном выводе.
_PYCACHE_PREFIX = "/tmp/fah-verify-pycache"


# Секреты ловим в ИНДЕКСЕ git (как артефакты выше): тесты в том же workdir
# могли переписать app.py и спрятать секрет из рабочего дерева, а в индексе
# (`git show :app.py`) он остаётся. Патч применяется через `git apply
# --index`, так что изменения патча видны. Для не-git workdir (юнит-
# фикстуры) — fallback на grep по дереву.
_SECRETS_GIT_EXCLUDES = (
    ":(exclude,glob)**/.git/**",
    ":(exclude,glob)**/__pycache__/**",
    ":(exclude,glob)**/.pytest_cache/**",
    ":(exclude,glob)**/node_modules/**",
    ":(exclude,glob)**/dist/**",
    ":(exclude,glob)**/build/**",
    ":(exclude,glob)**/tests/**",
)


# .git/config готового checkout'а принадлежит недоверенному target'у: тесты
# в том же workdir могут прописать core.fsmonitor=<hook>. Git исполняет hook
# даже для `grep --cached`/`ls-files`/`write-tree`, и он может подменить
# .git/index на «чистый» прямо во время проверки (fail-open секрет-скана и
# verify-index-integrity). CLI -c перекрывает repo-local config.
GIT_NO_REPO_HOOKS_ARGS: tuple[str, ...] = (
    "-c",
    "core.fsmonitor=false",
    "-c",
    "core.hooksPath=/dev/null",
)
_GIT_NO_REPO_HOOKS = shlex.join(GIT_NO_REPO_HOOKS_ARGS)


def _secrets_run(ere: str) -> str:
    """Скан hardcoded-секретов с безопасным кавычением паттерна (shlex.quote).

    Строчная `-r` (не `-R`): symlink-файлы внутри checkout'а не
    разыменовываются, иначе секрет из файла вне репозитория попадал в отчёт.

    Коды grep/git grep: 0 = найдено (нарушение), 1 = не найдено (ок), 2+ =
    ошибка сканирования. Ошибку нельзя выдавать за «нарушений нет» —
    fail-closed. В git-репозитории сканируется индекс, а не рабочее дерево.
    """
    excludes = " ".join(SECRETS_EXCLUDES)
    git_excludes = " ".join(shlex.quote(item) for item in _SECRETS_GIT_EXCLUDES)
    return (
        "if [ -e .git ]; then "
        "status=0; "
        f"git {_GIT_NO_REPO_HOOKS} grep --cached --text -n -E -e {shlex.quote(ere)} -- . {git_excludes} "
        "|| status=$?; "
        'if [ "$status" -eq 0 ]; then echo "hardcoded secret found"; exit 1; fi; '
        'if [ "$status" -ne 1 ]; then '
        'echo "secret scan failed: git grep exit $status" >&2; exit 1; fi; '
        "else "
        "status=0; "
        f"grep -rInE {shlex.quote(ere)} {excludes} . || status=$?; "
        'if [ "$status" -eq 0 ]; then echo "hardcoded secret found"; exit 1; fi; '
        'if [ "$status" -ne 1 ]; then '
        'echo "secret scan failed: grep exit $status" >&2; exit 1; fi; '
        "fi"
    )


_TESTS_RUN = (
    "out=$(PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -q 2>&1); "
    'status=$?; printf "%s\\n" "$out"; '
    'if printf "%s" "$out" | grep -q "Ran 0 tests"; then '
    'echo "no tests discovered (Ran 0 tests) — fail-closed" >&2; exit 1; fi; '
    'exit "$status"'
)

# Артефакты ловим в ИНДЕКСЕ git (закоммиченные/застейдженные), а не в
# рабочем дереве: compile/tests в том же workdir создают кэши, и любой
# порядок проверок тогда валил бы режим на собственном выводе. Патч
# применяется через `git apply --index`, так что добавленные патчем артефакты
# видны. Для не-git workdir (юнит-фикстуры) — fallback на find по дереву.
_ARTEFACTS_GREP = (
    r"(^|/)(__pycache__|\.pytest_cache)/"
    r"|(^|/)(dist|build)(/|$)|^node_modules(/|$)|\.pyc$"
)
_ARTEFACTS_RUN = (
    "if [ -d .git ]; then "
    f"tracked=$(git {_GIT_NO_REPO_HOOKS} ls-files) || {{ echo \"git ls-files failed\" >&2; exit 1; }}; "
    f"if printf '%s\\n' \"$tracked\" | grep -qE {shlex.quote(_ARTEFACTS_GREP)}; then "
    'echo "generated artefacts are committed (dist/build/node_modules/'
    '__pycache__/.pytest_cache/*.pyc)"; exit 1; fi; '
    "else "
    "test ! -d dist && test ! -d build && test -z \"$(find . "
    "-name .git -prune -o -name node_modules -prune -o "
    '-type d \\( -name __pycache__ -o -name .pytest_cache \\) -print)"; '
    "fi"
)


def _py_checks(mode: str, workdir: Path) -> list[dict[str, Any]]:
    """Общий набор python/bot: компиляция, тесты, артефакты, секреты.

    Только stdlib и содержимое репо — никаких внешних сервисов. Имена проверок
    и сообщения fail-guard'ов строятся от режима: отчёт отличает бота от
    библиотеки.
    """
    workdir = Path(workdir)
    secrets_ere = BOT_SECRETS_ERE if mode == BOT else SECRETS_ERE
    sources = _py_sources(workdir)
    checks: list[dict[str, Any]] = []

    if sources:
        src_list = " ".join(shlex.quote(str(path)) for path in sources)
        checks.append(
            {
                "name": f"{mode}-compile",
                "run": f"PYTHONPYCACHEPREFIX={_PYCACHE_PREFIX} python3 -m py_compile {src_list}",
                "timeout_seconds": 120,
            }
        )
    else:
        checks.append(
            fail_check(
                f"{mode}-compile",
                f"mode {mode}: no Python sources (*.py) to compile",
            )
        )

    if (workdir / "tests").is_dir():
        checks.append(
            {
                "name": f"{mode}-tests",
                "run": _TESTS_RUN,
                "timeout_seconds": 300,
            }
        )
    else:
        checks.append(
            fail_check(
                f"{mode}-tests",
                f"mode {mode}: no tests/ directory — fail-closed, unittest not found",
            )
        )

    checks.append(
        {
            "name": f"{mode}-artefacts",
            "run": _ARTEFACTS_RUN,
            "timeout_seconds": 60,
        }
    )

    checks.append(
        {
            "name": f"{mode}-secrets",
            "run": _secrets_run(secrets_ere),
            "timeout_seconds": 60,
        }
    )
    return checks


def python_checks(workdir: Path) -> list[dict[str, Any]]:
    """Проверки режима python: компиляция, тесты, артефакты, секреты."""
    return _py_checks(PYTHON, workdir)


def bot_checks(workdir: Path) -> list[dict[str, Any]]:
    """Проверки режима bot: компиляция, тесты, артефакты, bot-секреты.

    Бот — серверный Python-проект; токенов в коде быть не должно. Внешние
    сервисы не используются.
    """
    return _py_checks(BOT, workdir)


def profile_checks(
    workdir: Path,
    target_repo: str,
    profile: str,
    *,
    strict: bool = False,
) -> list[dict[str, Any]]:
    """Проверки по имени профиля (историческое API, fail-closed)."""
    name = normalize_profile(profile)
    mode = PROFILE_TO_MODE[name]
    if mode == SITE:
        conflict = profile_conflict(Path(workdir), name)
        if conflict:
            raise RuntimeError(conflict)
        return static_site_checks(workdir, strict=strict)
    return node_app_checks(workdir, target_repo)


def mode_checks(
    workdir: Path,
    target_repo: str,
    mode: str,
    *,
    strict: bool = False,
) -> list[dict[str, Any]]:
    """Проверки по режиму (site|app|python|bot); неизвестный — RuntimeError."""
    name = normalize_mode(mode)
    workdir = Path(workdir)
    if name == SITE:
        conflict = profile_conflict(workdir, STATIC_SITE)
        if conflict:
            raise RuntimeError(conflict)
        return static_site_checks(workdir, strict=strict)
    if name == APP:
        return node_app_checks(workdir, target_repo)
    if name == PYTHON:
        return python_checks(workdir)
    return bot_checks(workdir)


def manifest_mode(manifest: dict[str, Any]) -> str:
    """Режим, объявленный полем `mode:` манифеста ('' — не объявлен)."""
    return str(manifest.get("mode") or "").strip()


def manifest_profiles(manifest: dict[str, Any]) -> list[str]:
    """Профили манифеста (`profile:` и/или `profiles:`) без канонизации."""
    names: list[str] = []
    declared = str(manifest.get("profile") or "").strip()
    if declared:
        names.append(declared)
    for item in manifest.get("profiles") or []:
        name = str(item).strip()
        if name and name not in names:
            names.append(name)
    return names


def modes_from_manifest(manifest: dict[str, Any]) -> list[str]:
    """Режимы манифеста: явный `mode:` приоритетен, иначе профили-алиасы.

    Возвращает список режимов; неизвестное значение — RuntimeError.
    """
    mode = manifest_mode(manifest)
    if mode:
        return [normalize_mode(mode)]
    modes: list[str] = []
    for name in manifest_profiles(manifest):
        resolved = normalize_mode(name)
        if resolved not in modes:
            modes.append(resolved)
    return modes


def static_live_check(live_url: str) -> dict[str, Any]:
    """Проверка опубликованной статической страницы (HTTP, без браузера)."""
    helper = shlex.quote(str(_helper()))
    return {
        "name": "static-site-live",
        "run": f"python3 {helper} --live-url {shlex.quote(live_url)}",
        "timeout_seconds": 300,
    }


__all__ = [
    "ALIASES",
    "APP",
    "BOT",
    "GIT_NO_REPO_HOOKS_ARGS",
    "KNOWN_MODES",
    "KNOWN_PROFILES",
    "MODE_TO_PROFILE",
    "NODE_APP",
    "NODE_VITE",
    "PROFILE_TO_MODE",
    "PYTHON",
    "SITE",
    "STATIC_SITE",
    "bot_checks",
    "detect_mode",
    "detect_profile",
    "fail_check",
    "live_browser_check",
    "manifest_mode",
    "manifest_profiles",
    "mode_checks",
    "modes_from_manifest",
    "node_app_checks",
    "normalize_mode",
    "normalize_profile",
    "profile_checks",
    "profile_conflict",
    "python_checks",
    "resolve_mode",
    "static_live_check",
    "static_site_checks",
]
