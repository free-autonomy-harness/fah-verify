#!/usr/bin/env python3
"""Post-verdict wake merge-train: advisory repository_dispatch producer-complete.

Вызывается последними шагами ``verify / meta-review`` (``if: always()``)
после публикации вердикта и освобождения lease. merge-train
(``fah-manage-settings``) после dispatch'а meta-review выходит; без wake'а
следующий пересмотр PR ждал бы schedule (часы) или чужой ci-run. Wake
замыкает цикл: train немедленно перечитывает API и сам решает, что делать
дальше.

Контракт wake'а — ЧИСТО УВЕДОМИТЕЛЬНЫЙ (advisory):

* payload ``producer-complete``: ``repository`` (owner/name PR-репо),
  ``pr`` (положительный int), ``head_sha`` (exact 40 lowercase hex) —
  ровно тот контракт, который валидирует
  ``merge_train.producer_complete_payload``; никаких решений по payload
  train не принимает, все dispatch'и заново выводятся из API;
* любая ошибка (нет токена/APP_ID, невалидные координаты, ошибка
  config/API/сети) — fail-soft: причина пишется в лог БЕЗ секретов, код
  возврата 0; job ревью и его вердикт не затрагиваются;
* токен — отдельный узкий токен harness-bot App (``repositories:
  <manage>``, ``permission-contents: write`` — repository_dispatch требует
  contents: write); reviewer App-токен (REVIEWER_APP_ID) не расширяется и
  здесь не используется.

Целевой репозиторий (merge-train) не хардкодится: приоритет — явный
override (``--target-repo`` / env ``WAKE_TARGET_REPO``, напр.
``vars.HARNESS_MANAGE_REPO``), иначе ``fah.config.yml``: ``owner`` +
``repos.manage`` через ``review_streams.canonical_repo`` (пин REPO_ANCHOR).
Если PyYAML не установлен (шаг Install review dependencies мог быть
пропущен reuse-skip'ом), читается минимальный stdlib-срез тех же
``owner``/``repos.manage`` из конфига.

Режимы CLI:

* ``--prepare`` — валидирует координаты и target, пишет в ``$GITHUB_OUTPUT``
  (env) строки ``enabled=true|false``, ``target_repo=owner/name``,
  ``target_name=bare``; используется шагом «Prepare train wake» до выпуска
  App-токена (при невалидных координатах/пустом ``WAKE_APP_ID`` токен не
  выпускается вовсе);
* основной режим — POST ``repository_dispatch`` producer-complete;
  токен приходит только через env ``WAKE_TOKEN`` (никогда argv/лог).
"""
from __future__ import annotations

import argparse
import errno
import json
import os
import re
import stat
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

# Документированный endpoint GitHub REST API (repository_dispatch).
GITHUB_API_BASE = "https://api.github.com"
# Контракт события merge-train (merge_train.PRODUCER_COMPLETE_ACTION).
DISPATCH_EVENT_TYPE = "producer-complete"
# Таймаут и потолок чтения ответа dispatch (204 No Content — пустой).
DISPATCH_TIMEOUT_SECONDS = 30
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
# Имена env: токен узкого wake-токена, App id (только для prepare-гейта),
# опциональный override target-репо, путь к $GITHUB_OUTPUT.
WAKE_TOKEN_ENV = "WAKE_TOKEN"
WAKE_APP_ID_ENV = "WAKE_APP_ID"
TARGET_REPO_ENV = "WAKE_TARGET_REPO"
GITHUB_OUTPUT_ENV = "GITHUB_OUTPUT"
# Путь к декларативному конфигу от файла модуля (не от cwd) — как в
# review_streams.CONFIG_PATH.
CONFIG_PATH = Path(__file__).resolve().parents[1] / "fah.config.yml"
# Потолок чтения fah.config.yml (выровнен с review_streams.MAX_CONFIG_BYTES).
MAX_CONFIG_BYTES = 256 * 1024
# Роль репозитория merge-train в карте repos fah.config.yml.
TARGET_REPO_ROLE = "manage"
# Точные формы координат payload: owner/name, positive int, 40 lowercase hex.
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_PR_RE = re.compile(r"^[0-9]+$")
_ACCEPTED_STATUSES = frozenset((200, 201, 202, 204))


