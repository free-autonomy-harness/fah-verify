#!/usr/bin/env python3
"""meta-review вердикт -> JSON task-spec kind=meta-review (контракт task-spec, work#81).

Единый task-spec -- один JSON на все агентские контуры. Этот модуль --
producer для третьего kind: он читает уже опубликованные данные meta-review
(``meta_review.py --out`` JSON, check-run объект, PR объект или их смесь) и
строит каноническую спеку::

    {"kind": "meta-review",
     "repo": "owner/name", "pr": int,
     "head_sha": "<40hex>", "head_ref": "<branch>"?, "base_sha": "<40hex>",
     "spec": {"title": str, "summary": str, "points": [str],
              "instruction": str, "capped": bool,
              "review_run_id": int|null, "details_url": str|null},
     "constraints": {"no_repeat_sha": true, "max_attempts": int},
     "token_scope": {"contents": "read", "pull_requests": "write",
                     "actions": "read"}}

Правила вердикта:

* ``approve`` -- задачи нет (None);
* ``unavailable`` -- задачи нет (None + причина: ревьюер не дал вердикта);
* ``reject`` -- задача: points из причин/аргументов, masked и обрезанные.

Дедуп и cap:

* дедуп по ``(pr, head_sha, run_id)``: один и тот же meta-review сигнал не
  эмитится дважды (prior-записи передаются списком task-spec'ов или
  компактных ``{pr, head_sha, run_id}``);
* cap ``2`` сигнала на PR (как у merger'а review-fix, fah-manage-settings#138):
  третий reject помечается ``spec.capped=true`` -- валидатор work#81 такой
  прогон не запускает, сигнал идёт на разбор владельцу;
* ``constraints.max_attempts`` = остаток до cap'а (минимум 1).

Redaction: каждая строка проходит маскирование -- значения секретов
(переданные явно или из env-переменных с секрет-именами) и типовые токен-формы
заменяются на ``***``; после маскирования повторно проверяется, что
запрещённых форм не осталось. Значения секретов не печатаются ни в логах, ни
в ошибках.

CLI::

  meta_review_task.py --input meta-review-result.json [--prior signals.json]
  meta_review_task.py < check-run.json --repo owner/name --pr 7

Нет задачи -- пустой stdout, причина в stderr, код 0. Ошибка входа (не JSON,
нечитаемый файл, неверный --cap) -- код 2.
"""
from __future__ import annotations

import argparse
import errno
import json
import os
import re
import stat
import sys
from pathlib import Path
from typing import Any, Iterable, Mapping

# Лимиты контракта task-spec (work#81) (те же числа, что у validator'а).
MAX_TITLE_CHARS = 2000
MAX_SUMMARY_CHARS = 2000
MAX_POINT_CHARS = 2000
MAX_POINTS = 20
MAX_INSTRUCTION_CHARS = 4000
MAX_TOTAL_TEXT_CHARS = 32000
MAX_ATTEMPTS = 10
MAX_DETAILS_URL_CHARS = 2000
MAX_SECRET_VALUES = 64
# Потолок размера файла task-spec у consumer'а (work#81): лимиты в символах
# не ограничивают UTF-8 байты, поэтому producer проверяет и байты.
MAX_SPEC_BYTES = 65536
# Потолок чтения JSON-входов CLI (--input/--prior/--state): 4 MiB выровнен с
# MAX_RESPONSE_BYTES из scripts/stream_lease.py (JSON-ответ GitHub API).
# Читаем limit + 1 байт; превышение/симлинк/не-regular — ошибка входа (код 2
# через существующие OSError/ValueError-пути), а не unbounded read().
MAX_INPUT_FILE_BYTES = 4 * 1024 * 1024
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)


def _read_bounded_text_file(path: Path, limit: int) -> str:
    """Прочитать обычный UTF-8 файл без следования симлинку, <= limit байт."""
    fd = os.open(path, os.O_RDONLY | _NOFOLLOW | getattr(os, "O_NONBLOCK", 0))
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(errno.EINVAL, f"{path.name} is not a regular file")
        if st.st_size > limit:
            raise ValueError(f"{path.name} exceeds {limit} bytes")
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
        raise ValueError(f"{path.name} exceeds {limit} bytes")
    return raw.decode("utf-8")

# Два fix-сигнала на PR -- cap merger'а review-fix (manage-settings#138).
CAP = 2
MASK = "***"
TASK_KIND = "meta-review"
CHECK_RUN_NAME = "meta-review"
DEFAULT_INSTRUCTION = (
    "Тот же SHA не повторять: следующий прогон должен учесть пункты "
    "meta-review и дать новый head на ветке PR."
)

TOP_LEVEL_FIELDS = frozenset(
    {
        "kind",
        "repo",
        "issue",
        "pr",
        "base_sha",
        "head_sha",
        "head_ref",
        "spec",
        "constraints",
        "token_scope",
    }
)
SPEC_FIELDS = frozenset(
    {
        "title",
        "summary",
        "points",
        "instruction",
        "capped",
        "review_run_id",
        "details_url",
    }
)
CONSTRAINT_FIELDS = frozenset({"no_repeat_sha", "max_attempts"})
TOKEN_SCOPE_FIELDS = frozenset({"contents", "pull_requests", "actions"})
TOKEN_SCOPE = {"contents": "read", "pull_requests": "write", "actions": "read"}

