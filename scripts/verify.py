#!/usr/bin/env python3
"""Внешняя проверка патча: независима от core, ставит status external/verify.

Три фазы (hardening H2/H3) — код target'а никогда не исполняется в одном
процессе или job'е с ``TARGET_TOKEN``:

1. ``prepare`` (доверенный job, есть ``TARGET_TOKEN``): клонирует target на
   base SHA, применяет патч агента в отдельный workdir и пишет
   ``metadata.json``. Код target'а здесь только раскладывается по файлам,
   но не исполняется.
2. ``run-checks`` (job без секретов): читает metadata и workdir, гоняет
   проверки. Head SHA и токен сюда не передаются: head SHA живёт в
   metadata-файле, а не в argv/env процесса, который запускает проверки.
3. ``post-status`` (доверенный job, есть ``TARGET_TOKEN``): читает report
   (или fallback-координаты) и ставит ``external/verify``.

Одношаговый режим удалён: workflow не должен иметь процесс, который
одновременно исполняет недоверенные проверки и держит токен.
"""
from __future__ import annotations

import argparse
import base64
import errno
import hashlib
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.node_vite import live_browser_check  # noqa: E402
from scripts.profiles import (  # noqa: E402
    APP,
    GIT_NO_REPO_HOOKS_ARGS,
    MODE_TO_PROFILE,
    SITE,
    mode_checks,
    resolve_mode,
    static_live_check,
)

METADATA_FILE = "metadata.json"
REPORT_FILE = "verify-report.json"
WORK_DIR = "work"
STATUS_CONTEXT = "external/verify"
METADATA_VERSION = 1

_EXACT_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_REPO_FULL_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_OUTPUT_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]*$")

DEFAULT_CHECK_TIMEOUT = 600
DEFAULT_BUDGET_SECONDS = 0  # 0 = без общего deadline (только per-check timeout)
DEFAULT_BUDGET_RESERVE_SECONDS = 0
MAX_DETAIL_CHARS = 1000
# Потолок чтения repo-owned operator-конфига checks.yml: реальный файл
# ~4 КБ; 256 КиБ с большим запасом выровнен с MAX_CONFIG_BYTES из
# scripts/review_streams.py (и MAX_MANIFEST_BYTES манифестов). Читаем
# limit + 1 байт; превышение/симлинк/не-regular — OSError (существующий
# путь ошибки чтения конфига), не unbounded read().
MAX_CONFIG_BYTES = 256 * 1024
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)


def _read_config_text(path: Path, limit: int | None = None) -> str:
    """Прочитать обычный UTF-8 operator-конфиг без следования симлинку."""
    if limit is None:
        limit = MAX_CONFIG_BYTES
    fd = os.open(
        path, os.O_RDONLY | _NOFOLLOW | getattr(os, "O_NONBLOCK", 0)
    )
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
    return raw.decode("utf-8")

# Helper-скрипты, которые verifier исполняет в workdir target'а: тесты
# target'а работают под тем же uid и могли бы их перезаписать. Снимок их
# sha256 берётся при импорте (до исполнения кода target'а) и сверяется после
# всех проверок; подмена — fail-closed.
_TRUSTED_HELPER_FILES = (
    ROOT / "scripts" / "static_site.py",
    ROOT / "scripts" / "node_vite_smoke.cjs",
)


def _helper_digests() -> dict[str, str]:
    digests: dict[str, str] = {}
    for path in _TRUSTED_HELPER_FILES:
        try:
            digests[str(path)] = hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError as exc:
            digests[str(path)] = f"error:{exc}"
    return digests


_INITIAL_HELPER_DIGESTS = _helper_digests()


def _tampered_helpers() -> list[str]:
    current = _helper_digests()
    keys = set(_INITIAL_HELPER_DIGESTS) | set(current)
    return sorted(
        key for key in keys
        if current.get(key) != _INITIAL_HELPER_DIGESTS.get(key)
    )


def redacted_cmd_prefix(cmd: list[str]) -> str:
    """Префикс argv для сообщения об ошибке без секретов.

    git-команды с auth несут в argv заголовок
    ``http.https://github.com/.extraheader=AUTHORIZATION: basic <base64>``
    (см. ``git_auth_args``): base64 тривиально декодируется в токен, поэтому
    такие элементы в сообщение не печатаются никогда. Если срез задел
    секретный элемент — показываем только исполняемый файл и ``[REDACTED]``.
    """
    parts: list[str] = []
    redacted = False
    for arg in cmd[:3]:
        low = arg.lower()
        if "extraheader" in low or "authorization" in low:
            parts.append("[REDACTED]")
            redacted = True
        else:
            parts.append(arg)
    if not redacted:
        return " ".join(parts)
    if parts[0] == "[REDACTED]":
        return "[REDACTED]"
    return f"{parts[0]} [REDACTED]"