class WakeError(RuntimeError):
    """Невалидные входные данные/конфиг wake'а (fail-soft, без значений)."""


def validate_repo(value: object) -> str:
    """Строгая проверка ``owner/name`` без пробелов/newline/``..``."""
    if not isinstance(value, str):
        raise WakeError("repository must be owner/name")
    text = value
    if not text or text != text.strip() or "\n" in text or "\r" in text:
        raise WakeError("repository must be owner/name without whitespace")
    if _REPO_RE.fullmatch(text) is None:
        raise WakeError("repository must be owner/name")
    owner, name = text.split("/", 1)
    if owner in (".", "..") or name in (".", ".."):
        raise WakeError("repository must be owner/name")
    return text


def validate_pr(value: object) -> int:
    """Положительный int; строки из output'ов workflow допускаются."""
    if isinstance(value, bool):
        raise WakeError("pr must be a positive integer")
    if isinstance(value, int):
        number = value
    elif isinstance(value, str):
        text = value.strip()
        if not text or _PR_RE.fullmatch(text) is None:
            raise WakeError("pr must be a positive integer")
        number = int(text)
    else:
        raise WakeError("pr must be a positive integer")
    if number <= 0:
        raise WakeError("pr must be a positive integer")
    return number


def validate_head_sha(value: object) -> str:
    """Exact 40 lowercase hex."""
    if not isinstance(value, str) or _SHA_RE.fullmatch(value) is None:
        raise WakeError("head_sha must be exact 40 lowercase hex")
    return value


def build_payload(repo: object, pr: object, head_sha: object) -> dict:
    """client_payload контракта producer-complete (repository/pr/head_sha)."""
    return {
        "repository": validate_repo(repo),
        "pr": validate_pr(pr),
        "head_sha": validate_head_sha(head_sha),
    }


def _yaml_available() -> bool:
    try:
        import yaml  # noqa: F401, PLC0415 — проверка наличия PyYAML
    except ImportError:
        return False
    return True


def _read_config_text_stdlib(path: Path) -> str:
    """Bounded чтение конфига без PyYAML (fail-closed на oversize/симлинк/FIFO)."""
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    nonblock = getattr(os, "O_NONBLOCK", 0)
    fd = -1
    try:
        fd = os.open(path, os.O_RDONLY | nofollow | nonblock)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(errno.EINVAL, f"{path.name} is not a regular file")
        if st.st_size > MAX_CONFIG_BYTES:
            raise WakeError("config exceeds size limit")
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            raw = fh.read(MAX_CONFIG_BYTES + 1)
    except OSError as exc:
        raise WakeError(f"cannot read config: {type(exc).__name__}") from exc
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
    if len(raw) > MAX_CONFIG_BYTES:
        raise WakeError("config exceeds size limit")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise WakeError("config is not valid UTF-8") from exc


def _parse_manage_repo_stdlib(path: Path) -> str:
    """Минимальный stdlib-срез ``owner`` + ``repos.manage`` из fah.config.yml.

    Используется ТОЛЬКО когда PyYAML недоступен (runner без установленных
    review-зависимостей). Понимает ровно верхнеуровневый скаляр ``owner:`` и
    запись ``manage:`` в верхнеуровневом блоке ``repos:`` (двухпробельный
    отступ, как в конфиге репо); всё остальное игнорируется. Результат
    проходит ту же строгую validate_repo, что и PyYAML-путь.
    """
    text = _read_config_text_stdlib(path)
    owner = ""
    manage = ""
    in_repos = False
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if not line.startswith((" ", "\t")):
            in_repos = stripped == "repos:"
            if stripped.startswith("owner:"):
                owner = stripped.split(":", 1)[1].split("#", 1)[0].strip().strip("'\"")
            continue
        # Дочерние строки верхнеуровневого блока repos: ровно 2 пробела.
        if in_repos and line.startswith("  ") and not line.startswith(("   ", " \t")):
            key, sep, value = stripped.partition(":")
            if not sep:
                continue
            if key.strip() == TARGET_REPO_ROLE:
                manage = value.split("#", 1)[0].strip().strip("'\"")
    if _NAME_RE.fullmatch(owner) is None or owner in (".", ".."):
        raise WakeError("config: owner is missing or invalid")
    if _NAME_RE.fullmatch(manage) is None or manage in (".", ".."):
        raise WakeError("config: repos.manage is missing or invalid")
    return f"{owner}/{manage}"