# Без "$": он матчит позицию перед завершающим \n, поэтому "a"*40 + "\n"
# прошёл бы fullmatch. Все шаблоны используются только с fullmatch/search.
SHA_RE = re.compile(r"[0-9a-f]{40}")
OWNER_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?")
NAME_RE = re.compile(r"[A-Za-z0-9_.-]{1,100}")
REF_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,199}")
URL_RE = re.compile(r"https?://[^\s]+")
# Управляющие символы, которые запрещены в текстах task-spec'а (\n и \t
# разрешены).
CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
RUN_ID_RE = re.compile(r"/actions/runs/(\d+)")
VERDICT_RE = re.compile(r"Verdict:\s*`?([A-Za-z_]+)`?")
TITLE_VERDICT_RE = re.compile(r"meta-review:\s*([^\n`]+)")
VERDICTS = ("approve", "reject", "unavailable")

# Формы, которые не должны встречаться в текстах задачи: тот же список, что
# у validator'а work#81. Producer маскирует их, а затем независимо
# проверяет, что ничего не осталось.
FORBIDDEN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("github-pat", re.compile(r"github_pat_[A-Za-z0-9_]{20,}")),
    ("github-token", re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}")),
    ("openai-style-key", re.compile(r"\bsk-[A-Za-z0-9_-]{16,}")),
    ("nvidia-key", re.compile(r"\bnvapi-[A-Za-z0-9_-]{16,}")),
    ("aws-access-key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("slack-token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}")),
    ("url-credentials", re.compile(r"https?://[^/\s:@]+:[^/\s@]+@")),
    ("bearer-token", re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{20,}")),
    (
        "jwt",
        re.compile(
            r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"
        ),
    ),
    ("private-key", re.compile(r"-----BEGIN (?:[A-Z]+ )?PRIVATE KEY-----")),
)

# Маскирование: те же формы плюс значение секрет-подобного присваивания.
_PEM_BLOCK_RE = re.compile(
    r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----.*?"
    r"-----END (?:[A-Z0-9 ]+ )?PRIVATE KEY-----",
    re.DOTALL,
)
_MASK_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"github_pat_[A-Za-z0-9_]{20,}"), MASK),
    (re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"), MASK),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"), MASK),
    (re.compile(r"\bnvapi-[A-Za-z0-9_-]{16,}"), MASK),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), MASK),
    (re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}"), MASK),
    (re.compile(r"(https?://)[^/\s:@]+:[^/\s@]+@"), r"\1***@"),
    (re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{20,}"), "bearer " + MASK),
    (
        re.compile(
            r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"
        ),
        MASK,
    ),
    (_PEM_BLOCK_RE, MASK),
    (re.compile(r"-----BEGIN (?:[A-Z]+ )?PRIVATE KEY-----"), MASK),
)
SECRET_ASSIGN_RE = re.compile(
    r"""(?ix)\b(?P<name>[A-Z0-9_]*(?:API_?KEY|TOKEN|SECRET|PASSWORD|PASSWD|PRIVATE_KEY|CREDENTIAL)[A-Z0-9_]*)
    (?P<keyquote>["']?)\s*(?P<sep>[:=])\s*
    (?P<value>"(?:\\.|[^"\\\r\n])*"|'(?:\\.|[^'\\\r\n])*'|[^\s,;]+)"""
)
# Имена env-переменных, значения которых маскируются целиком.
_SECRET_ENV_RE = re.compile(
    r"(?i)(?:^|_)(?:token|secret|password|passwd|credential|api_?key|private_?key)(?:$|_)"
)

# Служебные строки check-run summary / комментария -- не причины reject'а.
_DIAGNOSTIC_PREFIXES = (
    "lesson:",
    "issue:",
    "channel:",
    "mode:",
    "head sha:",
    "verdict:",
    "stream:",
    "harness2:",
    "immune verdict:",
    "diff_truncated:",
    "prompt_chars:",
    "model_attempts:",
    "model=",
    "(none)",
    "(без причин)",
    "## meta-review",
    "_прогон:",
)


class TaskSpecError(ValueError):
    """meta-review данные не сводятся к валидному task-spec'у."""


# ------------------------------------------------------------------ helpers
def _require(condition: bool, message: str) -> None:
    if not condition:
        raise TaskSpecError(message)


def _describe(value: object) -> str:
    """Безопасное описание значения: тип, но никогда сам текст.

    Значение может оказаться незамаскированным секретом, поэтому в ошибку
    оно не попадает даже частично.
    """
    if value is None:
        return "missing"
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, str):
        return "str"
    if isinstance(value, int):
        return "int"
    if isinstance(value, list):
        return f"list of {len(value)}"
    if isinstance(value, dict):
        return f"object with {len(value)} keys"
    return type(value).__name__


def _get(data: object, *keys: str | int) -> Any:
    """Безопасный доступ по цепочке: dict по ключу, list по индексу."""
    current = data
    for key in keys:
        if isinstance(current, dict):
            current = current.get(key)
        elif (
            isinstance(current, list)
            and isinstance(key, int)
            and 0 <= key < len(current)
        ):
            current = current[key]
        else:
            return None
    return current


def _as_mapping(value: object) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _safe_name(name: object) -> str:
    """Имя поля для сообщения об ошибке: без риска утечки.

    Ключ JSON -- тоже значение: он может быть токеном или длинной строкой.
    Печатаем только короткие identifier-имена, которые сами не похожи на
    секрет.
    """
    text = str(name)
    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,39}", text) is None:
        return "<non-identifier key>"
    if find_forbidden_forms(text):
        return "<redacted key>"
    return text