def run(
    cmd: list[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        cmd,
        cwd=str(cwd) if cwd else None,
        env=env,
        text=True,
        capture_output=True,
    )
    if check and proc.returncode != 0:
        raise RuntimeError(
            f"command failed ({proc.returncode}): {redacted_cmd_prefix(cmd)} ...: "
            f"{(proc.stderr or proc.stdout or '')[-MAX_DETAIL_CHARS:]}"
        )
    return proc


def load_checks(path: Path, target: str) -> list[dict[str, Any]]:
    import yaml

    data = yaml.safe_load(_read_config_text(path)) or {}
    targets = data.get("targets") or {}
    if not isinstance(targets, dict):
        raise RuntimeError("checks.yml: targets must be a mapping of target -> list")
    profiles = data.get("profiles") or {}
    if not isinstance(profiles, dict):
        raise RuntimeError(
            "checks.yml: profiles must be a mapping of target -> profile"
        )
    modes = data.get("modes") or {}
    if not isinstance(modes, dict):
        raise RuntimeError("checks.yml: modes must be a mapping of target -> mode")
    checks = targets.get(target)
    if checks is None:
        # Target без собственных shell-проверок (например, fain/lab):
        # объявлен в profiles:/modes: — получает baseline readme-exists, а
        # реальные проверки добавляет режим (mode_checks). Целиком
        # неизвестный target (ни в targets, ни в profiles, ни в modes) —
        # fail-closed: раньше baseline пропускал репозиторий без единой
        # проверки (ok=True).
        if target not in profiles and target not in modes:
            raise RuntimeError(
                f"unknown target {target!r}: "
                f"not declared in targets/profiles/modes of {path}"
            )
        return [
            {
                "name": "readme-exists",
                "run": "test -s README.md",
                "timeout_seconds": 60,
            }
        ]
    if not isinstance(checks, list):
        raise RuntimeError(f"checks for target {target!r} must be a list")
    return checks


def load_profile(path: Path, target: str) -> str:
    """Явный профиль target'а из checks.yml (историческая секция `profiles`).

    Пустая строка — профиль не объявлен, verifier определит режим по checkout'у.
    Неизвестное имя профиля — ошибка (fail-closed), а не «всё зелёное».
    """
    import yaml

    data = yaml.safe_load(_read_config_text(path)) or {}
    profiles = data.get("profiles") or {}
    if not isinstance(profiles, dict):
        raise RuntimeError("checks.yml: profiles must be a mapping of target -> profile")
    value = profiles.get(target)
    if value is None:
        return ""
    return str(value).strip()


def load_mode(path: Path, target: str) -> str:
    """Явный режим target'а из checks.yml (секция `modes`).

    `mode:` — новый контракт (site|app|python|bot) и приоритетен над
    `profiles:`. Пустая строка — режим не объявлен.
    """
    import yaml

    data = yaml.safe_load(_read_config_text(path)) or {}
    modes = data.get("modes") or {}
    if not isinstance(modes, dict):
        raise RuntimeError("checks.yml: modes must be a mapping of target -> mode")
    value = modes.get(target)
    if value is None:
        return ""
    return str(value).strip()


# --------------------------------------------------------------- coordinates
def normalize_target_repo(raw: str, *, default_owner: str = "") -> str:
    """``owner/name`` из полного или bare-имени; иначе fail-closed.

    Bare-имя (``target-name``) нормализуется владельцем текущего репозитория
    (``--target-owner`` или ``GITHUB_REPOSITORY_OWNER``). Без известного
    владельца bare-имя отклоняется, а не угадывается.
    """
    original = str(raw or "")
    text = original.strip()
    if not text or text != original or "\n" in text or "\r" in text:
        raise RuntimeError(f"invalid target_repo {raw!r}")
    if "/" not in text:
        owner = str(
            default_owner or os.environ.get("GITHUB_REPOSITORY_OWNER", "")
        ).strip()
        if not owner:
            raise RuntimeError(
                f"cannot normalize bare target_repo {text!r}: repository owner is unknown"
            )
        text = f"{owner}/{text}"
    if not _REPO_FULL_NAME_RE.fullmatch(text):
        raise RuntimeError(f"target_repo must be owner/name, got {raw!r}")
    owner, name = text.split("/", 1)
    if owner in (".", "..") or name in (".", ".."):
        raise RuntimeError(f"invalid target_repo {raw!r}")
    if len(owner) > 39 or len(name) > 100:
        raise RuntimeError(f"target_repo is too long: {raw!r}")
    return text


def git_auth_args(token: str) -> list[str]:
    auth = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    return [
        "-c",
        f"http.https://github.com/.extraheader=AUTHORIZATION: basic {auth}",
    ]


# В git не передаём всё окружение (TARGET_TOKEN, GITHUB_TOKEN, HEAD_SHA,
# GITHUB_OUTPUT и т.п.): только то, без чего не работают git/тесты и
# git-конфиг origin'а в тестах. GIT_CONFIG_COUNT/KEY/VALUE и CA-bundle
# (CURL_CA_BUNDLE/REQUESTS_CA_BUNDLE) сознательно не в allowlist: для
# стандартных раннеров они не нужны; при нестандартном CA добавить явно.
_GIT_ENV_ALLOW = (
    "PATH",
    "HOME",
    "LANG",
    "LC_ALL",
    "TMPDIR",
    "GIT_CONFIG_GLOBAL",
    "GIT_CONFIG_SYSTEM",
    "GIT_AUTHOR_NAME",
    "GIT_AUTHOR_EMAIL",
    "GIT_COMMITTER_NAME",
    "GIT_COMMITTER_EMAIL",
    "GIT_SSH_COMMAND",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "no_proxy",
)


def _git_env() -> dict[str, str]:
    env = {
        key: os.environ[key] for key in _GIT_ENV_ALLOW if key in os.environ
    }
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


# -------------------------------------------------------------------- prepare
def _write_json_private(
    path: Path,
    payload: dict[str, Any],
    *,
    contain_in: Path | None = None,
) -> None:
    """JSON-файл с правами 0600 (координаты не читаются чужими процессами).

    Запись атомарная: уникальный tmp внутри каталога назначения создаётся
    O_CREAT|O_EXCL|O_NOFOLLOW (0600) и подменяет цель через os.replace.
    Симлинк ``verify-report.json -> victim`` не разыменовывается: victim не
    перезаписывается и chmod не уходит по ссылке — подменяется сама ссылка.
    ``contain_in`` (если задан) запрещает запись за пределы prepared-каталога.
    """
    path = Path(path)
    if contain_in is not None:
        root = Path(contain_in).resolve()
        parent = path.parent.resolve()
        try:
            parent.relative_to(root)
        except ValueError:
            raise RuntimeError(
                f"refusing to write {path} outside prepared dir {root}"
            ) from None
        if not path.name or path.name in (".", ".."):
            raise RuntimeError(f"refusing unsafe output file name: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    parent = path.parent
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_NOFOLLOW", 0)
    )
    fd: int | None = None
    tmp: Path | None = None
    for _ in range(100):
        candidate = parent / (
            f".{path.name}.tmp-{os.getpid()}-{os.urandom(8).hex()}"
        )
        try:
            fd = os.open(str(candidate), flags, 0o600)
        except FileExistsError:
            continue
        tmp = candidate
        break
    if fd is None or tmp is None:
        raise RuntimeError(f"cannot create temporary file next to {path}")
    try:
        # fchmod по открытому fd: не следует по симлинку (fd уже O_NOFOLLOW).
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fd = None
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(str(tmp), str(path))
        tmp = None
    finally:
        if fd is not None:
            os.close(fd)
        if tmp is not None:
            try:
                tmp.unlink()
            except FileNotFoundError:
                pass


_MAX_JSON_FILE_BYTES = 4 * 1024 * 1024


def _read_json(path: Path) -> dict[str, Any]:
    try:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(path), flags)
    except FileNotFoundError:
        return {}
    except OSError as exc:
        # Каталог вместо файла (подмена отчёта), симлинк/ELOOP и прочие
        # IO-ошибки: это отсутствие валидного отчёта, а не падение шага.
        raise RuntimeError(f"cannot read {path}: {exc}") from exc
    try:
        with os.fdopen(fd, "rb") as fh:
            raw = fh.read(_MAX_JSON_FILE_BYTES + 1)
    except OSError as exc:
        raise RuntimeError(f"cannot read {path}: {exc}") from exc
    if len(raw) > _MAX_JSON_FILE_BYTES:
        raise RuntimeError(
            f"cannot read {path}: file exceeds {_MAX_JSON_FILE_BYTES} bytes"
        )
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError) as exc:
        # ValueError покрывает JSONDecodeError, не-UTF-8 и int-лимит
        # (огромное число); RecursionError — глубокую вложенность.
        raise RuntimeError(f"invalid JSON in {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise RuntimeError(f"{path} must contain a JSON object")
    return data


def prepare_target(
    *,
    artifact_dir: Path,
    target: str,
    target_repo: str,
    prepared_dir: Path,
    head_sha: str,
    token: str,
    skip_patch: bool = False,
    profile: str = "",
    mode: str = "",
    live_url: str = "",
    target_owner: str = "",
) -> dict[str, Any]:
    """Фаза 1: checkout target на base SHA + патч. Код target'а не исполняется."""
    if not token:
        raise RuntimeError("TARGET_TOKEN is required for prepare")
    repo = normalize_target_repo(target_repo, default_owner=target_owner)
    if not _EXACT_SHA_RE.fullmatch(str(head_sha or "")):
        raise RuntimeError(
            f"head_sha must be an exact 40-character lowercase SHA, got {head_sha!r}"
        )
    if not str(target or "").strip():
        raise RuntimeError("target is required")

    artifact = Path(artifact_dir).resolve()
    prepared = Path(prepared_dir).resolve()
    if prepared.exists():
        shutil.rmtree(prepared)
    prepared.mkdir(parents=True)

    base_sha = head_sha
    patch = artifact / "patch.diff"
    if not skip_patch:
        meta = _read_json(artifact / "meta.json")
        if not meta.get("base_sha"):
            raise RuntimeError("meta.json has no base_sha")
        base_sha = str(meta["base_sha"])
        if not _EXACT_SHA_RE.fullmatch(base_sha):
            raise RuntimeError(f"meta.json base_sha is not an exact SHA: {base_sha!r}")
        if not patch.is_file() or patch.stat().st_size == 0:
            raise RuntimeError("patch.diff is missing or empty")

    # mkdtemp: предсказуемый путь в общем RUNNER_TEMP был бы symlink/collision
    # вектором (L8). Права каталога проверяются ниже.
    work = Path(tempfile.mkdtemp(prefix="fah-verify-target-", dir=prepared))
    env = _git_env()
    run(["git", "init", "-q", str(work)], env=env)
    run(
        ["git", "-C", str(work), "remote", "add", "origin",
         f"https://github.com/{repo}.git"],
        env=env,
    )

    # Shallow init+fetch вместо полного clone (L9): тянем только base SHA.
    auth = git_auth_args(token)
    fetched = run(
        ["git", *auth, "-C", str(work), "fetch", "--depth=1", "origin", base_sha],
        env=env,
        check=False,
    )
    if fetched.returncode == 0:
        checkout = run(
            ["git", "-C", str(work), "checkout", "--detach", "FETCH_HEAD"],
            env=env,
            check=False,
        )
    else:
        # Старый base может быть недостижим для shallow-запроса: честный
        # fallback на полный fetch, затем checkout точного SHA.
        full = run(
            ["git", *auth, "-C", str(work), "fetch", "origin"],
            env=env,
            check=False,
        )
        checkout = run(
            ["git", "-C", str(work), "checkout", "--detach", base_sha],
            env=env,
            check=False,
        )
        if full.returncode != 0 or checkout.returncode != 0:
            raise RuntimeError(
                "cannot checkout target base SHA "
                f"{base_sha}: {(fetched.stderr or fetched.stdout or '')[-MAX_DETAIL_CHARS:]}"
            )
    if checkout.returncode != 0:
        raise RuntimeError(
            f"cannot checkout target base SHA {base_sha}: "
            f"{(checkout.stderr or checkout.stdout or '')[-MAX_DETAIL_CHARS:]}"
        )

    if not skip_patch:
        base_tree = run(
            ["git", "-C", str(work), "rev-parse", "HEAD^{tree}"], env=env
        ).stdout.strip()
        applied = run(
            ["git", *auth, "-C", str(work), "apply", "--index", "--binary",
             "--exclude=harness-state.json", str(patch)],
            env=env,
            check=False,
        )
        if applied.returncode != 0:
            raise RuntimeError(
                f"patch does not apply: {(applied.stderr or applied.stdout or '')[-MAX_DETAIL_CHARS * 2:]}"
            )
        # Патч мог примениться «успешно», не изменив ни одного байта индекса
        # (например, только исключённый harness-state.json). Это не проверка:
        # (L12) fail-closed, а не зелёный статус на пустом изменении.
        index_tree = run(["git", "-C", str(work), "write-tree"], env=env).stdout.strip()
        if not index_tree or index_tree == base_tree:
            raise RuntimeError(
                "patch applied but changed nothing: index tree equals base tree"
            )

    metadata = {
        "version": METADATA_VERSION,
        "target": str(target),
        "target_repo": repo,
        "head_sha": head_sha,
        "base_sha": base_sha,
        "run_mode": "ref" if skip_patch else "patch",
        "skip_patch": bool(skip_patch),
        "profile": str(profile or ""),
        "mode": str(mode or ""),
        "live_url": str(live_url or ""),
        "work_dir": work.name,
    }
    _write_json_private(prepared / METADATA_FILE, metadata, contain_in=prepared)
    return metadata


# ---------------------------------------------------------------- run-checks
def _budget_seconds(explicit: int | None) -> int:
    if explicit is not None:
        return max(0, int(explicit))
    raw = os.environ.get("VERIFY_BUDGET_SECONDS", "")
    if not raw.strip():
        return DEFAULT_BUDGET_SECONDS
    if not re.fullmatch(r"[0-9]+", raw.strip()):
        raise RuntimeError(f"invalid VERIFY_BUDGET_SECONDS {raw!r}: expected integer")
    return int(raw.strip())


# Раннер тестов, не исполнивший ни одного теста, ничего не проверил, поэтому
# нулевой код возврата не должен давать зелёный статус (fail-closed). Строки
# line-anchored: обычные проверки такие сводки не печатают, а вывод grep'а по
# исходникам начинается с имени файла, а не с маркера.
_EMPTY_TEST_RUN_RE = re.compile(
    r"(?m)^\s*(?:Ran 0 tests\b|no tests ran\b|No tests found\b|"
    r"0 passing\b|0 examples\b)"
)


def empty_test_run(output: str) -> str:
    """Маркер пустого прогона тестов в выводе проверки ('' если нет)."""
    match = _EMPTY_TEST_RUN_RE.search(output or "")
    return match.group(0).strip() if match else ""


def _git_index_tree(work: Path) -> str:
    """SHA дерева индекса workdir'а ('' если не git/ошибка).

    Снимок до исполнения проверок: недоверенные тесты под тем же uid не
    должны незаметно переписать индекс (`git add` чистого app.py), спрятав
    секрет из git-скана.
    """
    if not (work / ".git").exists():
        return ""
    try:
        # .git/config недоверенного workdir'а может задать core.fsmonitor
        # hook: git исполняет его и для write-tree, а hook способен подменить
        # index так, что снимок индекса до/после проверок совпадёт.
        proc = subprocess.run(
            [
                "git",
                *GIT_NO_REPO_HOOKS_ARGS,
                "-C", str(work),
                "write-tree",
            ],
            text=True,
            capture_output=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    if proc.returncode != 0:
        return ""
    return proc.stdout.strip()


def _kill_process_group(proc: subprocess.Popen[str]) -> None:
    """SIGKILL всей группе процессов проверки.

    ``start_new_session=True`` делает pgid равным pid, поэтому группа
    убивается и после того, как лидер уже перевен (``getpgid`` на мёртвом
    pid падает, а ``killpg(pid)`` находит оставшихся потомков).
    """
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        try:
            proc.kill()
        except OSError:
            pass


def run_check(
    command: str,
    *,
    cwd: Path,
    env: dict[str, str],
    timeout: int,
) -> tuple[bool, str]:
    """Запустить проверку в отдельной process group и убить её целиком.

    ``subprocess.run(timeout=)`` убивает только bash, оставляя npm/node/
    playwright-потомков жить (M6). Отдельная сессия + killpg гарантирует, что
    умирает вся группа — и по таймауту, и после обычного завершения проверки
    (фоновый потомок не должен пережить возврат и дописать маркер/файл).

    Shell непрофильный: ``--noprofile --norc`` не читает ``~/.bash_profile``
    и ``~/.bashrc`` из (изолированного) HOME, которые могли быть записаны
    недоверенными тестами target'а.

    Код возврата 0 недостаточен: если тестовый раннер сообщает, что исполнил
    ноль тестов (``Ran 0 tests`` и аналоги), проверка считается failed с
    явной причиной.
    """
    proc = subprocess.Popen(
        ["bash", "--noprofile", "--norc", "-c", command],
        cwd=str(cwd),
        env=env,
        text=True,
        encoding="utf-8",
        # Код target'а может печатать не-UTF-8 байты: без errors="replace"
        # communicate() падал сырым UnicodeDecodeError вместо failed-check.
        errors="replace",
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    try:
        try:
            stdout, stderr = proc.communicate(timeout=max(1, int(timeout)))
        except subprocess.TimeoutExpired:
            _kill_process_group(proc)
            try:
                stdout, stderr = proc.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                stdout, stderr = "", ""
            return False, f"timeout after {timeout}s (process group killed)"
    finally:
        _kill_process_group(proc)
    if proc.returncode == 0:
        empty = empty_test_run(f"{stdout or ''}\n{stderr or ''}")
        if empty:
            return False, (
                f"empty test run: {empty!r} in output "
                "(the check executed no tests)"
            )
        return True, ""
    detail = (stderr or stdout or "").strip()
    return False, detail[-MAX_DETAIL_CHARS:]


def _check_env(target: str, *, home: Path | str | None = None) -> dict[str, str]:
    """Минимальное окружение проверок: без токенов, head SHA и output-файлов.

    HOME изолирован (временный каталог, а не реальный HOME раннера): иначе
    недоверенные тесты target'а могли бы оставить ``~/.bash_profile``
    (например, ``grep() { return 1; }``) и обмануть последующие проверки.
    """
    if home is None:
        home = Path(tempfile.mkdtemp(prefix="fah-verify-home-"))
    home_path = Path(home)
    home_path.mkdir(parents=True, exist_ok=True)
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(home_path),
        "LANG": os.environ.get("LANG", "C.UTF-8"),
        "CI": "1",
        "HARNESS_TARGET": target,
        "RUNNER_TEMP": os.environ.get("RUNNER_TEMP", "/tmp"),
    }


def run_target_checks(
    *,
    prepared_dir: Path,
    checks_path: Path,
    report_path: Path | None = None,
    budget_seconds: int | None = None,
) -> dict[str, Any]:
    """Фаза 2: проверки без токена. Head SHA читается из metadata-файла."""
    prepared = Path(prepared_dir).resolve()
    metadata = _read_json(prepared / METADATA_FILE)
    if not metadata:
        raise RuntimeError(f"{METADATA_FILE} is missing from prepared checkout")
    head_sha = str(metadata.get("head_sha") or "")
    target = str(metadata.get("target") or "")
    target_repo = str(metadata.get("target_repo") or "")
    if not _EXACT_SHA_RE.fullmatch(head_sha):
        raise RuntimeError("metadata has no exact head_sha")
    if not target or not target_repo:
        raise RuntimeError("metadata has no target/target_repo")
    work_name = str(metadata.get("work_dir") or WORK_DIR)
    work_candidate = Path(work_name)
    if (
        not work_name
        or work_candidate.is_absolute()
        or work_candidate.name != work_name
        or work_name in (".", "..")
    ):
        raise RuntimeError(f"invalid work_dir in metadata: {work_name!r}")
    work_raw = prepared / work_name
    work = work_raw.resolve()
    if work.parent != prepared:
        raise RuntimeError(
            f"work_dir escapes prepared dir: {work_name!r}"
        )
    if work_raw.is_symlink():
        raise RuntimeError(
            f"work_dir must not be a symlink: {work_name!r}"
        )
    if not work.is_dir():
        raise RuntimeError(f"prepared workdir is missing: {work}")

    checks_path = Path(checks_path)
    checks = load_checks(checks_path, target)
    declared_mode = str(metadata.get("mode") or "") or load_mode(checks_path, target)
    declared_profile = str(metadata.get("profile") or "") or load_profile(
        checks_path, target
    )
    mode = resolve_mode(declared_mode, declared_profile, work)
    explicit = bool(declared_mode or declared_profile)
    checks.extend(mode_checks(work, target_repo, mode, strict=explicit))

    live_url = str(metadata.get("live_url") or "")
    if live_url:
        if not metadata.get("skip_patch"):
            raise RuntimeError("--live-url requires --skip-patch")
        if mode == SITE:
            checks.append(static_live_check(live_url))
        elif mode == APP:
            checks.append(live_browser_check(work, target_repo, live_url))
        else:
            raise RuntimeError(f"--live-url is not supported for mode {mode!r}")
    if not checks:
        raise RuntimeError(f"no verification checks discovered for {target_repo}")

    budget = _budget_seconds(budget_seconds)
    reserve = DEFAULT_BUDGET_RESERVE_SECONDS
    deadline = time.monotonic() + budget if budget > 0 else None
    home = Path(tempfile.mkdtemp(prefix="fah-verify-home-", dir=prepared))
    env = _check_env(target, home=home)
    index_tree = _git_index_tree(work)
    results: list[dict[str, Any]] = []
    try:
        for check in checks:
            name = str(check["name"])
            timeout = int(check.get("timeout_seconds") or DEFAULT_CHECK_TIMEOUT)
            if deadline is not None:
                remaining = int(deadline - time.monotonic() - reserve)
                if remaining <= 0:
                    # Общий deadline: не начинаем новые проверки, фиксируем отказ.
                    results.append(
                        {
                            "name": "verify-deadline",
                            "ok": False,
                            "error": f"verification deadline exceeded ({budget}s)",
                        }
                    )
                    break
                timeout = min(timeout, remaining)
            passed, detail = run_check(
                str(check["run"]), cwd=work, env=env, timeout=timeout
            )
            results.append(
                {"name": name, "ok": passed, "error": None if passed else detail}
            )
    finally:
        shutil.rmtree(home, ignore_errors=True)

    after_tree = _git_index_tree(work)
    if after_tree != index_tree:
        results.append(
            {
                "name": "verify-index-integrity",
                "ok": False,
                "error": (
                    "prepared git index changed during checks "
                    f"(before={index_tree or '<missing>'} after={after_tree or '<missing>'})"
                ),
            }
        )

    tampered = _tampered_helpers()
    if tampered:
        results.append(
            {
                "name": "verify-helpers-integrity",
                "ok": False,
                "error": (
                    "verifier helper files were modified during checks: "
                    + ", ".join(tampered)
                ),
            }
        )

    ok = bool(results) and all(item["ok"] for item in results)
    report = {
        "ok": ok,
        "target": target,
        "target_repo": target_repo,
        "base_sha": str(metadata.get("base_sha") or ""),
        "head_sha": head_sha,
        "run_mode": str(metadata.get("run_mode") or ""),
        "mode": mode,
        "profile": MODE_TO_PROFILE.get(mode, ""),
        "budget_seconds": budget,
        "checks": results,
    }
    if report_path:
        _write_json_private(Path(report_path), report)
    else:
        _write_json_private(
            prepared / REPORT_FILE, report, contain_in=prepared
        )
    return report


# ---------------------------------------------------------------- post-status
def _write_output(name: str, value: str) -> None:
    """Безопасная запись $GITHUB_OUTPUT (без переводов строк)."""
    output_path = os.environ.get("GITHUB_OUTPUT")
    if not output_path:
        return
    text = str(value)
    if not _OUTPUT_NAME_RE.fullmatch(name) or "\n" in text or "\r" in text:
        print(
            f"verify: refusing unsafe GITHUB_OUTPUT {name}={text!r}",
            file=sys.stderr,
        )
        return
    try:
        with open(output_path, "a", encoding="utf-8") as fh:
            fh.write(f"{name}={text}\n")
    except OSError as exc:
        print(f"verify: cannot write GITHUB_OUTPUT: {exc}", file=sys.stderr)


_STDLIB_URLOPEN = urllib.request.urlopen
_MAX_RESPONSE_BYTES = 4 * 1024 * 1024


def _origin(url: str) -> tuple[str, str, int | None]:
    try:
        parts = urllib.parse.urlsplit(url)
        port = parts.port
    except ValueError:
        return ("", "", None)
    scheme = parts.scheme.lower()
    if port is None:
        if scheme == "https":
            port = 443
        elif scheme == "http":
            port = 80
    return (scheme, (parts.hostname or "").lower(), port)


class _SameOriginRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Не следовать cross-origin редиректам: Bearer не уходит на чужой хост."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        if _origin(resolved) != _origin(req.full_url):
            return None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_HTTP_OPENER = urllib.request.build_opener(_SameOriginRedirectHandler())


def _urlopen(request: urllib.request.Request, *, timeout: float):
    urlopen = urllib.request.urlopen
    if urlopen is not _STDLIB_URLOPEN:
        return urlopen(request, timeout=timeout)
    return _HTTP_OPENER.open(request, timeout=timeout)


def _read_limited(resp: Any, limit: int) -> bytes:
    """Прочитать тело ответа не больше limit (+1 для детекта превышения)."""
    try:
        return resp.read(limit + 1)
    except TypeError:
        # Фейки в тестах определяют read() без аргумента.
        data = resp.read()
        return data if isinstance(data, (bytes, bytearray)) else bytes(data or b"")


def set_status(
    token: str,
    repo: str,
    sha: str,
    state: str,
    description: str,
    url: str | None,
) -> None:
    payload: dict[str, str] = {
        "state": state,
        "context": STATUS_CONTEXT,
        "description": description[:140],
    }
    if url:
        payload["target_url"] = url
    req = urllib.request.Request(
        f"https://api.github.com/repos/{repo}/statuses/{sha}",
        data=json.dumps(payload).encode(),
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
            "User-Agent": "fah-verify",
            "X-GitHub-Api-Version": "2022-11-28",
        },
        method="POST",
    )
    try:
        with _urlopen(req, timeout=30) as resp:
            body = _read_limited(resp, _MAX_RESPONSE_BYTES)
        if len(body) > _MAX_RESPONSE_BYTES:
            raise RuntimeError(
                f"cannot set status: response exceeds {_MAX_RESPONSE_BYTES} bytes"
            )
    except urllib.error.HTTPError as exc:
        try:
            error_body = exc.read(300)
        except Exception:  # noqa: BLE001 — тело ошибки не должно ломать fail-closed
            error_body = b""
        raise RuntimeError(
            f"cannot set status: {exc.code} {error_body!r}"
        ) from exc


# Потолок чтения файла head SHA (fallback-координата статуса): выровнен с
# MAX_STATUS_RESPONSE_BYTES из scripts/post_verify_status.py (#102) и
# MAX_RESPONSE_BYTES из scripts/stream_lease.py (4 MiB). Читаем limit + 1
# байт; превышение — тот же fail-closed RuntimeError, что и неверный SHA.
MAX_SHA_FILE_BYTES = 4 * 1024 * 1024


def _read_sha_file(path: Path | None) -> str:
    if not path:
        return ""
    # O_NOFOLLOW: путь приходит из RUNNER_TEMP, подмена файла симлинком не
    # должна утащить чтение за пределы доверенного входа (как в #102).
    try:
        fd = os.open(
            Path(path),
            os.O_RDONLY
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_NONBLOCK", 0),
        )
    except FileNotFoundError:
        return ""
    with os.fdopen(fd, "rb") as fh:
        raw = fh.read(MAX_SHA_FILE_BYTES + 1)
    if len(raw) > MAX_SHA_FILE_BYTES:
        raise RuntimeError(
            f"head SHA file {path} exceeds {MAX_SHA_FILE_BYTES} bytes"
        )
    try:
        text = raw.decode("utf-8").strip()
    except UnicodeDecodeError as exc:
        raise RuntimeError(
            f"head SHA file {path} does not contain an exact SHA"
        ) from exc
    if text and not _EXACT_SHA_RE.fullmatch(text):
        raise RuntimeError(f"head SHA file {path} does not contain an exact SHA")
    return text


def pull_request_head(repo: str, number: str | int, token: str = "") -> str:
    """Head SHA PR из GitHub API — единственный доверенный источник для PR.

    ``repo`` и ``number`` приходят из доверенных координат события, а не из
    ``verify-report.json``. Ответ API валидируется ``_EXACT_SHA_RE``: всё,
    что не exact 40-символьный lowercase SHA, — ошибка (fail-closed), и
    статус не публикуется.
    """
    try:
        pr_number = int(str(number))
    except (TypeError, ValueError):
        raise RuntimeError(f"invalid pull request number {number!r}") from None
    if pr_number <= 0:
        raise RuntimeError(f"invalid pull request number {number!r}")
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "fah-verify",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(
        f"https://api.github.com/repos/{repo}/pulls/{pr_number}",
        headers=headers,
    )
    try:
        with _urlopen(req, timeout=30) as resp:
            raw = _read_limited(resp, _MAX_RESPONSE_BYTES)
            if len(raw) > _MAX_RESPONSE_BYTES:
                raise RuntimeError(
                    f"pull request {pr_number} API response exceeds "
                    f"{_MAX_RESPONSE_BYTES} bytes"
                )
            raw = raw or b"{}"
    except urllib.error.HTTPError as exc:
        raise RuntimeError(
            f"cannot resolve pull request {pr_number} head: HTTP {exc.code}"
        ) from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(
            f"cannot resolve pull request {pr_number} head: {exc.reason}"
        ) from exc
    try:
        payload = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise RuntimeError(
            f"pull request {pr_number} API returned invalid JSON"
        ) from exc
    head_block = payload.get("head") if isinstance(payload, dict) else None
    head = ""
    if isinstance(head_block, dict):
        head = str(head_block.get("sha") or "")
    if not _EXACT_SHA_RE.fullmatch(head):
        raise RuntimeError(
            f"pull request {pr_number} head is not an exact 40-character SHA"
        )
    return head


def post_verify_status(
    *,
    report_path: Path | None,
    token: str,
    fallback_head_sha: str = "",
    fallback_target_repo: str = "",
    run_url: str = "",
    default_owner: str = "",
    checks_result: str = "",
    pull_request_number: str | int = "",
    pull_request_token: str = "",
) -> bool:
    """Фаза 3: поставить external/verify.

    ``verify-report.json`` создан в НЕДОВЕРЕННОМ checks job (там исполняется
    код target'а), поэтому он не участвует в адресации статуса: repo и head
    SHA берутся ТОЛЬКО из доверенных координат. Для pull request это head из
    живого GitHub API по номеру PR (``pull_request_head``), потому что
    событие может быть устаревшим; для dispatch — head из подписанного
    payload события. Отчёт даёт максимум вердикт и детали failure. Success
    дополнительно требует:

    - ``checks_result == "success"`` — результат job'а от GitHub, а не
      содержимое файла (упавший job не может стать success подделкой отчёта);
    - head события не устарел относительно API head PR;
    - ``report.head_sha`` равен доверенному head;
    - ``report.target_repo`` равен доверенным координатам.

    Отсутствие доверенных координат или ошибка API, битый/несовпадающий
    отчёт, любой чужой SHA или репозиторий в отчёте, устаревшее событие —
    только failure (fail-closed); без доверенных координат статус не
    публикуется вовсе.
    """
    if not token:
        raise RuntimeError("TARGET_TOKEN is required for post-status")
    report: dict[str, Any] = {}
    if report_path:
        try:
            report = _read_json(Path(report_path))
        except RuntimeError as exc:
            # Битый/подменённый report не должен лишать PR статуса: failure.
            print(f"verify: cannot read report: {exc}", file=sys.stderr)
            report = {}

    event_head = str(fallback_head_sha or "")
    trusted_repo = (
        normalize_target_repo(fallback_target_repo, default_owner=default_owner)
        if str(fallback_target_repo or "").strip()
        else ""
    )
    report_head = str(report.get("head_sha") or "")
    report_repo = str(report.get("target_repo") or "")

    # Адресация статуса — только доверенные координаты. Report из checks job
    # недоверенный и не выбирает ни head, ни repo ни в одной ветке.
    stale_event = False
    if str(pull_request_number or "").strip():
        if not trusted_repo:
            raise RuntimeError(
                "cannot set status: no trusted target repo for the pull request"
            )
        trusted_head = pull_request_head(
            trusted_repo, pull_request_number, pull_request_token
        )
        # Событие-старение: GitHub мог прислать событие со старым head.
        stale_event = event_head != trusted_head
    else:
        trusted_head = event_head
    if not _EXACT_SHA_RE.fullmatch(trusted_head):
        raise RuntimeError(
            "cannot set status: no trusted exact head SHA "
            "(report coordinates are not trusted)"
        )
    if not trusted_repo:
        raise RuntimeError(
            "cannot set status: no trusted target repo "
            "(report coordinates are not trusted)"
        )

    problems: list[str] = []
    if stale_event:
        problems.append(
            f"stale event head {event_head or '<missing>'} "
            f"(API head {trusted_head})"
        )
    ok = bool(report) and bool(report.get("ok"))
    if ok:
        if checks_result != "success":
            problems.append(f"checks job result is {checks_result or 'unknown'}")
        if report_head != trusted_head:
            # Явно называем подделанный SHA: причина должна быть видна в
            # статусе, а не только «mismatch».
            problems.append(
                f"report head SHA {report_head or '<missing>'} "
                f"!= trusted head {trusted_head}"
            )
        if report_repo != trusted_repo:
            problems.append(
                f"report target repo {report_repo or '<missing>'} "
                f"!= trusted repo {trusted_repo}"
            )
    if problems:
        ok = False

    if ok:
        description = "external verify passed"
    elif report:
        # checks в report тоже недоверенный: не-list/не-dict элементы не
        # должны ронять публикацию статуса исключением.
        failed = [
            str(item.get("name") or "?")
            for item in (
                report.get("checks") if isinstance(report.get("checks"), list) else []
            )
            if isinstance(item, dict) and not item.get("ok")
        ]
        details = list(problems)
        if failed:
            details.append(", ".join(failed))
        detail = "; ".join(details) or "checks failed"
        description = f"external verify failed: {detail}"
    else:
        detail = "; ".join(problems)
        description = "external verify did not run"
        if detail:
            description = f"{description}: {detail}"
    set_status(
        token,
        trusted_repo,
        trusted_head,
        "success" if ok else "failure",
        description[:140],
        run_url or None,
    )
    _write_output("status_posted", "true")
    # Вердикт для агрегирующего job'а `verify` (required check): только
    # success внешнего статуса даёт зелёный обязательный check.
    _write_output("verify_ok", "true" if ok else "false")
    return True


# ----------------------------------------------------------------------- CLI
def _add_prepare_parser(sub: argparse._SubParsersAction) -> None:  # type: ignore[type-arg]
    parser = sub.add_parser(
        "prepare",
        help="checkout target на base SHA и применить патч (нужен TARGET_TOKEN)",
        description=(
            "Клонирует target на base SHA из meta.json, применяет patch.diff и "
            "пишет metadata.json. Код target'а не исполняется. head SHA "
            "принимается --head-sha (или env HEAD_SHA) и попадает только в "
            "metadata.json, а не в окружение проверок."
        ),
    )
    parser.add_argument("--artifact-dir", required=True)
    parser.add_argument("--target", required=True)
    parser.add_argument("--target-repo", required=True)
    parser.add_argument("--prepared-dir", required=True)
    parser.add_argument("--skip-patch", action="store_true")
    parser.add_argument(
        "--head-sha",
        default="",
        help=(
            "head SHA события; если не задан, читается из env HEAD_SHA. "
            "Пишется только в metadata.json (0600), не в окружение проверок"
        ),
    )
    parser.add_argument(
        "--profile",
        default="",
        help=(
            "исторический профиль target'а: static-site или node-app "
            "(алиас режима: static-site=site, node-app/node-vite=app); "
            "неизвестное имя — fail-closed"
        ),
    )
    parser.add_argument(
        "--mode",
        default="",
        help="явный режим target'а: site, app, python или bot (приоритетнее профиля)",
    )
    parser.add_argument("--live-url", default="")
    parser.add_argument("--target-owner", default="")


def _add_checks_parser(sub: argparse._SubParsersAction) -> None:  # type: ignore[type-arg]
    parser = sub.add_parser(
        "run-checks",
        help="прогнать проверки по подготовленному checkout (без токена)",
        description=(
            "Читает metadata.json из prepared checkout и исполняет проверки. "
            "Ни TARGET_TOKEN, ни head SHA не принимаются: координаты уже в файле."
        ),
    )
    parser.add_argument("--prepared-dir", required=True)
    parser.add_argument("--checks", default=str(ROOT / "checks.yml"))
    parser.add_argument("--report", default="")
    parser.add_argument("--budget-seconds", type=int, default=None)


def _add_status_parser(sub: argparse._SubParsersAction) -> None:  # type: ignore[type-arg]
    parser = sub.add_parser(
        "post-status",
        help="поставить external/verify по report (нужен TARGET_TOKEN)",
        description=(
            "Публикует commit status external/verify. Координаты (repo/head "
            "SHA) берутся только из доверенных --fallback-target-repo и "
            "--fallback-head-sha-file (не из report и не из argv); для PR "
            "--pull-request-number делает head из API авторитетным, а "
            "координаты события лишь сверяются. Report из checks job даёт "
            "лишь вердикт и детали failure."
        ),
    )
    parser.add_argument("--report", default="")
    parser.add_argument("--fallback-head-sha-file", default="")
    parser.add_argument(
        "--head-sha",
        default="",
        help=(
            "head SHA вместо файла (только для доверенных bootstrap-путей); "
            "файл --fallback-head-sha-file имеет приоритет"
        ),
    )
    parser.add_argument(
        "--pull-request-number",
        default="",
        help=(
            "номер PR: head для адресации статуса берётся из GitHub API, "
            "а координаты события только сверяются (устаревшее событие = "
            "failure на актуальный head)"
        ),
    )
    parser.add_argument("--fallback-target-repo", default="")
    parser.add_argument("--run-url", default="")
    parser.add_argument("--target-owner", default="")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="command", required=True)
    _add_prepare_parser(sub)
    _add_checks_parser(sub)
    _add_status_parser(sub)
    args = parser.parse_args(argv)

    try:
        if args.command == "prepare":
            env_head = os.environ.get("HEAD_SHA", "")
            if args.head_sha and env_head and args.head_sha != env_head:
                raise RuntimeError(
                    "--head-sha does not match HEAD_SHA from the environment"
                )
            metadata = prepare_target(
                artifact_dir=Path(args.artifact_dir),
                target=args.target,
                target_repo=args.target_repo,
                prepared_dir=Path(args.prepared_dir),
                head_sha=args.head_sha or env_head,
                token=os.environ.get("TARGET_TOKEN", ""),
                skip_patch=bool(args.skip_patch),
                profile=args.profile,
                mode=args.mode,
                live_url=args.live_url,
                target_owner=args.target_owner,
            )
            print(json.dumps(metadata, ensure_ascii=False))
            return 0
        if args.command == "run-checks":
            report = run_target_checks(
                prepared_dir=Path(args.prepared_dir),
                checks_path=Path(args.checks),
                report_path=Path(args.report) if args.report else None,
                budget_seconds=args.budget_seconds,
            )
            print(json.dumps(report, indent=2, ensure_ascii=False))
            return 0 if report["ok"] else 1
        fallback_head_sha = _read_sha_file(
            Path(args.fallback_head_sha_file) if args.fallback_head_sha_file else None
        )
        if not fallback_head_sha and args.head_sha:
            if not _EXACT_SHA_RE.fullmatch(args.head_sha):
                raise RuntimeError(
                    f"--head-sha must be an exact 40-character lowercase SHA, got {args.head_sha!r}"
                )
            fallback_head_sha = args.head_sha
        post_verify_status(
            report_path=Path(args.report) if args.report else None,
            token=os.environ.get("TARGET_TOKEN", ""),
            fallback_head_sha=fallback_head_sha,
            fallback_target_repo=args.fallback_target_repo,
            run_url=args.run_url,
            default_owner=args.target_owner,
            # Результат checks job от GitHub: доверенный гейт success.
            checks_result=os.environ.get("CHECKS_RESULT", ""),
            # Для PR head резолвится через API read-only GITHUB_TOKEN'ом;
            # TARGET_TOKEN (App) в этот запрос не попадает.
            pull_request_number=args.pull_request_number,
            pull_request_token=os.environ.get("GITHUB_TOKEN", ""),
        )
        return 0
    except Exception as exc:  # noqa: BLE001
        print(f"verify: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