def resolve_target_repo(
    config_path: str | os.PathLike[str] | None = None,
    *,
    override: str = "",
    prefer_stdlib: bool = False,
) -> str:
    """owner/name merge-train: override → fah.config.yml ``repos.manage``."""
    override_text = str(override or "").strip()
    if override_text:
        return validate_repo(override_text)
    path = Path(config_path) if config_path else CONFIG_PATH
    if not prefer_stdlib and _yaml_available():
        scripts_dir = str(Path(__file__).resolve().parent)
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        import review_streams  # noqa: PLC0415 — ленивый импорт: скрипт stdlib-only до этого

        cfg = review_streams.load_config(path)
        target = review_streams.canonical_repo(TARGET_REPO_ROLE, cfg)
        return validate_repo(target)
    return validate_repo(_parse_manage_repo_stdlib(path))


def plan_wake(
    repo: object,
    pr: object,
    head_sha: object,
    *,
    app_id: str,
    config_path: str | os.PathLike[str] | None = None,
    target_override: str = "",
) -> dict[str, str]:
    """Решение шага Prepare: включён ли wake и куда слать (fail-soft).

    Возвращает словарь outputs для ``$GITHUB_OUTPUT``:
    ``enabled`` (true/false), ``target_repo`` (owner/name), ``target_name``
    (bare-имя для ``repositories`` App-токена) и ``reason`` (без секретов).
    """
    disabled = {"enabled": "false", "target_repo": "", "target_name": ""}
    if not str(app_id or "").strip():
        return {**disabled, "reason": "APP_ID is not configured"}
    try:
        build_payload(repo, pr, head_sha)
    except WakeError as exc:
        return {**disabled, "reason": f"invalid coordinates: {exc}"}
    try:
        target = resolve_target_repo(
            config_path or None, override=target_override
        )
    except Exception as exc:  # noqa: BLE001 — advisory: любой сбой config не валит job
        return {**disabled, "reason": f"target repo unresolved: {type(exc).__name__}"}
    name = target.split("/", 1)[1]
    return {
        "enabled": "true",
        "target_repo": target,
        "target_name": name,
        "reason": "ready",
    }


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
    """POST dispatch с Bearer: cross-origin редирект не уносит токен."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        if _origin(resolved) != _origin(req.full_url):
            return None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_HTTP_OPENER = urllib.request.build_opener(_SameOriginRedirectHandler())


def dispatch_wake(
    token: str,
    target_repo: str,
    payload: dict,
    *,
    urlopen_fn=None,
    api_base: str = GITHUB_API_BASE,
) -> int:
    """POST repository_dispatch producer-complete; вернуть HTTP-статус.

    Значения токена/URL в сообщения об ошибках не попадают: вызывающий
    логирует только тип/код ошибки.
    """
    if not token:
        raise WakeError("wake token is empty")
    repo = validate_repo(target_repo)
    # payload уже провалидирован build_payload; повторная сборка защищает
    # от прямого вызова с чужим словарём (лишние/неверные типы полей).
    client_payload = build_payload(
        payload.get("repository"), payload.get("pr"), payload.get("head_sha")
    )
    body = json.dumps(
        {"event_type": DISPATCH_EVENT_TYPE, "client_payload": client_payload},
        separators=(",", ":"),
    ).encode("utf-8")
    request = urllib.request.Request(
        f"{api_base.rstrip('/')}/repos/{repo}/dispatches",
        data=body,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "User-Agent": "fah-verify-wake-train",
            "X-GitHub-Api-Version": "2022-11-28",
        },
        method="POST",
    )
    opener = urlopen_fn if urlopen_fn is not None else _HTTP_OPENER.open
    with opener(request, timeout=DISPATCH_TIMEOUT_SECONDS) as response:
        status = getattr(response, "status", None)
        if status is None:
            status = response.getcode()
        raw = response.read(MAX_RESPONSE_BYTES + 1)
    if len(raw) > MAX_RESPONSE_BYTES:
        raise WakeError("dispatch response exceeds size limit")
    if status not in _ACCEPTED_STATUSES:
        raise WakeError(f"unexpected dispatch HTTP status {status}")
    return int(status)


def _prepare_mode(args: argparse.Namespace) -> int:
    output_path = os.environ.get(GITHUB_OUTPUT_ENV, "").strip()
    override = args.target_repo or os.environ.get(TARGET_REPO_ENV, "")
    plan = plan_wake(
        args.repo,
        args.pr,
        args.head_sha,
        app_id=os.environ.get(WAKE_APP_ID_ENV, ""),
        config_path=args.config or None,
        target_override=override,
    )
    if output_path:
        with open(output_path, "a", encoding="utf-8") as handle:
            for key in ("enabled", "target_repo", "target_name"):
                handle.write(f"{key}={plan[key]}\n")
    if plan["enabled"] == "true":
        print(
            f"train wake: prepared for {plan['target_repo']} "
            "(token step gated on coordinates)"
        )
    else:
        print(f"train wake: disabled ({plan['reason']})")
    return 0


def main(argv: list[str] | None = None, *, urlopen_fn=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", default="", help="owner/name PR-репозитория")
    parser.add_argument("--pr", default="", help="номер PR (positive int)")
    parser.add_argument("--head-sha", default="", help="exact 40 lowercase hex")
    parser.add_argument(
        "--target-repo",
        default="",
        help="override owner/name merge-train (иначе WAKE_TARGET_REPO / config)",
    )
    parser.add_argument(
        "--config",
        default="",
        help="путь к fah.config.yml (default: корень репозитория)",
    )
    parser.add_argument(
        "--prepare",
        action="store_true",
        help="только план для $GITHUB_OUTPUT (без токена и HTTP)",
    )
    args = parser.parse_args(argv)
    if args.prepare:
        return _prepare_mode(args)

    token = os.environ.get(WAKE_TOKEN_ENV, "").strip()
    if not token:
        print(
            "train wake: skipped (wake token is not configured: "
            "APP_ID/APP_PRIVATE_KEY missing or token step failed)"
        )
        return 0
    try:
        payload = build_payload(args.repo, args.pr, args.head_sha)
        override = args.target_repo or os.environ.get(TARGET_REPO_ENV, "")
        target_repo = resolve_target_repo(
            args.config or None, override=override
        )
    except WakeError as exc:
        print(f"train wake: skipped ({exc})")
        return 0
    except Exception as exc:  # noqa: BLE001 — advisory: любой сбой config не валит job
        print(f"train wake: skipped (config error: {type(exc).__name__})")
        return 0
    try:
        status = dispatch_wake(
            token, target_repo, payload, urlopen_fn=urlopen_fn
        )
    except urllib.error.HTTPError as exc:
        # Тело ответа не печатаем; код статуса достаточен для диагностики.
        print(
            f"train wake: skipped (dispatch HTTP {exc.code} for {target_repo})"
        )
        return 0
    except urllib.error.URLError as exc:
        reason = getattr(exc, "reason", None)
        print(
            "train wake: skipped (dispatch network error: "
            f"{type(reason).__name__ if reason is not None else 'URLError'})"
        )
        return 0
    except Exception as exc:  # noqa: BLE001 — advisory: сбой wake не валит job
        print(f"train wake: skipped (dispatch failed: {type(exc).__name__})")
        return 0
    print(
        f"train wake: dispatched {DISPATCH_EVENT_TYPE} for "
        f"{payload['repository']}#{payload['pr']}@{payload['head_sha'][:12]} "
        f"to {target_repo} (HTTP {status})"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