# --------------------------------------------------------------------- text
def _clean_text(value: object) -> str:
    """Строка без управляющих символов (\\n и \\t сохраняются)."""
    text = "" if value is None else str(value)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return CONTROL_RE.sub(" ", text)


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 3)].rstrip() + "..."


def _collapse(text: str) -> str:
    return " ".join(text.split())


def _is_mask_value(value: str) -> bool:
    """Похоже ли значение на уже применённую маску/плейсхолдер."""
    text = value.strip().strip("`'\"")
    if not text:
        return False
    if set(text) <= {"*", "•", "."}:
        return True
    if text.upper() in {"[REDACTED]", "REDACTED", "<REDACTED>", "REDACTED]"}:
        return True
    return text.startswith("$") or text.startswith("{{")


def _assignment_value_is_secret(value: str) -> bool:
    """Значение присваивания -- не маска и достаточно длинное, чтобы быть секретом."""
    if _is_mask_value(value):
        return False
    quoted = value[:1] in ("'", '"') and value[-1:] == value[:1]
    inner = value[1:-1] if quoted else value
    if not quoted and value[:1] in ("{", "["):
        return False
    return len(inner) >= 8


def find_forbidden_forms(text: str) -> list[str]:
    """Метки запрещённых форм в тексте; сами значения не возвращаются."""
    found: list[str] = []
    for label, pattern in FORBIDDEN_PATTERNS:
        if pattern.search(text):
            found.append(label)
    for match in SECRET_ASSIGN_RE.finditer(text):
        if _assignment_value_is_secret(match.group("value")):
            found.append(f"secret-assignment:{match.group('name').upper()}")
    return found


def _mask_assignment(match: re.Match[str]) -> str:
    if not _assignment_value_is_secret(match.group("value")):
        return match.group(0)
    quote = match.group("value")[:1] if match.group("value")[:1] in ("'", '"') else ""
    closing = quote if quote else ""
    return (
        f"{match.group('name')}{match.group('keyquote')}"
        f"{match.group('sep')}{quote}{MASK}{closing}"
    )


def mask_text(text: object, secrets: Iterable[str] = ()) -> str:
    """Замаскировать известные секреты и типовые токен-формы в тексте.

    Длинные значения заменяются первыми, чтобы вложенный секрет не остался
    частично после замены более короткого. Финальная независимая проверка:
    если запрещённая форма всё же осталась, текст целиком заменяется на
    безопасную метку -- утечка не проходит ни при какой форме.
    """
    out = "" if text is None else str(text)
    values = {
        secret
        for secret in secrets or ()
        if isinstance(secret, str) and len(secret) >= 8
    }
    for secret in sorted(values, key=len, reverse=True):
        out = out.replace(secret, MASK)
    for pattern, replacement in _MASK_PATTERNS:
        out = pattern.sub(replacement, out)
    out = SECRET_ASSIGN_RE.sub(_mask_assignment, out)
    forms = find_forbidden_forms(out)
    if forms:
        return "[redacted: " + ", ".join(sorted(set(forms))) + "]"
    return out


def _field_text(
    value: object,
    *,
    limit: int,
    secrets: Iterable[str] = (),
    collapse: bool = False,
) -> str:
    """clean -> mask -> (collapse) -> truncate: маска всегда до обрезки."""
    text = mask_text(_clean_text(value), secrets)
    if collapse:
        text = _collapse(text)
    return _truncate(text, limit).strip()


def secret_values_from_env(
    env: Mapping[str, str] | None = None,
) -> list[str]:
    """Значения env-переменных с секрет-именами (сами значения не печатаются)."""
    values: set[str] = set()
    for name, value in (env if env is not None else os.environ).items():
        if not isinstance(value, str) or len(value) < 8:
            continue
        if _SECRET_ENV_RE.search(str(name)):
            values.add(value)
    return sorted(values, key=len, reverse=True)[:MAX_SECRET_VALUES]


# ---------------------------------------------------------------- validation
def _sha(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if SHA_RE.fullmatch(text) is None or set(text) == {"0"}:
        return None
    return text


def _repo(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    owner, sep, name = text.partition("/")
    if not sep or "/" in name:
        return None
    if OWNER_RE.fullmatch(owner) is None or NAME_RE.fullmatch(name) is None:
        return None
    return text


def _ref(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    ref = value.strip()
    if not ref or REF_RE.fullmatch(ref) is None:
        return None
    for bad in ("..", "@{", "//", "\\", " ", "~", "^", ":", "?", "*", "["):
        if bad in ref:
            return None
    if ref.endswith(("/", ".", ".lock")):
        return None
    components = ref.split("/")
    if not all(c and not c.startswith(".") for c in components):
        return None
    if not all(not c.endswith(".lock") for c in components):
        return None
    return ref


def _positive_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str) and value.strip().isdigit():
        number = int(value.strip())
        return number if number > 0 else None
    return None


def _url(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or len(text) > MAX_DETAILS_URL_CHARS:
        return None
    if URL_RE.fullmatch(text) is None:
        return None
    # URL с учётными данными -- это секрет в тексте: не маскируем в валидный
    # URL, а отбрасываем ссылку целиком.
    if re.search(r"https?://[^/\s:@]+:[^/\s@]+@", text):
        return None
    if find_forbidden_forms(text):
        return None
    return text


def _run_id_from_url(url: object) -> int | None:
    if not isinstance(url, str):
        return None
    match = RUN_ID_RE.search(url)
    return _positive_int(match.group(1)) if match else None


# ------------------------------------------------------------- input sources
def _check_run(payload: dict[str, Any]) -> dict[str, Any] | None:
    nested = payload.get("check_run")
    if isinstance(nested, dict):
        return nested
    runs = payload.get("check_runs")
    if isinstance(runs, list):
        for item in runs:
            if isinstance(item, dict) and str(item.get("name") or "") == CHECK_RUN_NAME:
                return item
    if "output" in payload and ("head_sha" in payload or "conclusion" in payload):
        return payload
    return None


def _pull(payload: dict[str, Any]) -> dict[str, Any] | None:
    for key in ("pull", "pr_data", "pull_request"):
        if isinstance(payload.get(key), dict):
            return payload[key]
    if (
        isinstance(payload.get("head"), dict)
        and isinstance(payload.get("base"), dict)
        and payload.get("number") is not None
    ):
        return payload
    return None


def _coordinates(
    payload: dict[str, Any],
    check_run: dict[str, Any] | None,
    pull: dict[str, Any] | None,
) -> dict[str, Any]:
    """repo/pr/head_sha/head_ref/base_sha/details_url из всех источников."""
    repo_candidates: list[Any] = [
        payload.get("repo"),
        payload.get("repository") if isinstance(payload.get("repository"), str) else None,
        _get(payload, "repository", "full_name"),
        _get(check_run, "repository", "full_name"),
        _get(pull, "base", "repo", "full_name"),
        _get(pull, "head", "repo", "full_name"),
    ]
    repo = next((value for value in map(_repo, repo_candidates) if value), None)

    pr_candidates: list[Any] = [
        payload.get("pr"),
        payload.get("pr_number"),
        payload.get("pull_number"),
        _get(pull, "number"),
        _get(check_run, "pull_requests", 0, "number"),
    ]
    pr = next((value for value in map(_positive_int, pr_candidates) if value), None)

    head_sha_candidates: list[Any] = [
        payload.get("head_sha"),
        _get(pull, "head", "sha"),
        _get(check_run, "head_sha"),
        _get(check_run, "pull_requests", 0, "head", "sha"),
    ]
    head_sha = next((value for value in map(_sha, head_sha_candidates) if value), None)

    base_sha_candidates: list[Any] = [
        payload.get("base_sha"),
        _get(pull, "base", "sha"),
        _get(check_run, "pull_requests", 0, "base", "sha"),
    ]
    base_sha = next((value for value in map(_sha, base_sha_candidates) if value), None)

    head_ref_candidates: list[Any] = [
        payload.get("head_ref"),
        _get(pull, "head", "ref"),
        _get(check_run, "pull_requests", 0, "head", "ref"),
    ]
    head_ref = next((value for value in map(_ref, head_ref_candidates) if value), None)

    details_candidates: list[Any] = [
        payload.get("details_url"),
        payload.get("review_details_url"),
        _get(check_run, "details_url"),
        _get(payload, "spec", "details_url"),
    ]
    details_url = next((value for value in map(_url, details_candidates) if value), None)

    run_candidates: list[Any] = [
        payload.get("run_id"),
        payload.get("review_run_id"),
        _run_id_from_url(details_url),
    ]
    run_id = next((value for value in map(_positive_int, run_candidates) if value), None)

    return {
        "repo": repo,
        "pr": pr,
        "head_sha": head_sha,
        "head_ref": head_ref,
        "base_sha": base_sha,
        "details_url": details_url,
        "run_id": run_id,
    }


def _verdict_from_text(text: object) -> str:
    if not isinstance(text, str) or not text:
        return ""
    match = VERDICT_RE.search(text)
    if match:
        verdict = match.group(1).strip().lower()
        if verdict in VERDICTS:
            return verdict
    match = TITLE_VERDICT_RE.search(text)
    if match:
        label = match.group(1).strip().lower()
        if label.startswith(("reviewer unavailable", "unavailable")):
            return "unavailable"
        if label.startswith("approve"):
            return "approve"
        if label.startswith("reject"):
            return "reject"
    if "reviewer unavailable" in text.lower():
        return "unavailable"
    return ""


def _explicit_verdict(value: object) -> str:
    """Голый вердикт в явном поле: ``reject`` / ``unavailable: ...``."""
    if not isinstance(value, str):
        return ""
    token = value.strip().strip("`'\"").lower()
    if token in VERDICTS:
        return token
    if token.startswith("unavailable"):
        return "unavailable"
    return ""


def _verdict(
    payload: dict[str, Any],
    check_run: dict[str, Any] | None,
    spec_in: Mapping[str, Any],
) -> str:
    explicit = _explicit_verdict(payload.get("verdict")) or _explicit_verdict(
        spec_in.get("verdict")
    )
    if explicit:
        return explicit
    candidates: list[Any] = []
    if check_run:
        candidates += [
            _get(check_run, "output", "summary"),
            _get(check_run, "output", "title"),
        ]
    candidates += [
        payload.get("comment"),
        payload.get("body"),
        payload.get("summary"),
        payload.get("title"),
        spec_in.get("verdict"),
    ]
    for candidate in candidates:
        verdict = _verdict_from_text(candidate)
        if verdict:
            return verdict
    # Последний resort: conclusion check-run'а. success -- только approve;
    # failure без текста -- fail-closed reject (approve невозможен).
    conclusion = str(_get(check_run, "conclusion") or "").strip().lower()
    if conclusion == "success":
        return "approve"
    if conclusion == "failure":
        return "reject"
    return ""


# -------------------------------------------------------------------- reasons
def _as_reason_list(value: object) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, (list, tuple)):
        out: list[str] = []
        for item in value:
            if isinstance(item, str) and item.strip():
                out.append(item)
            elif isinstance(item, (int, float)) and not isinstance(item, bool):
                out.append(str(item))
        return out
    return []


def _strip_bullet(line: str) -> str:
    text = line.strip()
    if text.startswith(("- ", "* ", "• ")):
        return text[2:].strip()
    numbered = re.match(r"^\d+[.)]\s+(.*)$", text)
    return numbered.group(1).strip() if numbered else text


def _is_diagnostic(line: str) -> bool:
    low = line.strip().lower()
    return any(low.startswith(prefix) for prefix in _DIAGNOSTIC_PREFIXES)


def _tail_reasons(lines: Iterable[str]) -> list[str]:
    out: list[str] = []
    for raw in lines:
        line = _strip_bullet(raw)
        if not line or _is_diagnostic(line):
            continue
        out.append(line)
    return out


def _summary_reasons(summary: object) -> list[str]:
    """Причины из check-run summary: хвост после model_attempts (или буллеты)."""
    text = _clean_text(summary)
    lines = text.splitlines()
    start: int | None = None
    for index, line in enumerate(lines):
        if line.strip().lower().startswith("model_attempts:"):
            start = index + 1
    if start is not None:
        return _tail_reasons(lines[start:])
    bullets = [
        line
        for line in lines
        if line.strip().startswith(("- ", "* ", "• "))
        or re.match(r"^\d+[.)]\s+", line.strip())
    ]
    return _tail_reasons(bullets)


def _comment_reasons(comment: object) -> list[str]:
    text = _clean_text(comment)
    marker = "Причины:"
    if marker not in text:
        return []
    return _tail_reasons(text.split(marker, 1)[1].splitlines())


def _collect_reasons(
    payload: dict[str, Any],
    check_run: dict[str, Any] | None,
    spec_in: Mapping[str, Any],
) -> list[str]:
    reasons: list[str] = []
    reasons += _as_reason_list(payload.get("reasons"))
    reasons += _as_reason_list(payload.get("points"))
    reasons += _as_reason_list(spec_in.get("points"))
    reasons += _comment_reasons(payload.get("comment") or payload.get("body"))
    if check_run:
        reasons += _summary_reasons(_get(check_run, "output", "summary"))
    return reasons


# ---------------------------------------------------------------- task spec
def prior_records(prior: object) -> list[dict[str, Any]]:
    """Нормализовать prior-записи: task-spec или {pr, head_sha, run_id}."""
    if prior is None:
        return []
    if isinstance(prior, Mapping):
        for key in ("tasks", "signals", "prior", "emitted"):
            if isinstance(prior.get(key), (list, tuple)):
                return prior_records(prior[key])
        items: Iterable[Any] = [prior]
    elif isinstance(prior, (list, tuple)):
        items = prior
    else:
        return []
    records: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, Mapping):
            continue
        spec = item.get("spec") if isinstance(item.get("spec"), Mapping) else {}
        pr = _positive_int(item.get("pr"))
        head_sha = _sha(item.get("head_sha")) or _sha(spec.get("head_sha"))
        run_id = _positive_int(item.get("run_id")) or _positive_int(
            item.get("review_run_id")
        )
        if run_id is None:
            run_id = _positive_int(spec.get("review_run_id"))
        records.append({"pr": pr, "head_sha": head_sha, "run_id": run_id})
    return records


def _signal_key(record: Mapping[str, Any]) -> tuple[Any, Any, Any]:
    return (record.get("pr"), record.get("head_sha"), record.get("run_id"))


def _select_points(
    explicit: Iterable[str],
    reasons: Iterable[str],
    summary: object,
    secrets: Iterable[str],
) -> list[str]:
    candidates: list[str] = []
    candidates += [item for item in explicit if isinstance(item, str)]
    candidates += [item for item in reasons if isinstance(item, str)]
    candidates += [
        _strip_bullet(line)
        for line in _clean_text(summary).splitlines()
        if line.strip().startswith(("- ", "* ", "• "))
        or re.match(r"^\d+[.)]\s+", line.strip())
    ]
    points: list[str] = []
    seen: set[str] = set()
    for candidate in candidates:
        text = _field_text(
            candidate, limit=MAX_POINT_CHARS, secrets=secrets, collapse=True
        )
        if not text or set(text) <= {"*", ".", "•"}:
            continue
        key = text.lower()
        if key in seen:
            continue
        seen.add(key)
        points.append(text)
        if len(points) >= MAX_POINTS:
            break
    return points


def _fit_points(
    title: str, summary: str, instruction: str, points: list[str]
) -> list[str]:
    """Обрезать points так, чтобы суммарный текст уложился в лимит контракта."""
    total = len(title) + len(summary) + len(instruction)
    kept: list[str] = []
    for point in points:
        if total + len(point) > MAX_TOTAL_TEXT_CHARS:
            break
        kept.append(point)
        total += len(point)
    return kept


def _rendered_bytes(spec: Mapping[str, Any]) -> int:
    """Размер JSON ровно в том виде, в каком его пишет CLI (indent=2, UTF-8)."""
    return len(
        (json.dumps(spec, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    )


def _verdict_title(title: str) -> bool:
    return (
        re.fullmatch(
            r"meta-review:\s*(reject|approve|reviewer unavailable)",
            title.strip(),
            re.IGNORECASE,
        )
        is not None
    )


def is_runnable(spec: Mapping[str, Any] | None) -> bool:
    """Может ли task-spec быть запущен: capped-сигнал не запускается."""
    if not isinstance(spec, Mapping):
        return False
    inner = spec.get("spec")
    return not (isinstance(inner, Mapping) and inner.get("capped") is True)


def build_task_spec(
    payload: object,
    *,
    prior: object = (),
    cap: int = CAP,
    secrets: Iterable[str] = (),
) -> tuple[dict[str, Any] | None, str]:
    """Построить task-spec kind=meta-review из данных meta-review.

    Возвращает ``(spec, reason)``: ``spec`` -- канонический JSON или None
    (approve/unavailable/дубль/мусор), ``reason`` -- короткая причина без
    значений секретов. Для capped-сигнала spec возвращается с
    ``spec.capped=true`` (validator work#81 такой прогон не запустит).
    """
    if type(cap) is not int or cap < 1:
        raise TaskSpecError("cap must be a positive integer")
    if not isinstance(payload, dict):
        return None, "meta-review data is not a JSON object"

    secrets = tuple(secrets or ())
    check_run = _check_run(payload)
    pull = _pull(payload)
    spec_in = _as_mapping(payload.get("spec"))
    coords = _coordinates(payload, check_run, pull)
    repo = coords["repo"]
    pr = coords["pr"]
    head_sha = coords["head_sha"]
    run_id = coords["run_id"]
    details_url = coords["details_url"]

    verdict = _verdict(payload, check_run, spec_in)
    reasons = _collect_reasons(payload, check_run, spec_in)
    first_reason = next(
        (reason for reason in reasons if reason.strip()), ""
    )

    if verdict == "approve":
        return None, "meta-review approve: no fix task"
    if verdict == "unavailable":
        detail = _field_text(
            first_reason or "reviewer unavailable",
            limit=300,
            secrets=secrets,
            collapse=True,
        )
        return None, f"meta-review unavailable: {detail}"
    if verdict != "reject":
        return None, (
            "no usable meta-review verdict (expected reject/approve/unavailable)"
        )

    if repo is None:
        return None, "missing or invalid repo (owner/name)"
    if pr is None:
        return None, "missing or invalid PR number"
    if head_sha is None:
        return None, "missing or invalid head SHA (exact 40 lowercase hex)"
    if coords["base_sha"] is None:
        # Consumer (work#81) требует base_sha у канонической спеки: без него
        # задача не запустится, поэтому producer её не выпускает.
        return None, "missing or invalid base_sha (exact 40 lowercase hex)"

    records = prior_records(prior)
    # Cap считается по PR: записи без head_sha -- мусор, они не сигналы.
    signals = {
        _signal_key(record)
        for record in records
        if record.get("pr") == pr and record.get("head_sha")
    }
    key = (pr, head_sha, run_id)
    if key in signals:
        return None, (
            f"duplicate meta-review signal: pr={pr} head={head_sha[:12]} "
            f"run={run_id if run_id is not None else 'unknown'}"
        )

    capped = len(signals) >= cap
    if payload.get("capped") is True or spec_in.get("capped") is True:
        capped = True
    remaining = max(1, cap - len(signals))

    title_src = payload.get("title") or spec_in.get("title") or ""
    title = _field_text(
        title_src, limit=MAX_TITLE_CHARS, secrets=secrets, collapse=True
    )
    if not title or _verdict_title(title):
        title = (
            f"Fix meta-review findings on {repo}#{pr} at {head_sha[:12]}"
        )

    summary_src = payload.get("summary") or spec_in.get("summary") or ""
    summary = _field_text(
        summary_src, limit=MAX_SUMMARY_CHARS, secrets=secrets
    ).strip()

    extra = payload.get("extra_points")
    if isinstance(extra, str):
        extra = [extra]
    elif not isinstance(extra, (list, tuple)):
        extra = ()
    points = _select_points(extra, reasons, summary_src, secrets)
    if not summary and points:
        summary = _truncate(
            "\n".join(f"- {point}" for point in points[:5]), MAX_SUMMARY_CHARS
        )
    if not summary and not points:
        return None, "meta-review reject without findings (empty title/summary/points)"

    instruction = _field_text(
        spec_in.get("instruction")
        or payload.get("instruction")
        or DEFAULT_INSTRUCTION,
        limit=MAX_INSTRUCTION_CHARS,
        secrets=secrets,
    ).strip() or DEFAULT_INSTRUCTION

    points = _fit_points(title, summary, instruction, points)

    spec: dict[str, Any] = {
        "kind": TASK_KIND,
        "repo": repo,
        "pr": pr,
        "head_sha": head_sha,
        "base_sha": coords["base_sha"],
    }
    if coords["head_ref"]:
        spec["head_ref"] = coords["head_ref"]
    spec["spec"] = {
        "title": title,
        "summary": summary,
        "points": points,
        "instruction": instruction,
        "capped": capped,
        "review_run_id": run_id,
        "details_url": details_url,
    }
    spec["constraints"] = {"no_repeat_sha": True, "max_attempts": remaining}
    spec["token_scope"] = dict(TOKEN_SCOPE)

    # Consumer читает файл спеки с жёстким потолком 65536 байт: символьные
    # лимиты его не гарантируют (мультибайтный UTF-8), поэтому хвостовые
    # пункты отбрасываются, пока отрендеренный JSON не влезет.
    while spec["spec"]["points"] and _rendered_bytes(spec) > MAX_SPEC_BYTES:
        spec["spec"]["points"].pop()

    validate_contract(spec)
    if capped:
        return spec, f"cap {cap} reached for PR #{pr}: owner triage required"
    return spec, f"meta-review reject task for PR #{pr} at {head_sha[:12]}"


# ------------------------------------------------------------ contract check
def validate_contract(spec: object) -> None:
    """Локальная проверка контракта task-spec (work#81) для kind=meta-review.

    Повторяет ограничения validator'а (поля, типы, лимиты, forbidden-формы,
    token_scope ceiling), но не заменяет его: wiring валидирует task_spec.py
    в work-репозитории. Ошибка называет только поле, никогда значение.
    """
    _require(isinstance(spec, dict), f"task-spec must be an object (got {_describe(spec)})")
    data = spec
    assert isinstance(data, dict)
    unknown = sorted(set(data) - TOP_LEVEL_FIELDS)
    _require(
        not unknown,
        "unknown field(s) in task-spec: " + ", ".join(_safe_name(k) for k in unknown[:5]),
    )
    _require(data.get("kind") == TASK_KIND, "kind must be meta-review")
    _require(_repo(data.get("repo")) is not None, "repo must be owner/name")
    _require(_positive_int(data.get("pr")) is not None, "pr must be a positive integer")
    _require(_sha(data.get("head_sha")) is not None, "head_sha must be exact 40-hex lowercase")
    if data.get("head_ref") is not None:
        _require(_ref(data.get("head_ref")) is not None, "head_ref must be a valid branch")
    _require(
        _sha(data.get("base_sha")) is not None,
        "base_sha is required for kind=meta-review (exact 40-hex lowercase)",
    )

    inner = data.get("spec")
    _require(isinstance(inner, dict), f"spec must be an object (got {_describe(inner)})")
    assert isinstance(inner, dict)
    unknown = sorted(set(inner) - SPEC_FIELDS)
    _require(
        not unknown,
        "unknown field(s) in spec: " + ", ".join(_safe_name(k) for k in unknown[:5]),
    )
    _require(SPEC_FIELDS <= set(inner), "spec is missing required fields")
    for field, limit in (
        ("title", MAX_TITLE_CHARS),
        ("summary", MAX_SUMMARY_CHARS),
        ("instruction", MAX_INSTRUCTION_CHARS),
    ):
        value = inner.get(field)
        _require(isinstance(value, str), f"spec.{field} must be a string")
        _require(len(value) <= limit, f"spec.{field} exceeds {limit} characters")
        _require(CONTROL_RE.search(value) is None, f"spec.{field} contains control characters")
        _require(
            not find_forbidden_forms(value),
            f"spec.{field} contains a forbidden form",
        )
    points = inner.get("points")
    _require(isinstance(points, list), "spec.points must be a list")
    assert isinstance(points, list)
    _require(len(points) <= MAX_POINTS, f"spec.points has more than {MAX_POINTS} items")
    for point in points:
        _require(isinstance(point, str), "spec.points items must be strings")
        _require(len(point) <= MAX_POINT_CHARS, "spec.points item exceeds limit")
        _require(not find_forbidden_forms(point), "spec.points item contains a forbidden form")
    total = (
        len(inner["title"])
        + len(inner["summary"])
        + len(inner["instruction"])
        + sum(len(point) for point in points)
    )
    _require(total <= MAX_TOTAL_TEXT_CHARS, "spec text exceeds total limit")
    _require(type(inner.get("capped")) is bool, "spec.capped must be a boolean")
    if inner.get("review_run_id") is not None:
        _require(
            _positive_int(inner.get("review_run_id")) is not None,
            "spec.review_run_id must be a positive integer or null",
        )
    if inner.get("details_url") is not None:
        _require(_url(inner.get("details_url")) is not None, "spec.details_url must be an http(s) URL or null")

    constraints = data.get("constraints")
    _require(isinstance(constraints, dict), "constraints must be an object")
    assert isinstance(constraints, dict)
    _require(set(constraints) == CONSTRAINT_FIELDS, "constraints must have no_repeat_sha and max_attempts only")
    _require(constraints.get("no_repeat_sha") is True, "constraints.no_repeat_sha must be true")
    max_attempts = constraints.get("max_attempts")
    _require(
        type(max_attempts) is int and 1 <= max_attempts <= MAX_ATTEMPTS,
        f"constraints.max_attempts must be between 1 and {MAX_ATTEMPTS}",
    )

    scope = data.get("token_scope")
    _require(isinstance(scope, dict), "token_scope must be an object")
    assert isinstance(scope, dict)
    _require(set(scope) == TOKEN_SCOPE_FIELDS, "token_scope must have contents/pull_requests/actions only")
    _require(scope.get("contents") == "read", "token_scope.contents must be read for meta-review")
    _require(scope.get("pull_requests") in ("read", "write"), "token_scope.pull_requests must be read or write")
    _require(scope.get("actions") == "read", "token_scope.actions must be read")

    # Проверка байт -- последней: к этому моменту все поля уже типизированы,
    # и рендер JSON не может упасть на несериализуемом значении.
    _require(
        _rendered_bytes(data) <= MAX_SPEC_BYTES,
        f"task-spec exceeds {MAX_SPEC_BYTES} bytes when rendered",
    )


# ----------------------------------------------------------------------- CLI
def _read_json(path: str) -> Any:
    if path in ("", "-"):
        text = sys.stdin.read(MAX_INPUT_FILE_BYTES + 1)
        if len(text) > MAX_INPUT_FILE_BYTES:
            raise ValueError(f"stdin exceeds {MAX_INPUT_FILE_BYTES} bytes")
        return json.loads(text) if text.strip() else {}
    return json.loads(_read_bounded_text_file(Path(path), MAX_INPUT_FILE_BYTES))


def _load_prior(args: argparse.Namespace) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    if args.prior:
        records += prior_records(_read_json(args.prior))
    if args.state and Path(args.state).exists():
        records += prior_records(_read_json(args.state))
    return records


def _append_state(path: str, spec: Mapping[str, Any]) -> None:
    target = Path(path)
    existing: list[Any] = []
    if target.exists():
        loaded = _read_json(str(target))
        if isinstance(loaded, list):
            existing = loaded
    inner = spec.get("spec") if isinstance(spec.get("spec"), Mapping) else {}
    existing.append(
        {
            "pr": spec.get("pr"),
            "head_sha": spec.get("head_sha"),
            "run_id": inner.get("review_run_id"),
        }
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(existing, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def _apply_overrides(payload: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    data = dict(payload)
    for arg_name, field in (
        ("repo", "repo"),
        ("pr", "pr"),
        ("head_sha", "head_sha"),
        ("head_ref", "head_ref"),
        ("base_sha", "base_sha"),
        ("run_id", "run_id"),
        ("details_url", "details_url"),
        ("verdict", "verdict"),
    ):
        value = getattr(args, arg_name, "")
        if value not in ("", None):
            data[field] = value
    extra: list[str] = []
    for value in args.point or ():
        extra.append(value)
    for value in args.reason or ():
        extra.append(value)
    if extra:
        current = data.get("extra_points")
        data["extra_points"] = (
            list(current) if isinstance(current, (list, tuple)) else []
        ) + extra
    return data


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Build a JSON task-spec kind=meta-review from meta-review "
            "verdict/check-run data."
        )
    )
    parser.add_argument("--input", default="-", help="JSON file or '-' for stdin")
    parser.add_argument("--out", default="", help="write the task-spec JSON here")
    parser.add_argument("--prior", default="", help="JSON with prior signals (task-specs or {pr, head_sha, run_id})")
    parser.add_argument("--state", default="", help="JSON state file: read prior signals and append the new one")
    parser.add_argument("--repo", default="")
    parser.add_argument("--pr", default="")
    parser.add_argument("--head-sha", default="")
    parser.add_argument("--head-ref", default="")
    parser.add_argument("--base-sha", default="")
    parser.add_argument("--run-id", default="")
    parser.add_argument("--details-url", default="")
    parser.add_argument("--verdict", default="")
    parser.add_argument("--point", action="append", default=[], help="extra reject point")
    parser.add_argument("--reason", action="append", default=[], help="extra reject reason")
    parser.add_argument("--cap", type=int, default=CAP)
    parser.add_argument("--secret-env", action="append", default=[], help="env var with a secret value to mask")
    parser.add_argument("--no-env-secrets", action="store_true", help="do not auto-mask secret env values")
    parser.add_argument("--quiet", action="store_true", help="no stdout for a built task")
    args = parser.parse_args(argv)

    try:
        payload = _read_json(args.input)
    except (OSError, ValueError) as exc:
        print(f"meta_review_task: cannot read input: {type(exc).__name__}", file=sys.stderr)
        return 2
    if not isinstance(payload, dict):
        print("meta_review_task: no task: meta-review data is not a JSON object", file=sys.stderr)
        return 0

    payload = _apply_overrides(payload, args)
    secrets: list[str] = []
    if not args.no_env_secrets:
        secrets += secret_values_from_env()
    for name in args.secret_env:
        value = os.environ.get(name, "")
        if value:
            secrets.append(value)

    try:
        prior = _load_prior(args)
        task, reason = build_task_spec(payload, prior=prior, cap=args.cap, secrets=secrets)
    except (OSError, ValueError, TaskSpecError) as exc:
        print(f"meta_review_task: {exc}", file=sys.stderr)
        return 2

    if task is None:
        print(f"meta_review_task: no task: {reason}", file=sys.stderr)
        return 0

    rendered = json.dumps(task, ensure_ascii=False, indent=2) + "\n"
    if args.out:
        target = Path(args.out)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(rendered, encoding="utf-8")
    if args.state:
        _append_state(args.state, task)
    if not args.quiet:
        print(rendered, end="")
    if task["spec"]["capped"]:
        print(f"meta_review_task: warning: {reason}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
