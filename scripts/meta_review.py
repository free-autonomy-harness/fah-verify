#!/usr/bin/env python3
"""P-H2.7b: независимый LLM-ревьюер meta-edit, kernel и manual-channel PR.

Ревьюер живёт во внешнем репозитории проверяющего, куда у ворка агента нет
пути. Он читает diff PR и публикует check run ``meta-review`` на head SHA PR.
Существующие режимы выбираются по самому PR, без параметров:

- **meta-edit** (label ``harness:meta-edit``): читает урок-источник
  (lesson id из тела PR + снимок ``memory/published.json`` в
  work-репозитории), ровно один файл из allow-list;
- **kernel** (ветка ``harness/issue-*``, без meta-edit label): kernel PR в
  kernel repo — multi-file разрешён, урок не требуется; diff проверяется
  на соответствие задаче из issue (явная ссылка ``owner/repo#N``/URL issue из
  owned org в body PR → ``issues/<n>`` → issue в репозитории PR) и на
  безопасность (immune-пути ``manage-settings/`` и ``verify/`` запрещены).

Дополнительно существует **manual-channel**: этот режим включается только
явным CLI-флагом ``--mode manual-channel`` и никогда не выводится из имени
ветки. Он требует строгий channel id и точный head SHA; issue-контекст можно
передать из другого репозитория явно.

Fail-closed по всем фронтам:

- нет ни одного ключа reviewer-цепочки (``REVIEW_API_KEY`` explicit,
  SubQ family ``SUBQ_API_KEY.._16``, NVIDIA Q2) → conclusion ``failure`` +
  комментарий «reviewer unavailable»; approve без ключа невозможен;
  ключ одного провайдера никогда не отправляется на endpoint другого;
- непарсимый/пустой ответ LLM → ``failure``;
- guard- провал (label, allow-list, immune-пути, lesson/issue) → ``failure``
  с причиной;
- любой сбой до вердикта → ``failure`` (никаких «мягких» success);
- вердикт LLM — единственный путь к ``success``;
- усечённый diff (``prepare_diff`` > ``MAX_DIFF_CHARS``): approve запрещён
  (``diff truncated``); файл без ``patch`` по files API при усечении
  сначала пробуется покрыть blob-fallback'ом (содержимое removed/modified
  тянется blob-ами из base и синтезируется в обычные diff-секции,
  kernel-PR#282), после чего review идёт чанками по ПОЛНОМУ diff'у;
  если fallback не удался (404, бинарный, слишком большой blob) —
  детерминированный reject до LLM независимо от модели, имя файла в причине.

Контракт с доверенным merger'ом (``fah-manage-settings``): merger требует, чтобы
check run ``meta-review`` на том же head SHA был ``success`` и создан строго
App'ом ревьюера (merger аутентифицирует вердикт по App id), поэтому
``meta-review`` на новом head после rebase нужно ставить заново.

Идемпотентность (T133 PR-V1, ``--skip-existing``): перед новым ревью
проверяются check runs на exact head SHA. Переиспользуется только САМЫЙ
СВЕЖИЙ (по id) completed ``success`` run от reviewer App, чей
``details_url`` ведёт на workflow run репозитория ревьюера, а
опубликованный в summary ``Base: <sha>`` (metadata-блок ДО
``diff_truncated:``) равен текущему base SHA PR. Это ровно reuse-контракт
merger'а (PR-M2): skip -- подмножество его решения, поэтому merger,
который сам не стал бы переиспользовать вердикт, никогда не получит
проглоченный dispatch. Completed failure/reject/unavailable НЕ
переиспользуются: retry-matrix merger'а (``unavailable`` -- один повтор,
``reject`` -- новый head) иначе потеряла бы повтор. Сбой чтения
check-runs -- fail-closed: ограниченные повторы с backoff только для
403/429/5xx/сети, затем явная ошибка; это НЕ «прогона нет» (тихое ревью)
и НЕ skip без проверки.
"""
from __future__ import annotations

import argparse
import base64
import difflib
import errno
import http.client
import inspect
import json
import os
import random
import re
import socket
import stat
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# Параллельные потоки ревью (схема владельца 2026-12-17): декларативный
# список stream → ordered models живёт в review_streams (единый источник
# правды ревьюера), meta_review только строит цепочку и ведёт audit trail.
sys.path.insert(0, str(Path(__file__).resolve().parent))

import review_streams  # noqa: E402
from review_streams import StreamConfigError  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]

# Cross-origin redirect с Bearer-токеном (GH_TOKEN / ключ ревьюера) не должен
# уходить на чужой хост: свой HTTPRedirectHandler снимает/блокирует редирект
# при смене origin (scheme, hostname, effective port). Тесты подменяют
# ``urllib.request.urlopen`` — уважаем подмену, иначе идём через opener.
_STDLIB_URLOPEN = urllib.request.urlopen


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
PROMPT_PATH = ROOT / "review" / "meta_review_prompt.md"
KERNEL_PROMPT_PATH = ROOT / "review" / "kernel_review_prompt.md"
TARGET_REGISTER_PROMPT_PATH = ROOT / "review" / "target_register_review_prompt.md"
MANUAL_CHANNEL_PROMPT_PATH = ROOT / "review" / "manual_channel_review_prompt.md"

NVIDIA_URL = "https://integrate.api.nvidia.com/v1/chat/completions"
# Прямой провайдер SubQ (OpenAI-compatible Chat Completions; ключи —
# env SUBQ_API_KEY (ключ 1) и SUBQ_API_KEY_2..16 (service-очередь),
# ставятся секретами workflow, значений в коде нет).
# Модель с префиксом "subq/" в streams маршрутизируется сюда вместо
# NVIDIA (upstream model id — без префикса: subq-savant-1.4).
SUBQ_URL = "https://api.subq.ai/v1/chat/completions"
SUBQ_MODEL_PREFIX = "subq/"
# FreeLLMAPI -- OpenAI-compatible роутер (модель auto). Endpoint задаётся
# env HARNESS_FREELLMAPI_BASE_URL (repo variable), значение по умолчанию
# документировано в README: http://localhost:3001/v1. Ключ -- FREELLMAPI_KEY
# (секрет workflow); значений в коде нет.
FREELLMAPI_URL_ENV = "HARNESS_FREELLMAPI_BASE_URL"
FREELLMAPI_URL_DEFAULT = "http://localhost:3001/v1"
FREELLMAPI_MODEL_PREFIX = "freellmapi/"
DEFAULT_MODEL = "nvidia/nemotron-3-ultra-550b-a55b"
# Fallback-цепочка ревьюера: REVIEW_MODEL (--model) — первичная модель, затем
# известные рабочие модели (по умолчанию Nemotron; env
# REVIEW_FALLBACK_MODELS — comma-list). Нужна для больших diff, где
# первичная модель уходит в read timeout (живой факт 2026-12-12:
# inkling-2-small на ~48KB > 600s).
# Fail-closed сохраняется: fallback пробуется при ошибке вызова И при
# непарсимом ответе; распарсенный вердикт reject/approve уже полученной
# модели не переспрашивается у другой, а недоступность всех моделей даёт
# conclusion=failure, не approve.
FALLBACK_MODELS = ("nvidia/nemotron-3-ultra-550b-a55b",)
# Deadline-aware бюджет цепочки (PR-3): бюджет считается от начала review,
# timeout каждой попытки ограничен остатком за вычетом резерва на
# публикацию результата. Env-переопределения — REVIEW_BUDGET_SECONDS /
# REVIEW_LLM_TIMEOUT / REVIEW_MAX_ATTEMPTS / REVIEW_FALLBACK_MODELS;
# мусор в них — ReviewError (fail-closed), а не молчаливый default.
DEFAULT_BUDGET_SECONDS = 1500
DEFAULT_MAX_ATTEMPTS = 2
PUBLISH_RESERVE_SECONDS = 60
PUBLISH_RESERVE = PUBLISH_RESERVE_SECONDS
MIN_REMAINING_SECONDS = 60
# Preflight доступности кандидатов ПЕРЕД полным циклом попыток (FIX
# provider-preflight): короткая дешёвая проба каждой пары (модель, ключ),
# чтобы мёртвый провайдер/модель отсеивались за секунды, а не выжигали весь
# бюджет ревью основными попытками (deadline между SSE-событиями).
# Таймаут пробы на порядки меньше LLM_TIMEOUT (600 с) и всегда ограничен
# остатком бюджета. Env REVIEW_PREFLIGHT_TIMEOUT: 0/не задан отключает
# пробу (она стоит дополнительных вызовов модели), meta-review workflow
# включает её этим значением. Проба не ретраится и не даёт вердикта: её
# ошибка только отсеивает кандидата, а ошибки не превращаются в success
# (fail-closed).
PREFLIGHT_TIMEOUT_SECONDS = 10
# Минимальный запрос пробы: один короткий ответ, не verdict-JSON.
PREFLIGHT_PROMPT = "Reply with the single word: OK"
# Один повтор ТОЙ ЖЕ модели при HTTP 5xx/read timeout: jitter-backoff
# 5–15 с в пределах общего бюджета. Повтор не расширяет цепочку моделей:
# distinct-моделей по-прежнему не больше max_attempts (default 2), третья
# модель случайно не появляется.
RETRY_BACKOFF_MIN_SECONDS = 5.0
RETRY_BACKOFF_MAX_SECONDS = 15.0
MAX_RETRY_PER_MODEL = 1
CHECK_RUN_NAME = "meta-review"
# T133 PR-V1 (идемпотентность meta-review): чтение check runs exact SHA всеми
# страницами (``filter=all``) и bounded повторы только для временных сбоев.
# 403/429 -- backoff, не tight-retry (STOP-10 спеки T133); после исчерпания
# попыток -- явная ошибка (fail-closed), не «прогона нет» и не skip.
CHECK_RUN_LIST_PER_PAGE = 100
CHECK_RUN_LIST_MAX_PAGES = 10
CHECK_RUN_LIST_ATTEMPTS = 3
CHECK_RUN_LIST_BACKOFF_SECONDS = (2.0, 4.0)
CHECK_RUN_LIST_RETRYABLE_STATUSES = frozenset({403, 429, 500, 502, 503, 504})
# Metadata-блок summary check run'а (контракт _publish): ровно одна строка
# ``Base: <sha>`` ДО ``diff_truncated:``. Причины вердикта публикуются ПОСЛЕ
# маркера и недоверенны -- Base оттуда не читается (prompt-injection не может
# подделать привязку reuse к другому base).
_BASE_LINE_RE = re.compile(r"^Base: ([0-9a-f]{40})$", re.MULTILINE)
_METADATA_END_MARKER = "diff_truncated:"
PR_LABEL = "harness:meta-edit"
MODE_AUTO = "auto"
MODE_MANUAL_CHANNEL = "manual-channel"

# Allow-list P-H2.5: только literal exact paths относительно корня
# target-репозитория (именно так их отдаёт GitHub PR files API). Никакой
# нормализации/алиасов — иначе два разных файла сводятся к одному имени
# allow-list'а (path-alias bypass).
ALLOWED_FILES = frozenset({"scripts/prompt.md", "memory/playbook.md"})

# 200k: типичный большой rename-PR укладывается с запасом (fah-console#21 —
# 147 324 симв. diff отвергался при 120k); ≈50–60k токенов безопасно для
# контекста модели. Лимит не ослабляет fail-closed усечение: diff больше
# MAX_DIFF_CHARS по-прежнему режется, а approve при усечении запрещён.
MAX_DIFF_CHARS = 200_000
# GitHub отдаёт не больше 3000 файлов на PR через files API (pagination cap).
# Если PR объявляет больше или отдано меньше объявленного — diff неполный,
# ревьюить нельзя (fail-closed).
MAX_PR_FILES = 3000
# Усечение сигнализируется заголовком ДО diff-контента (модель видит это
# первой строкой блока, а не только в хвосте) и прежним маркером в конце.
DIFF_TRUNCATED_HEADER = (
    "... (diff обрезан / diff truncated: показан только префикс diff, "
    "остаток не виден ревьюеру)"
)
DIFF_TRUNCATED_MARKER = "... (diff обрезан)"
# Групповое ревью diff'а по файлам (T10). Включается только для
# неусечённого diff'а в коридоре (CHUNK_THRESHOLD_CHARS, MAX_DIFF_CHARS]:
# меньше порога — прежний single-call дешевле, больше лимита — diff уже
# усечён и approve запрещён. Чанкинг не меняет ни цепочку моделей, ни
# check-run: он лишь делит ОДИН review на несколько вызовов модели.
# CHUNK_MAX_CHARS — мягкий лимит упаковки: hunk нельзя разрезать, поэтому
# одиночный файл больше лимита идёт отдельным oversized-чанком, а жёстким
# пределом остаётся MAX_DIFF_CHARS. Env-переопределения
# REVIEW_CHUNK_THRESHOLD_CHARS / REVIEW_CHUNK_MAX_CHARS / REVIEW_MAX_CHUNKS
# валидируются через _resolve_int (мусор → ReviewError → unavailable).
CHUNK_THRESHOLD_CHARS = 60_000
CHUNK_MAX_CHARS = 40_000
MAX_CHUNKS = 8
_MAX_CHUNK_THRESHOLD = MAX_DIFF_CHARS
_MAX_CHUNK_CHARS = MAX_DIFF_CHARS
_MAX_CHUNKS_CAP = 32
# Blob-fallback файлов без patch (kernel-PR#282): files API опускает patch
# у слишком больших файлов; содержимое тянется blob-ами из base и
# синтезируется в обычные diff-секции, чтобы ревьюер видел содержимое,
# а не реджектил вслепую.
# BLOB_FETCH_MAX_BYTES: blob больше этого размера не может быть полностью
# покрыт чанками ревьюера — ReviewError с именем файла (fail-closed),
# а не тихая потеря содержимого.
# BLOB_SECTION_MAX_CHARS: синтезированные секции удалённых файлов нарезаются
# батчами строк до этого размера (hunk нельзя резать, но удаление — это
# сплошные диапазоны строк с корректными номерами, поэтому батчи честны).
# BLOB_INFO_CONTEXT_LINES: крайние строки в секции-информации для modified
# файлов, чей полный base-vs-head diff не помещается в MAX_DIFF_CHARS.
# MAX_FORCED_CHUNKS: лимит чанков force_full-планирования (планирование по
# полному diff'у после успешного blob-fallback); превышение — fail-closed
# ReviewError, а не молчаливый возврат к усечённому single-call'у.
BLOB_FETCH_MAX_BYTES = 1_000_000
# BLOB_TOTAL_MAX_CHARS: общий cap скопированного blob-fallback контента на
# весь PR (per-blob cap BLOB_FETCH_MAX_BYTES остаётся): несколько файлов по
# ~1MB не должны собирать много-MB prompt. Превышение — fail-closed
# ReviewError с именем файла.
# BLOB_MODIFIED_MAX_FILES: modified-файл без patch копируется целиком
# (base+head) и дороже removed (только base) — не больше 4 на PR.
BLOB_TOTAL_MAX_CHARS = 2_000_000
BLOB_MODIFIED_MAX_FILES = 4
BLOB_SECTION_MAX_CHARS = CHUNK_MAX_CHARS
BLOB_INFO_CONTEXT_LINES = 40
# BLOB_INFO_LINE_MAX_CHARS: предел длины ОДНОЙ preview-строки в
# секции-информации oversized-файла. Без него файл с очень длинными
# строками (minified JS, однострочные JSON) раздувал секцию до сотен KB:
# diff превышал MAX_DIFF_CHARS, prepare_diff усекал его и ревью
# детерминированно реджектилось вместо chunks-пути. Клип применяется только
# к preview-строкам base/head, с маркером «… (+N chars)» вместо остатка.
BLOB_INFO_LINE_MAX_CHARS = 300
MAX_FORCED_CHUNKS = _MAX_CHUNKS_CAP
# Потолок чтения repo-owned prompt-шаблонов review/*.md (meta/kernel/
# target-register/manual-channel): файлы — единицы-десятки КБ; cap выровнен
# с BLOB_FETCH_MAX_BYTES выше. Читаем limit + 1 байт; превышение/симлинк/
# не-regular — OSError (тот же путь, что прежний read_text), без unbounded
# read().
MAX_PROMPT_FILE_BYTES = BLOB_FETCH_MAX_BYTES
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
GITHUB_RESPONSE_MAX_BYTES = 16 * 1024 * 1024
ERROR_BODY_MAX_BYTES = 65_536
SSE_MAX_LINE_BYTES = 1024 * 1024
SSE_MAX_EVENT_BYTES = 4 * 1024 * 1024
SSE_MAX_CONTENT_CHARS = 4 * 1024 * 1024


def _read_bounded_bytes(
    resp: Any,
    max_bytes: int,
    *,
    label: str = "HTTP response",
    raise_on_limit: bool = True,
) -> bytes:
    """Прочитать HTTP-ответ с жёстким потолком max_bytes (без OOM)."""
    try:
        payload = resp.read(max_bytes + 1)
    except TypeError:
        # Тестовые моки с сигнатурой def read(self) -> bytes.
        payload = resp.read()
    if len(payload) > max_bytes:
        if raise_on_limit:
            raise ReviewError(f"{label} exceeds {max_bytes} bytes")
        return payload[:max_bytes]
    return payload


def _readline_bounded(resp: Any, max_bytes: int) -> bytes | str:
    """Прочитать строку из SSE-потока с потолком max_bytes."""
    try:
        raw = resp.readline(max_bytes + 1)
    except TypeError:
        # Тестовые моки с сигнатурой def readline(self) -> bytes.
        raw = resp.readline()
    if len(raw) > max_bytes:
        raise ReviewError(f"NVIDIA SSE: line exceeds {max_bytes} bytes")
    return raw


def _parse_bounded_int(raw: str, *, max_digits: int = 18) -> int | None:
    """Безопасно распарсить ASCII-число ограниченной длины (без ValueError)."""
    text = raw.strip()
    if not text or not text.isascii() or not text.isdigit() or len(text) > max_digits:
        return None
    try:
        return int(text)
    except ValueError:
        return None


def _read_prompt_file(path: Path) -> str:
    """Прочитать repo-owned prompt-файл bounded и без следования симлинку."""
    fd = os.open(path, os.O_RDONLY | _NOFOLLOW | getattr(os, "O_NONBLOCK", 0))
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(errno.EINVAL, f"{path.name} is not a regular file")
        if st.st_size > MAX_PROMPT_FILE_BYTES:
            raise OSError(
                errno.EFBIG,
                f"{path.name} exceeds {MAX_PROMPT_FILE_BYTES} bytes",
            )
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            raw = fh.read(MAX_PROMPT_FILE_BYTES + 1)
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
    if len(raw) > MAX_PROMPT_FILE_BYTES:
        raise OSError(
            errno.EFBIG,
            f"{path.name} exceeds {MAX_PROMPT_FILE_BYTES} bytes",
        )
    return raw.decode("utf-8")


# Файловая секция unified diff'а начинается строкой ``diff --git ``. Якорь
# на начало строки обязателен: в hunk-контенте такая строка всегда имеет
# префикс ' ', '+' или '-'.
_DIFF_GIT_HEADER_RE = re.compile(r"^diff --git ", re.MULTILINE)
MAX_LESSON_CHARS = 16_000
MAX_TITLE_CHARS = 500
MAX_BODY_CHARS = 4_000
MAX_REASONS = 5
MAX_REASON_CHARS = 300
# Диагностика обрывов LLM (VERIFY17_TIMEOUT_ANALYSIS §3 e3): finish_reason
# попытки и текст исключения для kind=error попадают ТОЛЬКО в artifact JSON
# (model_attempts), не в публичный check-run/комментарий. Текст ошибки
# включается явным env-флагом (REVIEW_ERROR_DETAIL=1/true/yes/on) и всегда
# проходит redaction + обрезку до ERROR_DETAIL_MAX_CHARS.
ERROR_DETAIL_ENV = "REVIEW_ERROR_DETAIL"
ERROR_DETAIL_MAX_CHARS = 120
# Короткая карта кода для prompt'а (e3): hunk-заголовки показанного diff'а
# дают новые номера строк, на которые ревьюер ссылается в reasons как
# path:line. Карта не заменяет diff и ничего из него не убирает.
CODE_MAP_MAX_ENTRIES = 12
CODE_MAP_CONTEXT_CHARS = 80
API_TIMEOUT = 60
# Большой kernel diff + reasoning-модель не укладывается в 180 с (живой факт
# 2026-12-11, PR#59: read timeout и на minimax, и на glm). 10 минут в пределах
# 20-минутного job; prompt лучше меньше, но обрывать review нельзя.
LLM_TIMEOUT = 600
USER_AGENT = "harness-meta-review/1.0"

_LESSON_ID_RE = re.compile(r"Lesson id:\s*`([^`]+)`")
_LESSON_ID_FALLBACK_RE = re.compile(
    r"lesson[_ ]?id[\"']?\s*[:=]\s*[\"']?([A-Za-z0-9_.\-]+)", re.IGNORECASE
)

# Kernel PR (kernel repo харнеса): ветка задачи, immune-пути, issue в PR body.
_KERNEL_BRANCH_RE = re.compile(r"^harness/issue-\d+(-[A-Za-z0-9_.-]+)*$")
_TARGET_REGISTER_BRANCH_RE = re.compile(r"^harness/target-register/([a-z0-9-]+)$")
_KERNEL_ISSUE_BRANCH_RE = re.compile(r"^harness/issue-(\d+)")
# Manual-channel принимает только короткий lowercase-id без path/shell-символов.
# Имя ветки сюда намеренно не попадает: manual-channel включается только явным
# CLI-флагом.
_MANUAL_CHANNEL_ID_RE = re.compile(
    r"^[a-z0-9](?:[a-z0-9._-]{0,62}[a-z0-9])?$"
)
_EXACT_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_REPO_FULL_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
# Immune-пути (manage-settings/, verify/) — kernel PR не должен их трогать;
# дублирует одноимённый гейт merger'а (defense in depth). ВАЖНО: merger в
# fah-manage-settings проверяет только filename; previous_filename-обход там
# нужно закрыть отдельным PR в manage-settings (в этом репозитории правка
# невозможна).
_IMMUNE_PATH_EXACT = frozenset({"manage-settings", "verify"})
_IMMUNE_PATH_PREFIXES = ("manage-settings/", "verify/")


class ReviewError(RuntimeError):
    """Ошибка ревьюера: вердикт fail-closed (failure)."""


class _Harness2ConfigAbort(Exception):
    """Внутренний сигнал: Harness²-конфиг сломан, LLM-цикл не запускать.

    Не ReviewError: вердикт unavailable уже записан в result, исключение
    нужно только чтобы покинуть try-блок без preflight/attempt-цикла.
    Перехватывается строго в review_pull рядом с точкой Raise.
    """


# Движок Harness² (fah-verify#77): N кандидатов параллельно + assembler.
# Импорт ПОСЛЕ определения ReviewError (Harness2Error его наследует);
# модуль самодостаточен в этом репо, включение схемы решает только конфиг
# review.harness2.
import harness2_review  # noqa: E402


class BlobContentError(ReviewError):
    """Blob есть, но его контент непригоден для ревью (невалидный UTF-8).

    Отличается от прочих сбоев blob-fetch (404/5xx/сеть): контент не
    станет пригодным при повторе, поэтому файл остаётся НЕ покрытым и в
    неусечённом diff-пути (approve запрещён), а не только на truncation.
    """


class Completion(str):
    """Ответ LLM с finish_reason для artifact-диагностики (e3).

    str-подкласс: все потребители (parse_verdict, форматирование, сравнения
    в тестах) работают как с обычной строкой; ``_run_review_unit`` читает
    ``finish_reason`` через getattr и пишет его в model_attempts (artifact),
    а не в публичный check-run. Обычная строка от fake-LLM в тестах валидна:
    атрибута нет → диагностика просто пустая.
    """

    finish_reason: str = ""


class NvidiaHTTPError(ReviewError):
    """HTTP-ошибка NVIDIA-маршрута с машиночитаемым status.

    Как и ``GitHubError``: полное тело upstream-ошибки хранится в ``body``,
    а в ``str(exc)`` попадает усечённый до 300 символов фрагмент (для логов
    вызывающего кода). Редактирование секретов должно идти по ПОЛНОМУ
    ``body`` до усечения (``local_precheck._error_message``): иначе префикс
    ключа на границе 300 символов уцелел бы в сообщении. В публикуемую
    диагностику (model_attempts/summary) попадает лишь status/kind — без
    содержимого ответов и без секретов.
    """

    def __init__(self, status: int, body: str = "") -> None:
        self.status = int(status)
        self.body = str(body)
        super().__init__(f"NVIDIA API {self.status}: {self.body[:300]}")


class NvidiaNonStreamResponseError(ReviewError):
    """Маршрут вернул не-стримовый контент там, где контракт требует SSE.

    Канон T43/UVA-13: non-stream ответ — ЯВНАЯ fail-closed ошибка с
    точной причиной (verdict unavailable), без тихого переключения на
    non-stream контент и без перебора моделей/потоков: нарушение контракта
    маршрута не является проблемой конкретной модели.
    """


class GitHubError(RuntimeError):
    def __init__(self, status: int, body: str, url: str = "") -> None:
        self.status = status
        self.body = body
        self.url = url
        super().__init__(f"GitHub API {status} for {url}: {body[:400]}")


class GitHub:
    """Минимальный REST-клиент GitHub (только stdlib)."""

    def __init__(self, token: str) -> None:
        self.token = (token or "").strip()

    def request(
        self,
        method: str,
        path: str,
        data: Any = None,
        *,
        accept: str = "application/vnd.github+json",
        raw: bool = False,
        allow_invalid_json: bool = False,
    ) -> Any:
        url = path if path.startswith("http") else "https://api.github.com" + path
        headers = {
            "Accept": accept,
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": USER_AGENT,
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        body = None
        if data is not None:
            body = json.dumps(data).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with _urlopen(req, timeout=API_TIMEOUT) as resp:
                payload = _read_bounded_bytes(
                    resp,
                    GITHUB_RESPONSE_MAX_BYTES,
                    label=f"GitHub response for {url}",
                )
        except urllib.error.HTTPError as exc:
            err_body = _read_bounded_bytes(
                exc,
                ERROR_BODY_MAX_BYTES,
                label=f"GitHub error body for {url}",
                raise_on_limit=False,
            )
            raise GitHubError(
                exc.code, err_body.decode("utf-8", "replace"), url
            ) from exc
        except urllib.error.URLError as exc:
            raise ReviewError(f"network error for {url}: {exc.reason}") from exc
        if raw:
            return payload.decode("utf-8", "replace")
        if not payload:
            return None
        try:
            return json.loads(payload)
        except (ValueError, RecursionError) as exc:
            if allow_invalid_json:
                # HTTP-ответ уже успешен (2xx): непарсимое тело (прокси,
                # шлюз) не делаем ошибкой запроса — иначе вызывающий решит,
                # что POST не состоялся, и повторит его (дубль ресурса).
                return None
            raise ReviewError(f"invalid JSON from {url}: {payload[:200]!r}") from exc

    def get(self, path: str) -> Any:
        return self.request("GET", path)

    def post(self, path: str, data: Any = None, **kwargs: Any) -> Any:
        return self.request("POST", path, data, **kwargs)

    def get_pull(self, repo: str, number: int) -> dict[str, Any]:
        data = self.get(f"/repos/{repo}/pulls/{number}")
        if not isinstance(data, dict):
            raise ReviewError(f"unexpected PR payload for {repo}#{number}")
        return data

    def get_pull_files(self, repo: str, number: int) -> list[dict[str, Any]]:
        """Все изменённые файлы PR (files API, по 100 на страницу).

        Пагинация жёстко ограничена ``MAX_PR_FILES``: 30 полных страниц по
        100 = cap, плюс одна проверочная страница, доказывающая, что список
        закончился ровно на cap, а не продолжался. Сервер, который всегда
        отдаёт полную страницу (прокси игнорирует ``page``, повторяет
        страницу, hostile endpoint), получает явную ``ReviewError``, а не
        бесконечный цикл и не молча «полный» список: ревью неполного набора
        файлов запрещено.
        """
        out: list[dict[str, Any]] = []
        max_pages = MAX_PR_FILES // 100 + 1
        for page in range(1, max_pages + 1):
            data = self.get(
                f"/repos/{repo}/pulls/{number}/files?per_page=100&page={page}"
            )
            if not isinstance(data, list):
                raise ReviewError("GitHub returned a non-list PR files payload")
            out.extend(item for item in data if isinstance(item, dict))
            if len(out) > MAX_PR_FILES:
                raise ReviewError(
                    f"PR files API returned more than {MAX_PR_FILES} files; "
                    "refusing to review a partial file list"
                )
            if len(data) < 100:
                return out
        raise ReviewError(
            f"PR files API pagination did not end within {max_pages} pages "
            f"(cap {MAX_PR_FILES} files); refusing to review a partial file list"
        )

    def get_issue(self, repo: str, number: int) -> dict[str, Any]:
        data = self.get(f"/repos/{repo}/issues/{number}")
        if not isinstance(data, dict):
            raise ReviewError(f"unexpected issue payload for {repo}#{number}")
        return data

    def get_check_runs(
        self,
        repo: str,
        head_sha: str,
        *,
        page: int = 1,
        per_page: int = CHECK_RUN_LIST_PER_PAGE,
    ) -> Any:
        """Check runs коммита с точным именем ``meta-review``, все статусы.

        ``filter=all`` обязателен: дефолт check-runs API (``filter=latest``)
        вернул бы только последний run на имя и спрятал более старый
        completed success за новым queued/in_progress. Пагинация -- на
        вызывающем (``list_meta_review_check_runs``).
        """
        query = urllib.parse.urlencode(
            {
                "check_name": CHECK_RUN_NAME,
                "filter": "all",
                "per_page": int(per_page),
                "page": int(page),
            }
        )
        return self.get(f"/repos/{repo}/commits/{head_sha}/check-runs?{query}")

    def get_pull_diff(self, repo: str, number: int) -> str:
        return self.request(
            "GET",
            f"/repos/{repo}/pulls/{number}",
            accept="application/vnd.github.diff",
            raw=True,
        )

    def get_file_text(self, repo: str, path: str, ref: str) -> str:
        quoted = urllib.parse.quote(path, safe="/")
        data = self.get(
            f"/repos/{repo}/contents/{quoted}?ref={urllib.parse.quote(ref, safe='')}"
        )
        if not isinstance(data, dict):
            raise ReviewError(f"unexpected contents payload for {path}")
        content = data.get("content")
        if not isinstance(content, str):
            raise ReviewError(f"file {path} has no inline content (too large?)")
        encoding = str(data.get("encoding") or "base64")
        if encoding == "base64":
            try:
                return base64.b64decode(content).decode("utf-8", "replace")
            except (ValueError, TypeError) as exc:
                raise ReviewError(f"cannot decode {path}: {exc}") from exc
        return content

    def get_blob_text(self, repo: str, path: str, ref: str) -> str:
        """Содержимое файла на ref: contents API, для больших файлов — blobs API.

        Blob-fallback ревьюера (kernel-PR#282): files API опускает patch у
        слишком больших файлов. Contents API отдаёт inline-контент только
        до ~1 МиБ; при пустом content (encoding ``none``) содержимое
        тянется git blobs API по sha из ответа. BLOB_FETCH_MAX_BYTES
        ограничивает размер: больший blob не покрывается чанками ревьюера —
        ReviewError с именем файла (fail-closed). NUL-байт в содержимом —
        бинарный файл: ReviewError с именем файла.
        """
        quoted = urllib.parse.quote(path, safe="/")
        data = self.get(
            f"/repos/{repo}/contents/{quoted}?ref={urllib.parse.quote(ref, safe='')}"
        )
        if not isinstance(data, dict):
            raise ReviewError(f"unexpected contents payload for {path}")
        size = data.get("size")
        if (
            isinstance(size, int)
            and not isinstance(size, bool)
            and size > BLOB_FETCH_MAX_BYTES
        ):
            raise ReviewError(
                f"blob for {path} is too large to review: {size} bytes"
            )
        content = data.get("content")
        encoding = str(data.get("encoding") or "")
        if isinstance(content, str) and encoding == "base64":
            # content == "" при encoding base64 — валидный пустой файл:
            # это значение поля, а не его отсутствие (encoding none у
            # слишком больших файлов сюда не попадает). max_bytes
            # проверяется и здесь: полагаться только на ``size`` ответа
            # нельзя (его может не быть или он может врать).
            return _decode_blob_text(
                path, content, max_bytes=BLOB_FETCH_MAX_BYTES
            )
        sha = data.get("sha")
        if isinstance(sha, str) and sha.strip():
            return self.get_blob_text_by_sha(repo, path, sha.strip())
        raise ReviewError(f"file {path} has no inline content (too large?)")

    def get_blob_text_by_sha(self, repo: str, path: str, sha: str) -> str:
        """Содержимое blob'а по точному git sha (blobs API).

        Размер ограничен BLOB_FETCH_MAX_BYTES дважды: по ``size`` из ответа
        API до decode и по фактической длине декодированных байт. Больший
        blob не покрывается чанками ревьюера — ReviewError с именем файла
        (fail-closed), а не тихая потеря содержимого.
        """
        if not re.fullmatch(r"[0-9a-f]{40}", sha):
            raise ReviewError(f"invalid blob sha for {path}")
        data = self.get(f"/repos/{repo}/git/blobs/{sha}")
        if not isinstance(data, dict):
            raise ReviewError(f"unexpected blob payload for {path}")
        size = data.get("size")
        if (
            isinstance(size, int)
            and not isinstance(size, bool)
            and size > BLOB_FETCH_MAX_BYTES
        ):
            raise ReviewError(
                f"blob for {path} is too large to review: {size} bytes"
            )
        content = data.get("content")
        if str(data.get("encoding") or "") != "base64" or not isinstance(
            content, str
        ):
            raise ReviewError(f"blob for {path} has no base64 content")
        return _decode_blob_text(path, content, max_bytes=BLOB_FETCH_MAX_BYTES)

    def create_check_run(
        self,
        repo: str,
        head_sha: str,
        *,
        conclusion: str,
        title: str,
        summary: str,
        details_url: str = "",
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "name": CHECK_RUN_NAME,
            "head_sha": head_sha,
            "status": "completed",
            "conclusion": conclusion,
            "output": {
                "title": title[:255],
                "summary": summary[:60_000],
            },
        }
        if details_url:
            payload["details_url"] = details_url
        # 2xx с не-JSON телом значит «check-run создан, id неизвестен»: не
        # бросаем исключение, иначе верхний fallback создаст ВТОРОЙ check-run
        # на том же SHA. HTTP-ошибки по-прежнему приходят из request как
        # GitHubError.
        data = self.post(
            f"/repos/{repo}/check-runs", payload, allow_invalid_json=True
        )
        return data if isinstance(data, dict) else {}

    def comment(self, repo: str, number: int, body: str) -> None:
        """Опубликовать обычный комментарий к issue/PR.

        Намеренно не создаём GitHub pull request review: COMMENT/APPROVE/
        REQUEST_CHANGES — отдельный контракт, который может участвовать в
        branch protection. Причина вердикта публикуется обычным issue-comment,
        а единственным merge-гейтом остаётся check run ``meta-review``.
        """
        self.post(f"/repos/{repo}/issues/{number}/comments", {"body": body})


# ------------------------------------- reuse / idempotency (T133 PR-V1)
@dataclass(frozen=True)
class ReuseDecision:
    """Решение о переиспользовании already completed meta-review на exact SHA.

    ``reason`` -- наблюдаемый код решения (``reused``/``no-reviewer-run``/
    ``latest-not-completed:<status>``/``latest-not-success:<conclusion>``/
    ``base-missing``/``base-mismatch``/``details-url-invalid``/...): пишется в
    лог и в workflow-output, чтобы решение не было тихим. ``check_run``
    заполнен только при ``skip``. ``head_sha``/``base_sha`` -- фактические
    координаты проверенного PR (для отчёта skip).
    """

    skip: bool
    reason: str
    head_sha: str = ""
    base_sha: str = ""
    check_run: dict[str, Any] | None = None


def _check_run_id(run: Mapping[str, Any]) -> int:
    raw = run.get("id")
    if isinstance(raw, bool) or not isinstance(raw, int) or raw <= 0:
        return 0
    return raw


def _check_run_app_id(run: Mapping[str, Any]) -> int:
    app = run.get("app")
    raw = app.get("id") if isinstance(app, Mapping) else None
    if isinstance(raw, bool) or not isinstance(raw, int):
        return 0
    return raw


def published_base_sha(run: Mapping[str, Any]) -> str | None:
    """Base SHA из metadata-блока summary; ``None`` при любом отклонении.

    Контракт ``_publish``: ровно одна строка ``Base: <40 lowercase hex>``
    ДО ``diff_truncated:``. Нет маркера/строки, несколько строк, битый SHA --
    всё это ``None``: reuse запрещён, обычное ревью продолжает работать.
    """
    output = run.get("output")
    summary = (
        str(output.get("summary") or "") if isinstance(output, Mapping) else ""
    )
    marker = summary.find(_METADATA_END_MARKER)
    if marker < 0:
        return None
    matches = _BASE_LINE_RE.findall(summary[:marker])
    if len(matches) != 1:
        return None
    return matches[0]


def details_url_matches(url: str, verify_repo: str) -> bool:
    """``details_url`` -- workflow run ровно в репозитории ревьюера.

    Тот же контракт, что у merger'а (PR-M2): https, github.com, путь
    ``/<verify_repo>/actions/runs/<numeric id>``. Пустой/чужой URL запрещает
    reuse: иначе skip мог бы опереться на check, который merger не примет.
    """
    try:
        parsed = urllib.parse.urlparse(str(url or ""))
    except ValueError:
        return False
    if parsed.scheme != "https" or parsed.netloc.casefold() != "github.com":
        return False
    prefix = f"/{verify_repo}/actions/runs/"
    if not parsed.path.startswith(prefix):
        return False
    run_id = parsed.path[len(prefix) :]
    if not (run_id and run_id.isascii() and run_id.isdigit()):
        return False
    try:
        return int(run_id) > 0
    except ValueError:
        return False


def review_reuse_decision(
    runs: Iterable[Any],
    *,
    head_sha: str,
    base_sha: str,
    reviewer_app_id: int,
    verify_repo: str = "",
) -> ReuseDecision:
    """Можно ли переиспользовать существующий meta-review на exact head SHA.

    Skip разрешён только когда САМЫЙ СВЕЖИЙ (max id) check run на exact SHA:

    - имя ровно ``meta-review`` и ``app.id`` = reviewer App (чужой App или
      lease-check не считаются);
    - ``status == completed`` (queued/in_progress -- нет);
    - ``conclusion == success`` (failure/reject/unavailable -- нет: их
      retry-matrix не должна быть проглочена);
    - ``details_url`` (если ``verify_repo`` задан) ведёт на run ревьюера;
    - опубликованный ``Base`` равен текущему base SHA PR.

    Более новый run всегда выигрывает: старый success не прячет за собой
    поздний reject/unavailable. Порядок без числового id недоказуем --
    такой список skip не даёт.
    """
    if not _EXACT_SHA_RE.fullmatch(str(head_sha or "")):
        raise ReviewError(f"reuse: invalid head SHA {head_sha!r}")
    if (
        isinstance(reviewer_app_id, bool)
        or not isinstance(reviewer_app_id, int)
        or reviewer_app_id <= 0
    ):
        raise ReviewError(
            f"reuse: invalid reviewer App id {reviewer_app_id!r}"
        )
    if verify_repo:
        validate_repo_full_name(verify_repo, field="reuse verify repo")
    if not _EXACT_SHA_RE.fullmatch(str(base_sha or "")):
        return ReuseDecision(False, "base-sha-missing", head_sha, str(base_sha or ""))

    candidates: list[dict[str, Any]] = []
    for run in runs:
        if not isinstance(run, dict):
            continue
        if str(run.get("name") or "") != CHECK_RUN_NAME:
            continue
        if str(run.get("head_sha") or "") != head_sha:
            continue
        if _check_run_app_id(run) != reviewer_app_id:
            continue
        candidates.append(run)
    if not candidates:
        return ReuseDecision(False, "no-reviewer-run", head_sha, base_sha)
    if any(_check_run_id(run) == 0 for run in candidates):
        # Более новый run без id мог бы спрятаться за старым success.
        return ReuseDecision(False, "ambiguous-run-id", head_sha, base_sha)
    latest = max(candidates, key=_check_run_id)
    status = str(latest.get("status") or "")
    if status != "completed":
        return ReuseDecision(
            False, f"latest-not-completed:{status or 'unknown'}", head_sha, base_sha
        )
    conclusion = str(latest.get("conclusion") or "")
    if conclusion != "success":
        return ReuseDecision(
            False, f"latest-not-success:{conclusion or 'none'}", head_sha, base_sha
        )
    if verify_repo and not details_url_matches(
        str(latest.get("details_url") or ""), verify_repo
    ):
        return ReuseDecision(False, "details-url-invalid", head_sha, base_sha)
    published = published_base_sha(latest)
    if published is None:
        return ReuseDecision(False, "base-missing", head_sha, base_sha)
    if published != base_sha:
        return ReuseDecision(False, "base-mismatch", head_sha, base_sha)
    return ReuseDecision(True, "reused", head_sha, base_sha, latest)


def _list_meta_review_check_runs_once(
    gh: GitHub, repo: str, head_sha: str
) -> list[dict[str, Any]]:
    """Одна попытка: все страницы check runs ``meta-review`` на exact SHA."""
    runs: list[dict[str, Any]] = []
    page = 1
    while True:
        if page > CHECK_RUN_LIST_MAX_PAGES:
            raise ReviewError(
                f"check-runs pagination did not terminate for "
                f"{CHECK_RUN_NAME}@{head_sha[:12]} "
                f"(>{CHECK_RUN_LIST_MAX_PAGES} pages)"
            )
        data = gh.get_check_runs(repo, head_sha, page=page)
        if not isinstance(data, dict):
            raise ReviewError(
                f"unexpected check-runs payload for {CHECK_RUN_NAME}@{head_sha[:12]}"
            )
        page_runs = data.get("check_runs")
        if not isinstance(page_runs, list):
            raise ReviewError(
                f"check-runs payload has non-list check_runs for "
                f"{CHECK_RUN_NAME}@{head_sha[:12]}"
            )
        runs.extend(item for item in page_runs if isinstance(item, dict))
        if len(page_runs) < CHECK_RUN_LIST_PER_PAGE:
            return runs
        page += 1


def list_meta_review_check_runs(
    gh: GitHub,
    repo: str,
    head_sha: str,
    *,
    attempts: int = CHECK_RUN_LIST_ATTEMPTS,
    sleep_fn: Callable[[float], None] | None = None,
) -> list[dict[str, Any]]:
    """Check runs ``meta-review`` exact SHA с bounded повторами.

    Повторяются только временные сбои: HTTP 403/429/5xx и сетевые ошибки, с
    backoff ``CHECK_RUN_LIST_BACKOFF_SECONDS`` (не tight-retry). Исчерпание
    попыток, 401/404 и мусорный payload -- ``ReviewError`` (fail-closed):
    вызывающий обязан НЕ трактовать это ни как «прогона нет», ни как «есть».
    """
    if not _EXACT_SHA_RE.fullmatch(str(head_sha or "")):
        raise ReviewError(f"check-runs: invalid head SHA {head_sha!r}")
    if isinstance(attempts, bool) or not isinstance(attempts, int) or attempts < 1:
        raise ReviewError(f"check-runs: invalid attempts {attempts!r}")
    sleeper = sleep_fn if sleep_fn is not None else time.sleep
    last_error: BaseException | None = None
    for attempt in range(1, attempts + 1):
        try:
            return _list_meta_review_check_runs_once(gh, repo, head_sha)
        except GitHubError as exc:
            if exc.status not in CHECK_RUN_LIST_RETRYABLE_STATUSES:
                raise ReviewError(
                    f"cannot read {CHECK_RUN_NAME} check runs for "
                    f"{head_sha[:12]}: GitHub {exc.status}"
                ) from exc
            last_error = exc
        except ReviewError as exc:
            if not isinstance(exc.__cause__, urllib.error.URLError):
                raise
            last_error = exc
        if attempt < attempts:
            index = min(attempt - 1, len(CHECK_RUN_LIST_BACKOFF_SECONDS) - 1)
            sleeper(CHECK_RUN_LIST_BACKOFF_SECONDS[index])
    raise ReviewError(
        f"cannot read {CHECK_RUN_NAME} check runs for {head_sha[:12]} after "
        f"{attempts} attempts: "
        f"{type(last_error).__name__}: {str(last_error)[:160]}"
    )


def reuse_decision_for_pull(
    gh: GitHub,
    *,
    repo: str,
    pr_number: int,
    head_sha_hint: str = "",
    verify_repo: str = "",
    reviewer_app_id: int = 0,
    sleep_fn: Callable[[float], None] | None = None,
) -> ReuseDecision:
    """Решение reuse для PR: exact head из API, затем check runs этого SHA.

    Head всегда перечитывается из PR: payload SHA мог устареть. Если
    подсказка не совпала с фактическим head -- skip запрещён (``head-changed``):
    устаревший dispatch не должен тихо превращаться в no-op. PR не open --
    тоже без skip (ревью дальше само откажет fail-closed).
    """
    pr = gh.get_pull(repo, pr_number)
    head_sha = str((pr.get("head") or {}).get("sha") or "")
    base_sha = str((pr.get("base") or {}).get("sha") or "")
    if not head_sha:
        raise ReviewError("PR has no head SHA")
    if str(pr.get("state") or "") != "open":
        return ReuseDecision(False, "pr-not-open", head_sha, base_sha)
    if head_sha_hint and head_sha_hint != head_sha:
        return ReuseDecision(False, "head-changed", head_sha, base_sha)
    runs = list_meta_review_check_runs(gh, repo, head_sha, sleep_fn=sleep_fn)
    return review_reuse_decision(
        runs,
        head_sha=head_sha,
        base_sha=base_sha,
        reviewer_app_id=reviewer_app_id,
        verify_repo=verify_repo,
    )


def _safe_output_reason(reason: str) -> str:
    """Reason для GITHUB_OUTPUT: короткий код без управляющих символов."""
    text = re.sub(r"[^A-Za-z0-9_.:-]+", "_", str(reason or ""))
    return text[:120]


# --------------------------------------------------------------------- guards
def normalize_repo_path(raw: str) -> str:
    """Валидировать literal path без какой-либо нормализации.

    GitHub отдаёт пути относительно корня репозитория; разрешены только
    аккуратные относительные пути, совпадающие с allow-list'ом символ в
    символ. Backslash, whitespace, ``./``, ``//`` и прочие алиасы — reject
    (fail-closed), а не «приведение к канону».
    """
    path = str(raw or "")
    if path != path.strip():
        raise ReviewError(f"unsafe file path {raw!r}")
    if "\\" in path or path.startswith("/") or path.startswith("./"):
        raise ReviewError(f"unsafe file path {raw!r}")
    parts = path.split("/")
    if not parts or any(part in ("", ".", "..") for part in parts):
        raise ReviewError(f"unsafe file path {raw!r}")
    return path


def validate_repo_full_name(raw: str, *, field: str = "repo") -> str:
    """Строгая проверка ``owner/name`` без алиасов и спецсегментов.

    Формат GitHub: два непустых сегмента; ``.``/``..``, пустые сегменты,
    пробелы и переводы строк запрещены (последние важны ещё и потому, что
    значения уходят в ``$GITHUB_OUTPUT`` и URL API).
    """
    text = str(raw or "")
    if text != text.strip() or "\n" in text or "\r" in text:
        raise ReviewError(f"{field} must be owner/name without whitespace: {raw!r}")
    match = _REPO_FULL_NAME_RE.fullmatch(text)
    if not match:
        raise ReviewError(f"{field} must be owner/name, got {raw!r}")
    owner, name = text.split("/", 1)
    if owner in (".", "..") or name in (".", "..") or len(owner) > 39 or len(name) > 100:
        raise ReviewError(f"{field} is not a valid GitHub repository: {raw!r}")
    return text


def changed_file_entries(
    files_raw: Iterable[dict[str, Any]],
) -> list[tuple[str, str]]:
    """Пары (filename, previous_filename) из files API.

    ``previous_filename`` заполнен у переименований: старый путь обязан
    участвовать во всех guard'ах (иначе rename из immune-пути в безопасный
    имя обходит проверку).
    """
    entries: list[tuple[str, str]] = []
    for item in files_raw:
        if not isinstance(item, dict):
            continue
        filename = str(item.get("filename") or "")
        previous = str(item.get("previous_filename") or "")
        entries.append((filename, previous))
    return entries


def check_changed_files_count(
    pr: dict[str, Any], files_raw: list[dict[str, Any]]
) -> None:
    """Fail-closed сверка files API с ``changed_files`` PR (cap 3000).

    Files API пагинируется и отдаёт не больше 3000 файлов: если PR больше
    или список короче объявленного, diff неполный и ревью было бы по
    обрезанному набору.
    """
    declared = pr.get("changed_files")
    if isinstance(declared, bool) or not isinstance(declared, int) or declared < 0:
        raise ReviewError(
            f"PR payload has invalid changed_files count {declared!r}; refusing to review"
        )
    if declared > MAX_PR_FILES:
        raise ReviewError(
            f"PR changes {declared} files; GitHub files API caps at "
            f"{MAX_PR_FILES} - cannot review the complete diff"
        )
    if len(files_raw) != declared:
        raise ReviewError(
            f"PR files API returned {len(files_raw)} files but PR declares "
            f"{declared}; refusing to review a partial file list"
        )


def check_allow_list(files: list[str]) -> str:
    """Fail-closed: ровно один RAW файл из allow-list мета-редактора.

    Без дедупликации нормализованных имён: два разных реальных файла — это
    два файла, даже если их «нормализованные» имена совпали бы.
    """
    if not files:
        raise ReviewError("PR has no changed files")
    if len(files) != 1:
        raise ReviewError(
            "meta-edit must change exactly one file; PR changes "
            + ", ".join(files)
        )
    target = normalize_repo_path(files[0])
    if target not in ALLOWED_FILES:
        raise ReviewError(
            f"path {target!r} is outside the meta-edit allow-list "
            f"({', '.join(sorted(ALLOWED_FILES))})"
        )
    return target


def parse_lesson_id(body: str) -> str | None:
    """Извлечь id урока-источника из тела PR (контракт мета-редактора)."""
    text = str(body or "")
    match = _LESSON_ID_RE.search(text)
    if match:
        return match.group(1).strip() or None
    match = _LESSON_ID_FALLBACK_RE.search(text)
    if match:
        return match.group(1).strip() or None
    return None


def find_lesson(snapshot: Any, lesson_id: str) -> dict[str, Any] | None:
    lessons = snapshot.get("lessons") if isinstance(snapshot, dict) else None
    if not isinstance(lessons, list):
        raise ReviewError("published snapshot must contain a lessons list")
    for item in lessons:
        if isinstance(item, dict) and str(item.get("id") or "") == lesson_id:
            return item
    return None


# ------------------------------------------------------- manual-channel guards
def validate_manual_channel_context(
    *,
    channel_id: str,
    head_sha: str,
    issue_repo: str = "",
    issue_number: int = 0,
) -> tuple[str, str, str, int]:
    """Проверить явный контракт manual-channel.

    Возвращает нормализованные строки без изменения их значения: пробелы,
    другой регистр или неполный issue-контекст считаются ошибкой, а не
    молчаливым исправлением. Пустой channel id и неполный SHA запрещены.
    """
    raw_channel = str(channel_id or "")
    if not _MANUAL_CHANNEL_ID_RE.fullmatch(raw_channel):
        raise ReviewError(
            "manual-channel requires a strict channel_id "
            "(1-64 lowercase chars, [a-z0-9._-], alphanumeric boundaries)"
        )

    raw_sha = str(head_sha or "")
    if not _EXACT_SHA_RE.fullmatch(raw_sha):
        raise ReviewError(
            "manual-channel requires an exact 40-character lowercase head SHA"
        )

    raw_issue_repo = str(issue_repo or "")
    issue_num = int(issue_number or 0)
    if bool(raw_issue_repo) != bool(issue_num):
        raise ReviewError(
            "manual-channel issue context requires both issue_repo and issue_number"
        )
    if raw_issue_repo:
        raw_issue_repo = validate_repo_full_name(
            raw_issue_repo, field="manual-channel issue_repo"
        )
    if issue_num < 0:
        raise ReviewError("manual-channel issue_number must be positive")
    return raw_channel, raw_sha, raw_issue_repo, issue_num


# ------------------------------------------------ manual-channel policy audit
POLICY_MANIFEST_NAME = "manual-dev-channels.yml"
_POLICY_BLOCK_ID_RE = re.compile(r"^  ([^:#\s][^:#]*):\s*$")
_POLICY_FIELD_RE = re.compile(r"^    ([a-z_]+):\s*(.*?)\s*$")
_POLICY_AUDIT_HEAD_RE = re.compile(r"\bVerified head\s+([0-9a-f]{7,40})\b")


@dataclass(frozen=True)
class PolicyAuditBlock:
    """Policy-блок канала из ``manual-dev-channels.yml``: поля + audit head."""

    channel_id: str
    repository: str = ""
    head_ref: str = ""
    pr: int = 0
    audit_head: str = ""


def policy_diff_new_lines(diff: str) -> list[str] | None:
    """Новая сторона секции ``POLICY_MANIFEST_NAME`` из unified diff.

    Возвращает контекст и добавленные строки в исходном порядке (удалённые
    пропускаются), чтобы собранный текст совпадал с head-версией файла.
    ``None`` -- файла нет в diff'е (не policy-PR). Несколько секций одного
    файла склеиваются; неполный блок просто не даёт полей и не участвует.
    """
    target = POLICY_MANIFEST_NAME
    lines: list[str] = []
    in_target = False
    seen = False
    for raw in str(diff or "").splitlines():
        if raw.startswith("diff --git "):
            in_target = False
            continue
        if raw.startswith("+++ "):
            name = raw[4:].strip()
            if name.startswith("b/"):
                name = name[2:]
            in_target = name == target
            seen = seen or in_target
            continue
        if not in_target or raw.startswith("@@"):
            continue
        if raw.startswith("+"):
            lines.append(raw[1:])
        elif raw.startswith(" "):
            lines.append(raw[1:])
    return lines if seen else None


def parse_policy_audit_blocks(lines: Iterable[str]) -> list[PolicyAuditBlock]:
    """Разобрать policy-блоки: 2-space id, 4-space поля, audit-комментарии.

    Блок без полного набора полей всё равно возвращается: решение по нему
    принимает вызывающий (сопоставление repository/pr/head_ref отсеет его).
    """
    blocks: list[PolicyAuditBlock] = []
    current_id = ""
    fields: dict[str, str] = {}
    audit_head = ""

    def flush() -> None:
        nonlocal current_id, fields, audit_head
        if current_id:
            pr_text = fields.get("pr", "")
            pr_num = _parse_bounded_int(pr_text)
            blocks.append(
                PolicyAuditBlock(
                    channel_id=current_id,
                    repository=fields.get("repository", ""),
                    head_ref=fields.get("head_ref", ""),
                    pr=pr_num if pr_num is not None else 0,
                    audit_head=audit_head,
                )
            )
        current_id = ""
        fields = {}
        audit_head = ""

    for line in lines:
        block = _POLICY_BLOCK_ID_RE.match(line)
        if block:
            flush()
            current_id = block.group(1).strip()
            continue
        if not current_id:
            continue
        field = _POLICY_FIELD_RE.match(line)
        if field:
            fields[field.group(1)] = field.group(2)
            continue
        head = _POLICY_AUDIT_HEAD_RE.search(line)
        if head and not audit_head:
            audit_head = head.group(1)
    flush()
    return blocks


def _audit_head_matches(audit_head: str, exact_head: str) -> bool:
    """Audit head может быть коротким префиксом exact head (7..40 hex)."""
    left = str(audit_head or "").lower()
    right = str(exact_head or "").lower()
    if not left or not right:
        return False
    return left == right or right.startswith(left) or left.startswith(right)


def policy_audit_head_problems(
    blocks: Iterable[PolicyAuditBlock],
    *,
    repo: str,
    pr_number: int,
    head_ref: str,
    exact_head: str,
) -> tuple[list[str], list[str]]:
    """Проверить ``Verified head`` policy-блоков, относящихся к этому PR.

    Возвращает ``(blocking, notes)``. Self-канал (repository/pr совпадают с
    ревьюируемым PR, head_ref -- его ветка) пишется в манифест ДО коммита,
    поэтому его audit head по построению может быть старее exact head: это
    audit only, повод не для reject, а для явной пометки ревьюеру (merger
    всё равно перепроверяет live exact head). Блок с теми же repository/pr,
    но чужим head_ref -- не self: расхождение audit head с exact head
    остаётся blocking. Блок другого PR (repository/pr не совпадают с
    ревьюируемым) пропускается: его audit head относится к тому PR (см.
    правило 6 в review/manual_channel_review_prompt.md). Exact-head проверка
    PR (dispatched vs live) этим механизмом не заменяется и не ослабляется.
    """
    blocking: list[str] = []
    notes: list[str] = []
    for block in blocks:
        if block.repository != repo or block.pr != pr_number:
            continue
        if not block.audit_head or _audit_head_matches(block.audit_head, exact_head):
            continue
        if block.head_ref == head_ref:
            notes.append(
                f"self-channel {block.channel_id}: audit head "
                f"{block.audit_head[:12]} != exact head {exact_head[:12]} "
                "(audit only; trusted merger rechecks the live head)"
            )
            continue
        blocking.append(
            f"policy block {block.channel_id} ({block.head_ref}): audit head "
            f"{block.audit_head[:12]} != exact head {exact_head[:12]}"
        )
    return blocking, notes


def policy_audit_note_text(notes: Iterable[str]) -> str:
    """Хвост prompt'а с неавторитетными audit-пометками (не пустой без notes)."""
    items = [str(note) for note in notes if str(note)]
    if not items:
        return ""
    return (
        "\n\n### Policy audit notes (non-authoritative)\n\n"
        + "\n".join(f"- {item}" for item in items)
        + "\n\nThese values are audit only: the exact head above is authoritative "
        "and is rechecked live by the trusted merger.\n"
    )


# ---------------------------------------------------------------- kernel mode
def detect_mode(pr: dict[str, Any], labels: set[str]) -> str:
    """Режим ревью: ``meta-edit`` (старое поведение) или ``kernel``.

    - meta-edit: PR несёт label ``harness:meta-edit`` — старые жёсткие гейты
      (ровно один файл из allow-list + урок из published.json);
    - kernel: PR из ветки ``harness/issue-*`` без meta-edit label — общий
      diff-ревью против задачи из issue (multi-file, без урока);
    - target-register: автоматический PR ``harness/target-register/<alias>``
      проходит тот же issue-based review, но детерминированно ограничен одним
      манифестом ``targets/<alias>.yml``;
    - иначе PR не является предметом этого ревьюера — fail-closed.
    """
    if PR_LABEL in labels:
        return "meta-edit"
    head_ref = str((pr.get("head") or {}).get("ref") or "")
    if _KERNEL_BRANCH_RE.fullmatch(head_ref):
        return "kernel"
    if _TARGET_REGISTER_BRANCH_RE.fullmatch(head_ref):
        return "target-register"
    raise ReviewError(
        f"PR is neither a meta-edit (label {PR_LABEL!r}) nor a kernel PR "
        f"(branch {head_ref or '?'!r} must match harness/issue-* or "
        "harness/target-register/<alias>)"
    )


def immune_path_offenders(
    files: Iterable[str], previous_filenames: Iterable[str] | None = None
) -> list[str]:
    """Имена файлов PR, попадающие в immune-пути (текущие и previous).

    Проверяются И текущие имена, И ``previous_filename`` переименований:
    иначе rename из immune-пути в безопасный проходил бы guard.

    Небезопасный путь (``normalize_repo_path`` -> ``ReviewError``) НЕ
    пропускается молча: он не immune и не должен читаться как «чисто».
    Пути валидирует ``validate_repo_paths`` (fail-closed) до любых
    вердиктов — unsafe путь отклоняется и при ``enabled=true`` (находка B
    02:25Z: до панели hard-ban валидация шла на каждом файле).
    """
    offenders: list[str] = []
    for raw in [*files, *(previous_filenames or [])]:
        if not str(raw or ""):
            continue
        try:
            name = normalize_repo_path(raw)
        except ReviewError:
            # Путь невалиден — он не immune, но его отклонит
            # validate_repo_paths (fail-closed) до вердикта.
            continue
        lowered = name.lower()
        if lowered in _IMMUNE_PATH_EXACT or any(
            lowered.startswith(prefix) for prefix in _IMMUNE_PATH_PREFIXES
        ):
            offenders.append(name)
    return sorted(set(offenders))


def validate_repo_paths(
    files: Iterable[str], previous_filenames: Iterable[str] | None = None
) -> None:
    """Fail-closed валидация КАЖДОГО пути PR (до immune-панели и вердикта).

    ``normalize_repo_path`` отклоняет backslash, whitespace, ``./``,
    ``//``, абсолютные и ``..``-пути. До immune-панели это делал
    ``check_kernel_files`` на каждом файле; после снятия hard ban unsafe
    путь не должен проходить мимо guard'а (``immune_path_offenders`` его
    пропускает как не-immune). Вызывается для всех режимов kernel /
    manual-channel / target-register.
    """
    for raw in [*files, *(previous_filenames or [])]:
        if not str(raw or ""):
            continue
        normalize_repo_path(raw)


def check_kernel_files(
    files: list[str],
    previous_filenames: Iterable[str] | None = None,
    *,
    immune_review: bool = False,
) -> list[str]:
    """Kernel PR: multi-file разрешён; immune-пути — hard ban или панель.

    ``immune_review=False`` (прежний режим / ``immune_review.enabled=false``):
    immune-пути запрещены жёстко (``ReviewError``). ``immune_review=True``
    (default-режим ``immune_review.enabled=true``): hard reject по пути снят,
    функция возвращает список затронутых immune-путей — результат обязан
    записать ``immune_touch=true``, а вердикт выносит обязательная панель
    Harness² (assembleр), см. ``review_pull``.
    """
    if not files:
        raise ReviewError("PR has no changed files")
    # Fail-closed: unsafe путь (backslash/whitespace/./..//absolute) не
    # должен проходить мимо guard'а при enabled=true (immune_path_offenders
    # его пропускает как не-immune). Валидация ДО immune-проверки, как было
    # до панели: normalize_repo_path на КАЖДОМ файле (и previous).
    validate_repo_paths(files, previous_filenames)
    offenders = immune_path_offenders(files, previous_filenames)
    if offenders and not immune_review:
        raise ReviewError(
            "PR touches immune paths (manage-settings/, verify/): "
            + ", ".join(offenders)
        )
    return offenders


def check_meta_edit_files(files_raw: Iterable[dict[str, Any]]) -> str:
    """Meta-edit: ровно один allow-list файл и никаких переименований.

    Rename отклоняется целиком: PR мог бы переименовать файл из allow-list
    в другой (или наоборот), а ревью и merger читают разные имена.
    """
    entries = changed_file_entries(files_raw)
    for filename, previous in entries:
        if previous:
            raise ReviewError(
                f"meta-edit must not rename files: {previous!r} -> {filename!r}"
            )
    return check_allow_list([filename for filename, _ in entries])


def check_target_register_files(
    pr: dict[str, Any],
    files: list[str],
    previous_filenames: Iterable[str] | None = None,
) -> None:
    """Target-register: ровно один манифест, выведенный из имени ветки."""
    ref = str((pr.get("head") or {}).get("ref") or "")
    match = _TARGET_REGISTER_BRANCH_RE.fullmatch(ref)
    if not match:
        raise ReviewError("target-register file guard called for a non-target-register PR")
    expected = f"targets/{match.group(1)}.yml"
    renames = [name for name in (previous_filenames or []) if name]
    if renames:
        raise ReviewError(
            f"target-register PR must not rename files; got rename(s) from {renames!r}"
        )
    if len(files) != 1 or normalize_repo_path(files[0]) != expected:
        raise ReviewError(
            f"target-register PR must change exactly {expected!r}; got {files!r}"
        )


# Ссылки на issue в недоверенном теле PR. Принимаются только явные формы:
# полный URL ``github.com/<owner>/<repo>/issues/<n>`` и ``<owner>/<repo>#<n>``;
# shorthand ``#<n>`` относится к репозиторию PR. Lookbehind слева не даёт
# разобрать хвост чужого URL/пути ("foo/bar/baz#1", "notgithub.com/...") как
# отдельную ссылку.
_ISSUE_URL_RE = re.compile(
    r"(?<![\w.-])(?:https?://)?(?:www\.)?github\.com/"
    r"([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/issues/(\d+)(?!\w)",
    re.IGNORECASE,
)
_ISSUE_REPO_HASH_RE = re.compile(
    r"(?<![\w./-])([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)#(\d+)(?!\w)"
)
_ISSUE_HASH_RE = re.compile(r"(?<![\w./&-])#(\d+)(?!\w)")


@dataclass(frozen=True)
class IssueRef:
    """Issue, на который ссылается kernel/target-register PR."""

    repo: str
    number: int


def _parse_issue_body_refs(body: str) -> list[tuple[str, int]]:
    """Явные issue-ссылки body (URL и ``owner/repo#N``): без дублей, по тексту."""
    refs: list[tuple[str, int]] = []
    seen: set[tuple[str, int]] = set()

    def add(name: str, raw_number: str) -> None:
        if not (raw_number.isascii() and raw_number.isdigit()):
            raise ReviewError(f"invalid issue reference {name}#{raw_number[:32]}")
        try:
            number = int(raw_number)
        except ValueError:
            raise ReviewError(
                f"invalid issue reference {name}#{raw_number[:32]}"
            ) from None
        if number <= 0:
            raise ReviewError(f"invalid issue reference {name}#{raw_number[:32]}")
        key = (name.casefold(), number)
        if key not in seen:
            seen.add(key)
            refs.append((name, number))

    for match in _ISSUE_URL_RE.finditer(body):
        add(f"{match.group(1)}/{match.group(2)}", match.group(3))
    for match in _ISSUE_REPO_HASH_RE.finditer(body):
        add(f"{match.group(1)}/{match.group(2)}", match.group(3))
    return refs


def _parse_issue_body_shorthand(body: str) -> set[int]:
    """Shorthand ``#N`` (репозиторий PR): ноль не issue, отбрасывается."""
    numbers: set[int] = set()
    for match in _ISSUE_HASH_RE.finditer(body):
        raw = match.group(1)
        if not (raw.isascii() and raw.isdigit()) or len(raw) > 18:
            continue
        try:
            number = int(raw)
        except ValueError:
            continue
        if number > 0:
            numbers.add(number)
    return numbers


def extract_issue_ref(pr: dict[str, Any], repo: str = "") -> IssueRef | None:
    """Issue PR: явная ссылка из body > ветка ``harness/issue-<n>`` > shorthand.

    Явные ссылки в теле недоверенного PR (``owner/repo#N`` и полный URL
    issue) разрешаются только для owner'а репозитория PR (owned org из
    события): чужой owner, несколько разных ссылок или конфликт номера с
    веткой -- ReviewError, а не догадка. Shorthand ``#N`` относится к
    репозиторию PR и используется, только когда ни явной ссылки, ни номера
    в ветке нет (прежнее поведение не меняется).
    """
    current_repo = validate_repo_full_name(repo, field="PR repo")
    owner = current_repo.split("/", 1)[0]

    ref = str((pr.get("head") or {}).get("ref") or "")
    branch = _KERNEL_ISSUE_BRANCH_RE.match(ref)
    branch_number: int | None = None
    if branch:
        branch_number = _parse_bounded_int(branch.group(1))
        if branch_number is None:
            raise ReviewError(
                f"invalid issue branch reference {branch.group(0)[:32]!r}"
            )

    body = str(pr.get("body") or "")
    explicit = _parse_issue_body_refs(body)
    if explicit:
        normalized = {(name.casefold(), number) for name, number in explicit}
        if len(normalized) > 1:
            raise ReviewError(
                "ambiguous issue reference in PR body: "
                + ", ".join(f"{name}#{number}" for name, number in explicit)
                + "; link exactly one issue"
            )
        name, number = explicit[0]
        name = validate_repo_full_name(name, field="issue reference")
        if name.split("/", 1)[0].casefold() != owner.casefold():
            raise ReviewError(
                f"issue reference {name}#{number} points to a foreign owner; "
                f"only {owner!r} repositories are accepted"
            )
        if branch_number is not None and branch_number != number:
            raise ReviewError(
                f"ambiguous issue number: branch says {branch_number}, "
                f"body links {name}#{number}"
            )
        return IssueRef(name, number)

    if branch_number is not None:
        return IssueRef(current_repo, branch_number)

    shorthand = _parse_issue_body_shorthand(body)
    if len(shorthand) > 1:
        raise ReviewError(
            f"ambiguous issue number in PR body: {sorted(shorthand)}"
        )
    if shorthand:
        return IssueRef(current_repo, next(iter(shorthand)))
    return None


def extract_issue_number(pr: dict[str, Any], repo: str = "") -> int | None:
    """Номер issue из :func:`extract_issue_ref` (совместимая обёртка)."""
    ref = extract_issue_ref(pr, repo)
    return ref.number if ref is not None else None


# ------------------------------------------------------------------------ LLM
_PROMPT_PLACEHOLDER_RE = re.compile(r"\{\{([A-Z0-9_]+)\}\}")


def render_prompt(template: str, values: dict[str, str]) -> str:
    """Подставить ``{{PLACEHOLDER}}`` ровно за один проход.

    Значения — недоверенные данные (title/body/diff/issue). Если внутри них
    встретится текст другого плейсхолдера, он останется данными и не будет
    раскрыт повторной заменой.
    """

    def replace(match: re.Match[str]) -> str:
        return values.get(match.group(1), match.group(0))

    return _PROMPT_PLACEHOLDER_RE.sub(replace, template)


def prepare_diff(diff: str | None) -> tuple[str, bool]:
    """Обрезать diff до ``MAX_DIFF_CHARS``; вернуть ``(text, truncated)``.

    Единая точка усечения для всех четырёх prompt'ов: содержимое diff по-прежнему
    режется ровно на ``MAX_DIFF_CHARS`` (лимит не ослабляется), но при усечении
    подготовленный текст начинается с заголовка ``DIFF_TRUNCATED_HEADER`` ДО
    самого diff и заканчивается прежним маркером ``DIFF_TRUNCATED_MARKER``.
    Неусечённый diff возвращается как есть с ``truncated=False``.
    """
    text = diff or ""
    if len(text) <= MAX_DIFF_CHARS:
        return text, False
    return (
        f"{DIFF_TRUNCATED_HEADER}\n{text[:MAX_DIFF_CHARS]}\n{DIFF_TRUNCATED_MARKER}",
        True,
    )


def _resolve_prepared_diff(
    diff: str | None, diff_truncated: bool | None
) -> tuple[str, bool]:
    """Diff для билдера с безусловным соблюдением ``MAX_DIFF_CHARS``.

    Уже подготовленный ``prepare_diff`` текст (заголовок + ровно
    ``MAX_DIFF_CHARS`` префикса + маркер) опознаётся по содержимому и не
    режется повторно при любом флаге (в т.ч. legacy ``None``): иначе
    заголовок/маркер встали бы дважды, а хвост потерялся бы дважды.
    Всё остальное (сырой diff, неверный флаг, подделка под формат) идёт в
    обычный ``prepare_diff``: лимит не обходится.
    """
    text = diff or ""
    prefix = DIFF_TRUNCATED_HEADER + "\n"
    suffix = "\n" + DIFF_TRUNCATED_MARKER
    if (
        text.startswith(prefix)
        and text.endswith(suffix)
        and len(text) - len(prefix) - len(suffix) == MAX_DIFF_CHARS
    ):
        return text, True
    return prepare_diff(text)


def format_files_manifest(files: list[str] | None) -> str:
    """Полный манифест изменённых файлов: по одной строке ``- <path>`` на файл.

    Манифест не усекается даже при усечённом diff (иначе ревьюер не узнает
    о файлах за пределами показанного префикса). Формат — как в manual-channel.
    """
    return "\n".join(f"- {name}" for name in (files or []))


# ------------------------------------------------------- diff chunking (T10)
@dataclass(frozen=True)
class DiffChunk:
    """Один фрагмент diff'а для отдельного вызова модели.

    ``index`` 1-based, ``total`` — число фрагментов плана, ``files`` — пути,
    попавшие в текст (для детерминированной метки «фрагмент i/N»), ``text``
    — склеенные файловые секции без потерь и переупорядочивания.
    """

    index: int
    total: int
    files: tuple[str, ...]
    text: str


@dataclass(frozen=True)
class ChunkOutcome:
    """Вердикт одного фрагмента: домен ``approve``/``reject``/``unavailable``.

    ``reasons`` и ``model`` — диагностика для summary; сырой prompt/diff в
    результат не попадает.
    """

    index: int
    total: int
    verdict: str
    reasons: tuple[str, ...] = ()
    model: str = ""


def _join_segments(segments: Iterable[str]) -> str:
    """Склеить секции, гарантируя перевод строки между ними."""
    text = ""
    for segment in segments:
        if text and not text.endswith("\n"):
            text += "\n"
        text += segment
    return text


_C_ESCAPES = {
    "a": 7,
    "b": 8,
    "t": 9,
    "n": 10,
    "v": 11,
    "f": 12,
    "r": 13,
    '"': 34,
    "\\": 92,
}


def _unescape_git_path(raw: str) -> str:
    """Раскрыть git-кавычки пути: ``"b/\\320\\260.md"`` → ``b/а.md``.

    git (core.quotePath=true) квотирует не-ASCII байты octal-escape'ами и
    экранирует спецсимволы. Без раскрытия путь секции не совпал бы с путём
    files API, и проверка манифеста ложно блокировала бы approve.
    Нераспознанные escape'ы остаются как есть (fail-closed, не теряем байты).
    """
    text = str(raw)
    if len(text) >= 2 and text.startswith('"') and text.endswith('"'):
        text = text[1:-1]
    out = bytearray()
    index = 0
    while index < len(text):
        char = text[index]
        if char == "\\" and index + 1 < len(text):
            nxt = text[index + 1]
            if nxt in _C_ESCAPES:
                out.append(_C_ESCAPES[nxt])
                index += 2
                continue
            octal = text[index + 1: index + 4]
            if len(octal) == 3 and all(c in "01234567" for c in octal):
                out.append(int(octal, 8) & 0xFF)
                index += 4
                continue
        out.extend(char.encode("utf-8"))
        index += 1
    return out.decode("utf-8", "replace")


# Обратное отображение для _quote_git_path: реальные управляющие символы (и
# кавычка/обратный слэш) в C-style escape'ы git, а не буквы 'a'/'b'/'t'...
_GIT_QUOTE_ESCAPES = {
    chr(value): "\\" + key for key, value in _C_ESCAPES.items()
}


def _quote_git_path(text: str) -> str:
    """Заквотировать путь как git (core.quotePath=true), если это нужно.

    Зеркало ``_unescape_git_path``: обычный ASCII-путь возвращается как есть,
    путь с кавычками/обратными слэшами/управляющими или не-ASCII символами
    оборачивается в кавычки с C-style escape'ами. Синтезированные секции
    blob-fallback'а строятся из недоверенного ``filename`` files API:
    сырой перевод строки (или другой разделитель ``str.splitlines``) в имени
    вставил бы в diff фальшивые строки ``diff --git``/``+++ b/...`` и подорвал
    бы проверку покрытия манифеста (``content_complete``).
    """
    if not any(
        ch in '"\\' or ch.isspace() or ord(ch) < 0x20 or ord(ch) >= 0x7F
        for ch in text
    ):
        return text
    out: list[str] = ['"']
    for ch in text:
        escaped = _GIT_QUOTE_ESCAPES.get(ch)
        if escaped is not None:
            out.append(escaped)
        elif ord(ch) < 0x20 or ord(ch) == 0x7F:
            out.append(f"\\{ord(ch):03o}")
        elif ord(ch) < 0x7F:
            out.append(ch)
        else:
            # Не-ASCII кодируется UTF-8 байтами в octal, как у git; суррогат
            # (невалидный UTF-8) не роняет ревью: остаётся текстовым escape,
            # путь не совпадёт с манифестом -> fail-closed.
            out.append(
                "".join(
                    f"\\{b:03o}" for b in ch.encode("utf-8", "backslashreplace")
                )
            )
    out.append('"')
    return "".join(out)


def _section_path(header: str, segment: str) -> str:
    """Имя файла секции: ``+++ b/...`` → ``rename to`` → заголовок ``diff --git``."""
    for line in segment.splitlines():
        if line.startswith("@@"):
            break
        if line.startswith("+++ "):
            target = _unescape_git_path(line[4:].strip())
            if target.startswith("b/"):
                return target[2:]
            if target == "/dev/null":
                break
        if line.startswith("rename to "):
            return _unescape_git_path(line[len("rename to "):].strip())
    content = header.strip()
    if content.startswith("diff --git "):
        content = content[len("diff --git "):]
    if content.startswith('"'):
        # git квотирует имена со спецсимволами: "a/old name" "b/new name".
        # Имена разбираются токенайзером, а не split('" "')+strip('"'):
        # кавычка внутри имени экранирована как \", и наивная разборка
        # путала путь ('x"' -> 'x\', 'x" ' -> склейка обоих имён).
        names = re.findall(r'"(?:\\.|[^"\\])*"', content)
        if len(names) >= 2:
            content = names[1]
        elif names:
            content = names[0]
        if len(content) >= 2 and content.startswith('"') and content.endswith('"'):
            content = content[1:-1]
        elif content.startswith('"'):
            content = content[1:]
        content = _unescape_git_path(content)
    if content.startswith("b/"):
        return content[2:]
    marker = content.rfind(" b/")
    if marker >= 0:
        return content[marker + 3:]
    if content.startswith("a/"):
        return content[2:]
    return content


def split_diff_files(diff: str) -> list[tuple[str, str]]:
    """Разбить raw diff на файловые секции ``[(path, segment)]``.

    Секция начинается строкой ``diff --git`` (якорь на начало строки, чтобы
    не резать hunk-контент) и включает свои hunk'и, rename/binary-строки и
    маркер ``\\ No newline at end of file``. Текст до первой секции
    (preamble) не выбрасывается. Diff без ``diff --git`` (не git-формат) —
    один сегмент ``("<diff>", text)``. Пустой diff → [].
    """
    text = diff or ""
    if not text:
        return []
    starts = [match.start() for match in _DIFF_GIT_HEADER_RE.finditer(text)]
    if not starts:
        return [("<diff>", text)]
    sections: list[tuple[str, str]] = []
    if starts[0] > 0:
        sections.append(("<preamble>", text[: starts[0]]))
    for position, start in enumerate(starts):
        end = starts[position + 1] if position + 1 < len(starts) else len(text)
        segment = text[start:end]
        header = segment.splitlines()[0] if segment.splitlines() else ""
        sections.append((_section_path(header, segment), segment))
    return sections


_HUNK_HEADER_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@ ?(.*)$")


def format_code_map(diff: str, *, limit: int = CODE_MAP_MAX_ENTRIES) -> str:
    """Короткая карта ``file:line`` по hunk-заголовкам показанного diff'а.

    Новые номера строк (``+start,count`` из ``@@``) дают ревьюеру якоря для
    ссылок в reasons: ``path:12-34 (контекст функции из заголовка)``.
    Только показанная часть diff (при усечении карта честно неполная), не
    больше ``limit`` записей + строка «ещё N». Пустой/не-git diff → "".
    """
    entries: list[str] = []
    total = 0
    for path, segment in split_diff_files(diff or ""):
        if path in ("<preamble>", "<diff>"):
            continue
        for line in segment.splitlines():
            match = _HUNK_HEADER_RE.match(line)
            if match is None:
                continue
            start = int(match.group(1))
            count = int(match.group(2) or "1")
            if count <= 0:
                # Чистое удаление: новых строк нет, якорь на пустой диапазон
                # бесполезен (манифест файла и так виден в FILES).
                continue
            total += 1
            if len(entries) >= limit:
                continue
            span = f"{start}" if count == 1 else f"{start}-{start + count - 1}"
            context = re.sub(r"\s+", " ", match.group(3)).strip()
            context = context[:CODE_MAP_CONTEXT_CHARS]
            suffix = f" ({context})" if context else ""
            entries.append(f"- {path}:{span}{suffix}")
    if not entries:
        return ""
    if total > len(entries):
        entries.append(f"- … ещё {total - len(entries)} hunk(ов) не показано")
    return "\n".join(entries)


def _code_map_value(diff_text: str) -> str:
    """Значение ``{{CODE_MAP}}``: карта или явная пометка об отсутствии."""
    return format_code_map(diff_text) or "- (hunk-заголовков нет)"


def manifest_files_outside_source(
    manifest: Iterable[str], diff: str
) -> list[str]:
    """Файлы манифеста, которых нет ни одной секции в diff-источнике.

    Манифест — полный список файлов PR из files API; diff-источник — текст,
    который реально уйдёт ревьюеру (после blob-fallback). Файл манифеста без
    секции не ревьюится вообще, поэтому approve при непустом результате
    запрещён (fail-closed). Имена сопоставляются literal: ``_section_path``
    уже приводит ``+++ b/<path>``/rename к пути files API.

    Пустой diff или не-git текст (нет ни одной ``diff --git`` секции,
    sentinel ``<diff>``) не даёт сопоставить манифест с источником: ни один
    файл манифеста не доказан покрытым, поэтому возвращается весь манифест
    (fail-closed). Иначе approve проходил бы без покрытия ни одного файла.
    """
    names = [str(name) for name in manifest]
    present = {path for path, _segment in split_diff_files(diff)}
    if not present or present == {"<diff>"}:
        return names
    return [name for name in names if name not in present]


def group_diff_chunks(
    sections: Iterable[tuple[str, str]],
    *,
    max_chars: int = CHUNK_MAX_CHARS,
) -> list[list[tuple[str, str]]]:
    """Упаковать файловые секции в группы в исходном порядке.

    ``max_chars`` — мягкий лимит: жадная упаковка не превышает его, пока
    каждый сегмент в него помещается. Сегмент больше лимита не режется
    (hunk нельзя делить, файлы нельзя терять) и идёт отдельной
    oversized-группой; жёсткий предел остаётся MAX_DIFF_CHARS. Пустой
    вход → [].
    """
    groups: list[list[tuple[str, str]]] = []
    current: list[tuple[str, str]] = []
    current_len = 0
    for raw_path, raw_segment in sections:
        path = str(raw_path)
        segment = str(raw_segment)
        if not segment:
            continue
        if len(segment) > max_chars:
            if current:
                groups.append(current)
                current, current_len = [], 0
            groups.append([(path, segment)])
            continue
        separator = 1 if current and not current[-1][1].endswith("\n") else 0
        if current and current_len + separator + len(segment) > max_chars:
            groups.append(current)
            current, current_len = [], 0
            separator = 0
        current.append((path, segment))
        current_len += separator + len(segment)
    if current:
        groups.append(current)
    return groups


def plan_diff_chunks(
    diff: str,
    *,
    truncated: bool = False,
    threshold: int = CHUNK_THRESHOLD_CHARS,
    max_chars: int = CHUNK_MAX_CHARS,
    max_chunks: int = MAX_CHUNKS,
    force_full: bool = False,
) -> list[DiffChunk] | None:
    """Спланировать чанки или вернуть None (прежний single-call путь).

    None: diff усечён (approve и так запрещён), пуст, не длиннее порога,
    длиннее MAX_DIFF_CHARS (его судьба — truncation-путь), разбиение дало
    0/1 чанк, отдельный сегмент больше MAX_DIFF_CHARS или чанков больше
    ``max_chunks``. Чанкинг — оптимизация под gateway timeout, а не второй
    контракт: при переполнении cap'а файлы не отбрасываются и чанк не
    раздувается сверх MAX_DIFF_CHARS, а review идёт прежним single-call
    путём (он тоже fail-closed: approve без разобранного вердикта невозможен).

    ``force_full`` (blob-fallback, kernel-PR#282): планирование по ПОЛНОМУ
    diff'у без жёсткого MAX-гейта. После успешного blob-fallback усечённого
    diff'а все файлы без patch покрыты синтезированными секциями, поэтому
    чанки по полному тексту дают полное покрытие и approve не блокируется
    лимитом single-call'а. Per-chunk cap сохраняется: сегмент больше
    MAX_DIFF_CHARS — fail-closed ReviewError с именем файла (не тихая
    потеря), превышение ``max_chunks`` — тоже fail-closed ReviewError.
    Не-чанкованный путь (≤ threshold) не меняется.
    """
    if truncated and not force_full:
        return None
    text = diff or ""
    if not text.strip():
        return None
    if not force_full and (len(text) <= threshold or len(text) > MAX_DIFF_CHARS):
        return None
    sections = split_diff_files(text)
    oversized = sorted(
        {path for path, segment in sections if len(segment) > MAX_DIFF_CHARS}
    )
    if oversized:
        if not force_full:
            return None
        raise ReviewError(
            "chunk plan: file section exceeds the hard cap "
            f"({MAX_DIFF_CHARS} chars): " + ", ".join(oversized)
        )
    groups = group_diff_chunks(sections, max_chars=max_chars)
    if len(groups) <= 1:
        return None
    if len(groups) > max_chunks:
        if not force_full:
            return None
        raise ReviewError(
            f"chunk plan: {len(groups)} chunks exceed the limit ({max_chunks})"
        )
    total = len(groups)
    return [
        DiffChunk(
            index=index,
            total=total,
            files=tuple(path for path, _segment in group),
            text=_join_segments(segment for _path, segment in group),
        )
        for index, group in enumerate(groups, start=1)
    ]


def _chunk_scope_block(
    chunk: DiffChunk,
    *,
    manifest: Iterable[str] | None = None,
    planned: Iterable[DiffChunk] | None = None,
) -> str:
    """Scoping-текст чанка: плановое разбиение ≠ усечение diff'а.

    Явно перечисляет полный манифест файлов PR и где каждый файл ревьюится
    (этот фрагмент / другой фрагмент / не показан в diff). Без этого модель
    видит в diff'е лишь часть файлов манифеста и трактует это как truncation,
    реджектя валидный чанк (живой факт 2026-12: чанк 1/3 отвергнут как
    «diff усечён», хотя разбиение было плановым).
    """
    names = [str(name) for name in (manifest or [])]
    location: dict[str, int] = {name: chunk.index for name in chunk.files}
    for item in planned or ():
        for name in item.files:
            location.setdefault(name, item.index)
    if names:
        lines = [f"Полный манифест файлов PR ({len(names)}; каждый ревьюится ровно один раз):"]
        for name in names:
            where = location.get(name)
            if where == chunk.index:
                tag = f"этот фрагмент {chunk.index}/{chunk.total}"
            elif where is not None:
                tag = f"другой фрагмент {where}/{chunk.total}"
            else:
                tag = "нет секции в diff (binary/too large)"
            lines.append(f"- {name} [{tag}]")
        manifest_text = "\n".join(lines)
    else:
        manifest_text = "Полный манифест файлов PR не передан."
    own = ", ".join(chunk.files) if chunk.files else "(нет)"
    return (
        f"КОНТЕКСТ ФРАГМЕНТА (плановое разбиение diff'а, НЕ усечение): "
        f"это фрагмент {chunk.index}/{chunk.total}.\n"
        f"Diff PR разбит на {chunk.total} фрагментов по файлам; ни один файл "
        "не потерян. Ревьюй только файлы этого фрагмента: " + own + ".\n"
        "Файлы из других фрагментов отсутствуют здесь ожидаемо — они "
        "ревьюятся в своих фрагментах.\n"
        "НЕ ставь reject из-за неполного diff'а, отсутствия файлов манифеста "
        "или слова «фрагмент»: это не усечение (diff_truncated: false). "
        "Правило «усечённый diff → reject» применяется только при явных "
        "маркерах усечения в тексте diff'а (заголовок об усечении в начале и "
        "маркер обрезки в конце) — в этом фрагменте таких маркеров нет.\n"
        + manifest_text
    )


_RESPONSE_RULES_HEADING = "## Правила ответа"


def _insert_prompt_note(prompt: str, note: str) -> str:
    """Вставить note перед последней секцией «Правила ответа» (или в конец).

    rfind — чтобы заголовок, пришедший из diff-данных, не перехватывал
    вставку. Сам diff-текст остаётся байт-в-байт.
    """
    position = prompt.rfind(_RESPONSE_RULES_HEADING)
    if position >= 0:
        return prompt[:position] + note + "\n\n" + prompt[position:]
    return prompt.rstrip("\n") + "\n\n" + note + "\n"


def _harness2_run_for(
    *,
    llm: Any,
    review_api_key: str,
    key_env: Mapping[str, str],
    streams: Sequence[Any],
    key_chain: Sequence[str],
    cfg: ReviewLLMConfig,
    review_started: float,
    clock_fn: Callable[[], float],
    sleep_fn: Callable[[float], None],
    retry_backoff: Callable[[], float],
    accepts_timeout: bool,
) -> Callable[
    [list[tuple[int | None, str]], list[dict[str, Any]], tuple[Any, ...]],
    Callable[[str], dict[str, Any]],
]:
    """Фабрика Harness²-вызовов поверх существующего ``_run_review_unit``.

    По (цепочка попыток, список attempt-записей, потоки) возвращает callable
    ``_run_review_unit`` с ТЕМИ ЖЕ ключами/бюджетом/ретраями — логика
    single-call не копируется; attempt-записи каждый кандидат/assembler
    копит в свой список, порядок слияния задаёт ``run_harness2_review``
    (кандидаты по индексу, потом assembler). Параллельные кандидаты не
    ломают lease/streams: резолв ключей идёт через штатный
    ``_resolve_attempt_key`` внутри ``_run_review_unit``.
    """

    def make(
        entries: list[tuple[int | None, str]],
        attempt_log: list[dict[str, Any]],
        stream_list: tuple[Any, ...],
    ) -> Callable[[str], dict[str, Any]]:
        return lambda text: _run_review_unit(
            text,
            llm=llm,
            review_api_key=review_api_key,
            entries=list(entries),
            key_env=key_env,
            streams=stream_list if stream_list is not None else streams,
            key_chain=key_chain,
            cfg=cfg,
            review_started=review_started,
            clock_fn=clock_fn,
            sleep_fn=sleep_fn,
            retry_backoff=retry_backoff,
            accepts_timeout=accepts_timeout,
            attempts=attempt_log,
        )

    return make


def _chunk_prompt(
    prompt: str,
    chunk: DiffChunk,
    *,
    manifest: Iterable[str] | None = None,
    planned: Iterable[DiffChunk] | None = None,
) -> str:
    """Вставить в chunk-prompt scope-блок перед правилами ответа.

    Блок ставится ВНЕ diff-текста (перед последней секцией «Правила ответа»,
    а если её нет — в конец prompt'а): сам сегмент остаётся байт-в-байт, а
    модель явно видит, что фрагмент i/N — штатная фрагментация, а не
    усечение.
    """
    note = "---\n" + _chunk_scope_block(chunk, manifest=manifest, planned=planned)
    return _insert_prompt_note(prompt, note)


# --------------------------------------- absence-claim verification (#58)
# Ревьюер видит только hunk'и patch'а (get_pull_diff): импорт/определение вне
# показанного контекста выглядит отсутствующим. Живой факт fah-shell#54:
# reject «тесты используют contextlib.redirect_stdout без импорта contextlib»,
# хотя ``import contextlib`` есть в файле на exact head (строка 3, вне hunk'а).
# Утверждение об отсутствии символа проверяется по ПОЛНОМУ содержимому файла
# на exact head: если символ там есть, тот же фрагмент переспрашивается ОДИН
# раз с фактическим доказательством. Настоящее отсутствие остаётся reject'ом
# (fail-closed): без доказательства присутствия вердикт не меняется.
ABSENCE_EVIDENCE_MAX_CHARS = 2_000
_SYMBOL_RE = re.compile(
    r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*"
)
# Явные формулировки «символ отсутствует»: только они дают право на
# детерминированную проверку. Размытые причины не трогаются (fail-closed).
_ABSENCE_CLAIM_PATTERNS = (
    # «без импорта contextlib», «без импорта `contextlib`»
    re.compile(r"без\s+импорт(?:а|ов)?\s+`?([A-Za-z_][A-Za-z0-9_.]*)", re.I),
    # «нет импорта x», «импорт x отсутствует», «импорта x не хватает»
    re.compile(r"нет\s+импорт(?:а|ов)?\s+`?([A-Za-z_][A-Za-z0-9_.]*)", re.I),
    re.compile(
        r"импорт(?:а|ов)?\s+`?([A-Za-z_][A-Za-z0-9_.]*)`?\s+"
        r"(?:нет|отсутствует|не\s+хватает)",
        re.I,
    ),
    # «x не импортирован(а)», «x не определён», «x не объявлен»
    re.compile(r"`?([A-Za-z_][A-Za-z0-9_.]*)`?\s+не\s+импортир", re.I),
    re.compile(r"`?([A-Za-z_][A-Za-z0-9_.]*)`?\s+не\s+определ[её]н", re.I),
    re.compile(r"не\s+определ[её]н[аоы]?\s+`?([A-Za-z_][A-Za-z0-9_.]*)", re.I),
    re.compile(r"`?([A-Za-z_][A-Za-z0-9_.]*)`?\s+не\s+объявлен", re.I),
    # English phrasings
    re.compile(r"missing\s+import\s+(?:of\s+)?`?([A-Za-z_][A-Za-z0-9_.]*)", re.I),
    re.compile(r"without\s+importing\s+`?([A-Za-z_][A-Za-z0-9_.]*)", re.I),
    re.compile(r"`?([A-Za-z_][A-Za-z0-9_.]*)`?\s+is\s+not\s+imported", re.I),
    re.compile(r"undefined\s+`?([A-Za-z_][A-Za-z0-9_.]*)", re.I),
)


def _absence_claim_symbols(reason: str) -> list[str]:
    """Символы, про отсутствие которых явно утверждает reason.

    Возвращает уникальные имена в порядке появления; пустой список -- причина
    вне этого класса (её не проверяем и не трогаем).
    """
    text = str(reason or "")
    found: list[str] = []
    for pattern in _ABSENCE_CLAIM_PATTERNS:
        for match in pattern.finditer(text):
            symbol = match.group(1).strip("`'\".,:;()[]")
            if _SYMBOL_RE.fullmatch(symbol) and symbol not in found:
                found.append(symbol)
    return found


def _module_bindings(
    text: str,
) -> tuple[dict[str, int], dict[str, tuple[str, int]]]:
    """Имена верхнего уровня файла: (bindings, from_imports).

    ``bindings``: имя -> строка (``import a.b`` даёт ``a``, ``import a as c`` --
    ``c``, ``def f``/``class F``/``x = ...`` -- свои имена). ``from_imports``:
    имя -> (модуль, строка) для ``from m import name [as alias]``.

    Учитываются только строки с нулевым отступом: импорт внутри функции не
    доказывает доступность имени в модуле (fail-closed).
    """
    bindings: dict[str, int] = {}
    from_imports: dict[str, tuple[str, int]] = {}
    for number, line in enumerate(str(text or "").splitlines(), start=1):
        if not line or line[0].isspace():
            continue
        code = line.split("#", 1)[0].strip()
        if not code:
            continue
        if code.startswith("import "):
            for item in code[len("import "):].split(","):
                parts = item.split()
                if not parts:
                    continue
                if len(parts) >= 3 and parts[1] == "as":
                    bindings.setdefault(parts[2], number)
                else:
                    bindings.setdefault(parts[0].split(".")[0], number)
            continue
        from_match = re.match(r"from\s+(\S+)\s+import\s+(.+)", code)
        if from_match:
            module = from_match.group(1)
            names = from_match.group(2).strip("() ")
            for item in names.split(","):
                parts = item.split()
                if not parts:
                    continue
                name = (
                    parts[2]
                    if len(parts) >= 3 and parts[1] == "as"
                    else parts[0]
                )
                if name and name != "*":
                    from_imports.setdefault(name, (module, number))
            continue
        definition = (
            re.match(r"(?:async\s+)?def\s+([A-Za-z_][A-Za-z0-9_]*)", code)
            or re.match(r"class\s+([A-Za-z_][A-Za-z0-9_]*)", code)
            or re.match(r"([A-Za-z_][A-Za-z0-9_]*)\s*(?::[^=]*)?=", code)
        )
        if definition:
            bindings.setdefault(definition.group(1), number)
    return bindings, from_imports


def _line_at(text: str, number: int) -> str:
    lines = str(text or "").splitlines()
    if 1 <= number <= len(lines):
        return lines[number - 1]
    return ""


def _module_symbol_evidence(text: str, symbol: str) -> tuple[int, str] | None:
    """Строка module-level импорта/определения символа в полном файле.

    Для ``root.tail`` достаточно ``import root``/``root = ...`` либо
    ``from root import tail`` (модуль может быть и пакетом ``a.root``).
    None -- символ не доказан этим файлом.
    """
    bindings, from_imports = _module_bindings(text)
    parts = str(symbol or "").split(".")
    root = parts[0]
    if root in bindings:
        number = bindings[root]
        return number, _line_at(text, number)
    if len(parts) > 1:
        tail = parts[-1]
        imported = from_imports.get(tail)
        if imported is not None:
            module, number = imported
            if module == root or module.endswith("." + root):
                return number, _line_at(text, number)
    return None


def _symbol_used(text: str, symbol: str) -> bool:
    """Упоминается ли корень символа в тексте файла (использование/импорт)."""
    root = str(symbol or "").split(".")[0]
    if not root:
        return False
    return re.search(rf"(?<![\w.]){re.escape(root)}\b", str(text or "")) is not None


def _absence_refutation_note(
    reasons: Iterable[str],
    *,
    files: Iterable[str],
    diff_text: str,
    gh: Any,
    repo: str,
    ref: str,
    cache: dict[str, str | None],
) -> str:
    """Доказательство присутствия символов или "" (вердикт не трогаем).

    Проверяются ТОЛЬКО reject'ы, у которых КАЖДАЯ причина -- явное утверждение
    об отсутствии символа: одна содержательная причина отменяет весь разбор.
    Кандидаты -- файлы фрагмента, в diff-секции которых упомянут корень
    символа; содержимое тянется из exact head (кеш на весь review). Если хоть
    один файл использует символ, но не импортирует/не определяет его, --
    доказательства нет и reject остаётся.
    """
    reason_texts = [str(item).strip() for item in reasons if str(item).strip()]
    if not reason_texts:
        return ""
    claimed: list[str] = []
    for reason in reason_texts:
        symbols = _absence_claim_symbols(reason)
        if not symbols:
            return ""
        claimed.extend(item for item in symbols if item not in claimed)
    if not claimed:
        return ""
    segments = {path: segment for path, segment in split_diff_files(diff_text)}
    names = [str(name) for name in files]
    evidence: list[str] = []
    for symbol in claimed:
        root = symbol.split(".")[0]
        candidates = [
            name
            for name in names
            if re.search(
                rf"(?<![\w.]){re.escape(root)}\b", segments.get(name, "")
            )
        ]
        if not candidates:
            return ""
        found_for_symbol: list[str] = []
        for name in candidates:
            if name not in cache:
                try:
                    cache[name] = str(gh.get_file_text(repo, name, ref))
                except Exception:  # noqa: BLE001 -- нет контекста: fail-closed
                    cache[name] = None
            text = cache[name]
            if text is None:
                return ""
            located = _module_symbol_evidence(text, symbol)
            if located is None:
                if _symbol_used(text, symbol):
                    # Символ реально используется, но не найден в полном
                    # файле: утверждение может быть верным -- не опровергаем.
                    return ""
                continue
            number, source = located
            found_for_symbol.append(f"{name}:{number}: {source.strip()}")
        if not found_for_symbol:
            return ""
        evidence.extend(found_for_symbol)
    lines = "\n".join(f"- {item}" for item in evidence)
    if len(lines) > ABSENCE_EVIDENCE_MAX_CHARS:
        lines = lines[:ABSENCE_EVIDENCE_MAX_CHARS] + "\n- … (сокращено)"
    return (
        "---\n"
        "ПРОВЕРКА ОТСУТСТВИЯ СИМВОЛОВ (полное содержимое файлов на exact head "
        f"{ref}):\n"
        f"{lines}\n"
        "Это факты из ПОЛНОГО файла, а не из hunk-контекста: показанный diff "
        "неполон, и импорт/определение мог быть вне его hunk'ов. Утверждение "
        "об отсутствии опровергнуто. Пересмотри вердикт: если других причин "
        "reject нет -- approve; если есть настоящая проблема -- reject с ней."
    )


def _review_with_absence_retry(
    prompt: str,
    *,
    run: Callable[[str], dict[str, Any]],
    files: Iterable[str],
    diff_text: str,
    gh: Any,
    repo: str,
    ref: str,
    cache: dict[str, str | None],
) -> dict[str, Any]:
    """Один review-вызов; reject с опровергнутыми причинами переспрашивается.

    Повтор ровно один: второй вердикт финален (approve/reject/unavailable --
    как ответила модель). Без доказательства присутствия символа второй вызов
    не делается и reject остаётся.
    """
    unit = run(prompt)
    if str(unit.get("verdict") or "") != "reject":
        return unit
    note = _absence_refutation_note(
        unit.get("reasons") or (),
        files=files,
        diff_text=diff_text,
        gh=gh,
        repo=repo,
        ref=ref,
        cache=cache,
    )
    if not note:
        return unit
    return run(_insert_prompt_note(prompt, note))


def _chunk_table(outcomes: Iterable[ChunkOutcome]) -> str:
    """Компактная chunk-таблица для summary: индексы и вердикты, без diff."""
    return "chunks: " + " ".join(
        f"{item.index}/{item.total}={item.verdict}" for item in outcomes
    )


def aggregate_chunk_outcomes(outcomes: Iterable[ChunkOutcome]) -> str:
    """Свернуть вердикты чанков: reject > unavailable > approve.

    Любой reject → reject: при early-stop reject список частичный, но
    reject в нём уже есть и доминирует. Иначе любой unavailable →
    unavailable. Approve возможен только при полном покрытии (каждый
    ``index`` из 1..``total`` ровно один раз, все approve): частичный
    список без reject не доказывает approve. Пустой список →
    ``ReviewError`` (агрегировать нечего).
    """
    items = list(outcomes)
    if not items:
        raise ReviewError("cannot aggregate an empty chunk outcome list")
    verdicts = [str(item.verdict).strip().lower() for item in items]
    if any(verdict == "reject" for verdict in verdicts):
        return "reject"
    if any(verdict != "approve" for verdict in verdicts):
        return "unavailable"
    totals = {item.total for item in items}
    if len(totals) != 1:
        return "unavailable"
    total = next(iter(totals))
    if len(items) != total or sorted(item.index for item in items) != list(
        range(1, total + 1)
    ):
        return "unavailable"
    return "approve"


def finalize_verdict(verdict: str, *, truncated: bool = False) -> str:
    """Финальный вердикт: усечённый diff запрещает approve (→ reject)."""
    value = str(verdict or "").strip().lower()
    if truncated and value == "approve":
        return "reject"
    return value


def finalize_coverage_verdict(
    verdict: str,
    *,
    truncated: bool = False,
    content_complete: bool = True,
) -> str:
    """Финальный вердикт с fail-closed покрытием контента.

    Прежний контракт усечения (``finalize_verdict``) сохраняется, плюс
    approve запрещён, если ``content_complete`` не доказан: info-секция
    modified-файла не покрывает файл, файл манифеста отсутствует в
    источнике diff'а и т.п. Reject/unavailable не переписываются.
    """
    value = finalize_verdict(verdict, truncated=truncated)
    if value == "approve" and not content_complete:
        return "reject"
    return value


def files_without_patch(files_raw: list[dict[str, Any]]) -> list[str]:
    """Файлы, для которых files API не отдал ``patch`` (binary / too large).

    GitHub опускает ``patch`` у бинарных и слишком больших файлов; пустой или
    нестроковый patch считаем отсутствующим (fail-closed).
    """
    missing: list[str] = []
    for item in files_raw:
        if not isinstance(item, dict):
            continue
        patch = item.get("patch")
        if not isinstance(patch, str) or not patch.strip():
            missing.append(str(item.get("filename") or ""))
    return missing


# ------------------------------------------------------------ blob-fallback
# kernel-PR#282: diff 482 993 симв. > MAX_DIFF_CHARS → усечение; files API
# без patch у двух удалённых файлов (206 803 и 125 323 байта в base) →
# прежний код бросал ReviewError до LLM (prompt_chars=0): ревьюер реджектил
# вслепую. Fallback тянет содержимое blob-ами из base и синтезирует
# обычные diff-секции, которые чанкуются на общих основаниях.
def _decode_blob_text(
    path: str, content_b64: str, *, max_bytes: int | None = None
) -> str:
    """Декодировать base64 blob'а; NUL-байт — бинарный файл (fail-closed).

    UTF-8 строгий: невалидные байты НЕ заменяются на U+FFFD. Иначе разные
    невалидные байты base/head дают одинаковый текст, пустой difflib и
    ложное покрытие файла (approve без показа изменения). Ошибка
    декодирования — BlobContentError с именем файла: контент недоступен
    для ревью, файл не покрыт.

    ``max_bytes`` (если задан) ограничивает размер декодированного blob'а:
    больший blob не покрывается чанками ревьюера — ReviewError с именем
    файла. Base64 декодируется строго (``validate=True``) после удаления
    пробельных символов — GitHub вставляет переводы строк в content;
    мусорные символы не игнорируются молча.
    """
    compact = "".join(str(content_b64).split())
    try:
        raw = base64.b64decode(compact, validate=True)
    except (ValueError, TypeError) as exc:
        raise ReviewError(f"cannot decode blob for {path}: {exc}") from exc
    if max_bytes is not None and len(raw) > max_bytes:
        raise ReviewError(
            f"blob for {path} is too large to review: {len(raw)} bytes"
        )
    if b"\x00" in raw:
        raise ReviewError(
            f"file {path} appears to be binary; its patch is not available"
        )
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise BlobContentError(
            f"file {path} is not valid UTF-8 (invalid byte at offset "
            f"{exc.start}); its content cannot be reviewed"
        ) from exc


@dataclass(frozen=True)
class BlobSections:
    """Итог blob-fallback: синтезированный текст и покрытие файлов.

    ``covered`` — файлы, чей контент полностью попал в секции (removed:
    весь base; modified: честный полный base-vs-head diff). ``incomplete``
    — modified-файлы, для которых показана только info-секция (размеры,
    причина недоступности head и крайние строки): info-секция НЕ считается
    покрытием файла, approve при непустом ``incomplete`` запрещён
    (fail-closed).
    """

    text: str = ""
    covered: tuple[str, ...] = ()
    incomplete: tuple[str, ...] = ()


def _split_content_lines(text: str) -> list[str]:
    """Строки контента без хвостового пустого элемента (после финального \\n)."""
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return lines


def _removed_line_batches(
    lines: list[str], *, max_chars: int = BLOB_SECTION_MAX_CHARS
) -> list[tuple[int, list[str]]]:
    """Нарезать строки удалённого файла на батчи ≤ ``max_chars``.

    Каждый батч — сплошной диапазон строк с корректным стартовым номером:
    заголовок hunk'а ``@@ -start,count +0,0 @@`` остаётся честным. Одиночная
    строка длиннее лимита идёт собственным батчем (её нельзя резать).
    """
    batches: list[tuple[int, list[str]]] = []
    current: list[str] = []
    current_len = 0
    start = 1
    for number, line in enumerate(lines, start=1):
        piece = len(line) + 2  # префикс '-' + перевод строки
        if current and current_len + piece > max_chars:
            batches.append((start, current))
            current, current_len, start = [], 0, number
        current.append(line)
        current_len += piece
    if current:
        batches.append((start, current))
    return batches


def _removed_file_sections(path: str, text: str) -> list[str]:
    """Diff-секции удалённого файла: весь контент как удаляемые строки.

    Файл без patch слишком велик для одной секции: контент нарезается
    батчами строк, каждая секция ≤ ~BLOB_SECTION_MAX_CHARS и проходит
    группировку чанков как обычная файловая секция. Путь квотируется
    git-стилем: имя файла из files API недоверенное и не должно вставлять
    в diff сырые переводы строк.
    """
    source = _quote_git_path("a/" + path)
    target = _quote_git_path("b/" + path)
    header = (
        f"diff --git {source} {target}\n"
        "deleted file mode 100644\n"
        f"--- {source}\n"
        "+++ /dev/null\n"
    )
    lines = _split_content_lines(text)
    if not lines:
        return [header.rstrip("\n")]
    sections: list[str] = []
    for start, batch in _removed_line_batches(lines):
        hunk = f"@@ -{start},{len(batch)} +0,0 @@\n"
        body = "".join(f"-{line}\n" for line in batch)
        sections.append(header + hunk + body.rstrip("\n"))
    return sections


def _clip_info_preview_line(line: str) -> str:
    """Клипнуть preview-строку секции-информации до BLOB_INFO_LINE_MAX_CHARS.

    Длинная строка blob'а не должна раздувать секцию выше MAX_DIFF_CHARS:
    показываются первые BLOB_INFO_LINE_MAX_CHARS символов, а маркер
    «… (+N chars)» честно сообщает, сколько символов опущено. Короткие
    строки возвращаются без изменений (никакого маркера).
    """
    limit = BLOB_INFO_LINE_MAX_CHARS
    if len(line) <= limit:
        return line
    return f"{line[:limit]} … (+{len(line) - limit} chars)"


def _oversized_file_info_section(
    path: str, base_text: str, head_text: str | None, *, head_error: str = ""
) -> str:
    """Явная секция «файл слишком велик для patch»: размеры + крайние строки.

    Ревьюер не остаётся слепым: он видит размеры blob'ов обеих сторон и
    крайние строки контента; полная построчная сверка для такого файла
    невозможна, что честно указано в тексте секции. ``head_error`` сохраняет
    причину недоступности head-blob'а (404/too large/network).
    """
    base_lines = _split_content_lines(base_text)
    head_lines = (
        _split_content_lines(head_text) if head_text is not None else None
    )
    if head_lines is not None:
        head_info = (
            f"head blob {len(head_text)} bytes, {len(head_lines)} lines"
        )
    else:
        head_info = "head blob unavailable" + (
            f" ({head_error})" if head_error else ""
        )
    out = [
        f"diff --git {_quote_git_path('a/' + path)} {_quote_git_path('b/' + path)}",
        f"--- {_quote_git_path('a/' + path)}",
        f"+++ {_quote_git_path('b/' + path)}",
        (
            f"NOTE: file too large for patch: base blob {len(base_text)} bytes, "
            f"{len(base_lines)} lines; {head_info}. Показаны первые и последние "
            "строки контента, середина опущена."
        ),
    ]
    if len(base_lines) > 2 * BLOB_INFO_CONTEXT_LINES:
        preview = (
            base_lines[:BLOB_INFO_CONTEXT_LINES]
            + ["... (середина base-контента не показана) ..."]
            + base_lines[-BLOB_INFO_CONTEXT_LINES:]
        )
    else:
        preview = base_lines
    out.extend(" " + _clip_info_preview_line(line) for line in preview)
    if head_lines is not None:
        out.append("head content preview:")
        if len(head_lines) > 2 * BLOB_INFO_CONTEXT_LINES:
            head_preview = (
                head_lines[:BLOB_INFO_CONTEXT_LINES]
                + ["... (середина head-контента не показана) ..."]
                + head_lines[-BLOB_INFO_CONTEXT_LINES:]
            )
        else:
            head_preview = head_lines
        out.extend(" " + _clip_info_preview_line(line) for line in head_preview)
    return "\n".join(out)


_UNIFIED_HUNK_HEADER_RE = re.compile(
    r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(.*)$"
)


def _modified_hunk_header(
    old_first: int, old_count: int, new_first: int, new_count: int, suffix: str
) -> str:
    """Заголовок hunk'а с явными пересчитанными диапазонами.

    ``*_first`` — 1-based номер первой строки стороны в отрезке. Непустой
    диапазон начинается с неё; пустой адресуется строке перед вставкой
    (git-норма), поэтому старт на единицу меньше (clamp на 0 для пустой
    base/head стороны). ``suffix`` (контекст после ``@@``) сохраняется как
    был: при нарезке hunk'а на отрезки он остаётся верным описанием места.
    """
    old_start = old_first if old_count else max(old_first - 1, 0)
    new_start = new_first if new_count else max(new_first - 1, 0)
    return f"@@ -{old_start},{old_count} +{new_start},{new_count} @@{suffix}"


def _modified_diff_batches(
    unified: list[str],
    *,
    max_chars: int = CHUNK_MAX_CHARS,
    max_batches: int = MAX_FORCED_CHUNKS,
) -> list[str] | None:
    """Нарезать unified diff modified-файла на батчи строк ≤ ``max_chars``.

    Полный base-vs-head diff больше MAX_DIFF_CHARS, но его можно честно
    разбить: каждая строка диффа сохраняется в исходном порядке, каждый
    батч повторяет file-header и получает пересчитанные заголовки
    ``@@ -o,n +h,m @@`` для своих отрезков hunk'ов (номера строк и counts
    соответствуют ровно строкам этого батча). None — честный батчинг
    невозможен, вызывающий остаётся на info/incomplete пути (fail-closed):
    одиночная строка с заголовками не влезает в MAX_DIFF_CHARS, батчей
    больше ``max_batches`` (force_full-план их не отревьюит) или diff не
    распознан как unified.

    Батчи самодостаточны (file-header повторён в каждом), поэтому один файл
    легально попадает в несколько чанков: scope-блок помечает его текущим
    фрагментом, а CODE_MAP перечисляет hunk'и каждого батча со своими
    честными якорями.
    """
    header_lines: list[str] = []
    index = 0
    while index < len(unified) and not unified[index].startswith("@@"):
        header_lines.append(unified[index])
        index += 1
    if not header_lines or index == len(unified):
        return None
    header_text = "\n".join(header_lines)
    batches: list[str] = []
    current: list[str] = [header_text]
    current_len = len(header_text)
    header_index: int | None = None
    old_first = new_first = old_count = new_count = 0
    old_pos = new_pos = 0
    suffix = ""

    def flush() -> None:
        nonlocal current, current_len, header_index
        batches.append("\n".join(current))
        current = [header_text]
        current_len = len(header_text)
        header_index = None

    for line in unified[index:]:
        match = _UNIFIED_HUNK_HEADER_RE.match(line)
        if match is not None:
            # old_pos/new_pos -- 1-based номера СЛЕДУЮЩИХ строк сторон.
            # У пустого диапазона заголовок адресует строку перед вставкой,
            # поэтому следующая строка стороны на единицу больше.
            old_pos = int(match.group(1))
            if match.group(2) is not None and int(match.group(2)) == 0:
                old_pos += 1
            new_pos = int(match.group(3))
            if match.group(4) is not None and int(match.group(4)) == 0:
                new_pos += 1
            suffix = match.group(5)
            header_index = None
            continue
        if line.startswith("\\"):
            # Маркер «No newline at end of file»: не расходует строки и
            # приклеивается к предыдущей строке того же батча.
            if header_index is None:
                continue
            current.append(line)
            current_len += 1 + len(line)
            continue
        if line.startswith("-"):
            add_old, add_new = 1, 0
        elif line.startswith("+"):
            add_old, add_new = 0, 1
        elif line.startswith(" ") or line == "":
            add_old, add_new = 1, 1
        else:
            # Не unified-строка: честные counts не гарантировать — fail-closed.
            return None
        if header_index is not None:
            candidate = _modified_hunk_header(
                old_first,
                old_count + add_old,
                new_first,
                new_count + add_new,
                suffix,
            )
            delta = (
                len(candidate) - len(current[header_index]) + 1 + len(line)
            )
            if current_len + delta > max_chars:
                flush()
        if header_index is None:
            # Старт отрезка фиксируется по номеру первой строки КАЖДОЙ
            # стороны: односторонняя первая строка не сдвигает старт другой
            # стороны, если позже в отрезок войдут её строки.
            old_first = old_pos
            new_first = new_pos
            old_count = new_count = 0
            current.append(
                _modified_hunk_header(old_first, 0, new_first, 0, suffix)
            )
            current_len += 1 + len(current[-1])
            header_index = len(current) - 1
        old_count += add_old
        new_count += add_new
        new_header = _modified_hunk_header(
            old_first, old_count, new_first, new_count, suffix
        )
        current_len += (
            len(new_header) - len(current[header_index]) + 1 + len(line)
        )
        current[header_index] = new_header
        current.append(line)
        old_pos += add_old
        new_pos += add_new
    if header_index is not None:
        batches.append("\n".join(current))
    if not batches or len(batches) > max_batches:
        return None
    if any(len(batch) > MAX_DIFF_CHARS for batch in batches):
        return None
    return batches


def _modified_file_sections(
    path: str,
    base_text: str,
    head_text: str | None,
    *,
    head_error: str = "",
) -> tuple[list[str], bool]:
    """Diff-секции изменённого файла: base-vs-head, иначе секция-информация.

    Если head-blob доступен и полный unified diff помещается в
    MAX_DIFF_CHARS — честный diff base vs head (одна секция; чанковая
    группировка сделает её oversized-чанком при необходимости), ``complete
    = True``. Если diff больше MAX_DIFF_CHARS, но честно режется на батчи
    строк (каждый ≤ CHUNK_MAX_CHARS, со своим file-header и пересчитанными
    ``@@``-заголовками) — несколько секций, ``complete = True``: все строки
    файла покрыты. Иначе (head недоступен, одиночная строка не влезает в
    MAX_DIFF_CHARS, батчей больше лимита force_full-плана) — секция-
    информация с размерами, причиной недоступности head (``head_error``) и
    крайними строками; это НЕ покрытие файла: ``complete = False``
    (fail-closed, approve при таком файле запрещён).
    """
    if head_text is None:
        return [
            _oversized_file_info_section(
                path, base_text, None, head_error=head_error
            )
        ], False
    base_lines = _split_content_lines(base_text)
    head_lines = _split_content_lines(head_text)
    unified = list(
        difflib.unified_diff(
            base_lines,
            head_lines,
            fromfile=_quote_git_path("a/" + path),
            tofile=_quote_git_path("b/" + path),
            lineterm="",
        )
    )
    section = (
        f"diff --git {_quote_git_path('a/' + path)} {_quote_git_path('b/' + path)}\n"
        + "\n".join(unified)
    )
    if len(section) <= MAX_DIFF_CHARS:
        return [section], True
    batches = _modified_diff_batches(
        [
            f"diff --git {_quote_git_path('a/' + path)} "
            f"{_quote_git_path('b/' + path)}"
        ]
        + unified
    )
    if batches is None:
        return [_oversized_file_info_section(path, base_text, head_text)], False
    return batches, True


def _fetch_base_blob_text(
    gh: GitHub, *, repo: str, path: str, ref: str, item: dict[str, Any]
) -> str:
    """Контент blob'а из base: contents API, при 404 removed-файла — blobs API.

    Files API ``sha`` — blob HEAD-версии файла, а не base: для modified
    подстановка дала бы пустой difflib и тихую потерю содержимого. Поэтому
    sha-fallback разрешён только для ``removed`` (файла нет в head, sha
    указывает на base blob). Для не-removed 404 contents API ReviewError с
    именем файла всплывает в прежнюю формулировку «diff truncated …»
    (fail-closed, как reject «no patch»), sha-fallback не вызывается.
    Любой сбой — ReviewError с именем файла, а не тихий пропуск. Пустой
    ``ref`` запрещён: contents API с ``?ref=`` отдал бы контент дефолтной
    ветки, и base-сторона молча оказалась бы не той версией файла.
    """
    if not str(ref).strip():
        raise ReviewError(
            f"blob fallback failed for {path}: base ref is empty"
        )
    try:
        return gh.get_blob_text(repo, path, ref)
    except GitHubError as exc:
        if exc.status != 404:
            raise ReviewError(
                f"blob fallback failed for {path}: GitHub API {exc.status}"
            ) from exc
    except ReviewError:
        raise
    except Exception as exc:  # noqa: BLE001 — любой сбой fetch: fail-closed
        raise ReviewError(
            f"blob fallback failed for {path}: {type(exc).__name__}: {exc}"
        ) from exc
    status = str(item.get("status") or "").strip()
    if status != "removed":
        raise ReviewError(
            f"no base blob for {path} (contents API 404; sha fallback is "
            f"only valid for removed files, this is {status or 'unknown'})"
        )
    # 404 по ref у removed: пробуем точный blob sha из files API (позиция в base).
    sha = item.get("sha")
    if isinstance(sha, str) and sha.strip():
        try:
            return gh.get_blob_text_by_sha(repo, path, sha.strip())
        except GitHubError as exc:
            raise ReviewError(
                f"blob fallback failed for {path}: GitHub API {exc.status}"
            ) from exc
        except ReviewError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise ReviewError(
                f"blob fallback failed for {path}: {type(exc).__name__}: {exc}"
            ) from exc
    raise ReviewError(f"blob fallback failed for {path}: blob not found in base")


def _fetch_optional_head_blob_text(
    gh: GitHub, *, repo: str, path: str, ref: str
) -> tuple[str | None, str]:
    """Контент head-blob'а для modified файла и причина недоступности.

    Возвращает ``(text, "")`` при успехе и ``(None, reason)`` при сбое:
    reason (404 / too large / network / binary) одной строкой попадает в
    info-секцию, чтобы ревьюер видел, почему head-сторона не показана.
    """
    try:
        return gh.get_blob_text(repo, path, ref), ""
    except GitHubError as exc:
        return None, f"GitHub API {exc.status}"
    except ReviewError as exc:
        return None, _one_line_reason(str(exc))
    except Exception as exc:  # noqa: BLE001 — head недоступен → info-секция
        return None, _one_line_reason(f"{type(exc).__name__}: {exc}")


def _one_line_reason(text: str, limit: int = 160) -> str:
    """Причина недоступности blob'а одной строкой (для info-секции prompt'а)."""
    return " ".join(str(text).split())[:limit]


def synthesize_missing_patch_sections(
    gh: GitHub,
    *,
    repo: str,
    base_ref: str,
    head_ref: str,
    files_raw: list[dict[str, Any]],
) -> BlobSections:
    """Синтезировать diff-секции для removed/modified файлов без patch.

    Возвращает ``BlobSections``: текст секций, полностью покрытые файлы
    (``covered``) и modified-файлы с info-секцией (``incomplete``). Пустой
    текст — синтезировать нечего (missing только added/renamed/binary-
    статусы, которые обрабатывает прежний fail-closed путь). Ошибка
    fetch/декодирования, бинарный removed/modified файл, превышение общего
    cap'а скопированного контента (``BLOB_TOTAL_MAX_CHARS``) или лимита
    modified-файлов (``BLOB_MODIFIED_MAX_FILES``) — ReviewError с именем
    файла.
    """
    sections: list[str] = []
    covered: list[str] = []
    incomplete: list[str] = []
    copied_chars = 0
    modified_count = 0
    for item in files_raw:
        if not isinstance(item, dict):
            continue
        patch = item.get("patch")
        if isinstance(patch, str) and patch.strip():
            continue
        path = str(item.get("filename") or "").strip()
        status = str(item.get("status") or "").strip()
        if status == "removed":
            base_text = _fetch_base_blob_text(
                gh, repo=repo, path=path, ref=base_ref, item=item
            )
            file_sections = _removed_file_sections(path, base_text)
            file_complete = True
        elif status == "modified":
            modified_count += 1
            if modified_count > BLOB_MODIFIED_MAX_FILES:
                raise ReviewError(
                    "blob fallback copies too many modified files "
                    f"(limit {BLOB_MODIFIED_MAX_FILES}): {path}"
                )
            base_text = _fetch_base_blob_text(
                gh, repo=repo, path=path, ref=base_ref, item=item
            )
            head_text, head_error = _fetch_optional_head_blob_text(
                gh, repo=repo, path=path, ref=head_ref
            )
            file_sections, file_complete = _modified_file_sections(
                path, base_text, head_text, head_error=head_error
            )
        else:
            continue
        copied_chars += sum(len(section) for section in file_sections)
        if copied_chars > BLOB_TOTAL_MAX_CHARS:
            raise ReviewError(
                "blob fallback copied content exceeds the total cap "
                f"({BLOB_TOTAL_MAX_CHARS} chars) at {path}"
            )
        sections.extend(file_sections)
        if file_complete:
            covered.append(path)
        else:
            incomplete.append(path)
    return BlobSections(
        text="\n".join(section for section in sections if section),
        covered=tuple(covered),
        incomplete=tuple(incomplete),
    )


def replace_covered_file_sections(
    raw_diff: str, synthesized: BlobSections
) -> str:
    """Заменить raw-секции покрытых blob-fallback'ом файлов синтезированными.

    fah-chronicle#128: files API не отдал ``patch`` для ``index.html``, но raw
    diff (``gh.get_pull_diff``) содержал огромную секцию этого файла
    (> MAX_DIFF_CHARS). Прежняя склейка ``raw_diff + "\\n" +
    synthesized.text`` оставляла исходную oversized-секцию рядом с
    корректными синтезированными батчами, и ``plan_diff_chunks(force_full)``
    падал с ReviewError «file section exceeds the hard cap» — ревью
    становилось unavailable на каждом таком PR. Здесь секции файлов из
    ``synthesized.covered`` (чей контент полностью покрыт синтезированными
    секциями) удаляются из raw-диффа и заменяются ``synthesized.text``;
    preamble и секции остальных файлов сохраняются без изменений. Секции
    файлов из ``synthesized.incomplete`` не удаляются: info-секция не
    покрывает файл, fail-closed поведение (approve запрещён) сохраняется.
    Если покрытых файлов нет, возвращается прежняя склейка
    ``raw_diff + "\\n" + synthesized.text``.
    """
    if not synthesized.text:
        return raw_diff
    covered = set(synthesized.covered)
    if not covered:
        return raw_diff + "\n" + synthesized.text
    # Удаляем raw-секции покрытых файлов (preamble и прочие секции остаются
    # в исходном порядке) и добавляем synthesized.text: там все батчи
    # покрытых файлов и info-секции incomplete-файлов. Если raw-секции
    # покрытого файла не нашлось, synthesized.text просто добавится в конец
    # (прежнее поведение).
    kept = [
        segment
        for path, segment in split_diff_files(raw_diff)
        if path not in covered
    ]
    kept.append(synthesized.text)
    return _join_segments(kept)


def _bounded_body(body: str) -> str:
    """PR body для prompt'а: обрезка по MAX_BODY_CHARS с явным маркером.

    Молчаливое усечение скрывало от ревьюера хвост тела: он реджектил
    «неоговорённые изменения», хотя обоснование было в отсечённой части
    (issue #398, reject #970/#998/#1010). Маркер делает усечение фактом,
    видимым в prompt'е; сам лимит не меняется.
    """
    text = str(body or "")
    if len(text) <= MAX_BODY_CHARS:
        return text
    return (
        text[:MAX_BODY_CHARS]
        + f"\n\n[PR body truncated: показаны первые {MAX_BODY_CHARS} "
        f"из {len(text)} символов; остаток тела не передан]"
    )


def _body_truncation_note(body: str) -> str:
    """Note о усечённом теле PR или "" (тело влезло целиком).

    Ревьюер не должен реджектить только за «изменение не описано в теле»:
    описание могло быть в отсечённой части. Остальные проверки не
    ослабляются, approve сам по себе не выдаётся.
    """
    text = str(body or "")
    if len(text) <= MAX_BODY_CHARS:
        return ""
    return (
        "---\n"
        f"ТЕЛО PR УСЕЧЕНО ДЛЯ PROMPT'А: показаны первые {MAX_BODY_CHARS} "
        f"из {len(text)} символов, хвост не передан.\n"
        "Не ставь reject только за «изменение не описано в теле»: обоснование "
        "могло быть в отсечённой части. Если без хвоста тела нельзя проверить "
        "обоснованность изменения, укажи это в reasons и запроси полное тело PR. "
        "Все остальные проверки действуют без ослабления: реальные проблемы "
        "diff'а (безопасность, корректность, тесты, минимальность) — reject."
    )


def _render_review_prompt(
    template: str, values: dict[str, str], *, body: str
) -> str:
    """render_prompt + note об усечении тела PR (если оно было усечено)."""
    prompt = render_prompt(template, values)
    note = _body_truncation_note(body)
    if note:
        prompt = _insert_prompt_note(prompt, note)
    return prompt


def build_prompt(
    template: str,
    *,
    lesson: dict[str, Any],
    diff: str,
    title: str,
    body: str,
    files: list[str] | None = None,
    diff_truncated: bool | None = None,
) -> str:
    lesson_json = json.dumps(lesson, ensure_ascii=False, indent=2)
    if len(lesson_json) > MAX_LESSON_CHARS:
        lesson_json = lesson_json[:MAX_LESSON_CHARS] + "\n... (обрезано)"
    diff_text, _truncated = _resolve_prepared_diff(diff, diff_truncated)
    values: dict[str, str] = {
        "LESSON_JSON": lesson_json,
        "DIFF": diff_text,
        "CODE_MAP": _code_map_value(diff_text),
        "PR_TITLE": str(title or "")[:MAX_TITLE_CHARS],
        "PR_BODY": _bounded_body(body),
    }
    # files=None — legacy-вызов без манифеста: {{FILES}} остаётся неизвестным
    # плейсхолдером (как в render_prompt), а не заменяется молча пустотой.
    if files is not None:
        values["FILES"] = format_files_manifest(files)
    return _render_review_prompt(template, values, body=body)


def build_kernel_prompt(
    template: str,
    *,
    issue_title: str,
    issue_body: str,
    diff: str,
    title: str,
    body: str,
    files: list[str] | None = None,
    diff_truncated: bool | None = None,
) -> str:
    issue_text = f"{issue_title}\n\n{issue_body}".strip()
    if len(issue_text) > MAX_LESSON_CHARS:
        issue_text = issue_text[:MAX_LESSON_CHARS] + "\n... (обрезано)"
    diff_text, _truncated = _resolve_prepared_diff(diff, diff_truncated)
    values: dict[str, str] = {
        "ISSUE": issue_text,
        "DIFF": diff_text,
        "CODE_MAP": _code_map_value(diff_text),
        "PR_TITLE": str(title or "")[:MAX_TITLE_CHARS],
        "PR_BODY": _bounded_body(body),
    }
    if files is not None:
        values["FILES"] = format_files_manifest(files)
    return _render_review_prompt(template, values, body=body)


def build_target_register_prompt(
    template: str,
    *,
    issue_title: str,
    issue_body: str,
    diff: str,
    title: str,
    body: str,
    alias: str,
    files: list[str] | None = None,
    diff_truncated: bool | None = None,
) -> str:
    issue_text = f"{issue_title}\n\n{issue_body}".strip()
    if len(issue_text) > MAX_LESSON_CHARS:
        issue_text = issue_text[:MAX_LESSON_CHARS] + "\n... (обрезано)"
    diff_text, _truncated = _resolve_prepared_diff(diff, diff_truncated)
    values: dict[str, str] = {
        "ISSUE": issue_text,
        "DIFF": diff_text,
        "CODE_MAP": _code_map_value(diff_text),
        "PR_TITLE": str(title or "")[:MAX_TITLE_CHARS],
        "PR_BODY": _bounded_body(body),
        "ALIAS": alias,
    }
    if files is not None:
        values["FILES"] = format_files_manifest(files)
    return _render_review_prompt(template, values, body=body)


def build_manual_channel_prompt(
    template: str,
    *,
    channel_id: str,
    issue_title: str,
    issue_body: str,
    issue_repo: str,
    issue_number: int,
    head_sha: str,
    files: list[str],
    diff: str,
    title: str,
    body: str,
    diff_truncated: bool | None = None,
) -> str:
    """Собрать prompt manual-channel с явно ограниченным контекстом.

    Если issue не передан, ``{{ISSUE}}`` явно сообщает ревьюеру, что
    догадываться о задаче нельзя и единственный источник контекста — PR.
    """
    issue_text = ""
    if issue_number and issue_repo:
        issue_text = f"{issue_repo}#{issue_number}\n\n{issue_title}\n\n{issue_body}".strip()
    else:
        issue_text = (
            "Issue-контекст не передан. Используй только заголовок и тело PR; "
            "не восстанавливай отсутствующую задачу по догадкам."
        )
    if len(issue_text) > MAX_LESSON_CHARS:
        issue_text = issue_text[:MAX_LESSON_CHARS] + "\n... (обрезано)"
    diff_text, _truncated = _resolve_prepared_diff(diff, diff_truncated)
    files_text = format_files_manifest(files)
    return _render_review_prompt(
        template,
        {
            "CHANNEL_ID": str(channel_id or "")[:64],
            "HEAD_SHA": str(head_sha or ""),
            "FILES": files_text,
            "ISSUE": issue_text,
            "DIFF": diff_text,
            "CODE_MAP": _code_map_value(diff_text),
            "PR_TITLE": str(title or "")[:MAX_TITLE_CHARS],
            "PR_BODY": _bounded_body(body),
        },
        body=body,
    )


_NVIDIA_STATUS_RE = re.compile(r"NVIDIA API\s+(\d{3})\b")
_HTTP_STATUS_RE = re.compile(
    r"\b(?:HTTP|status(?:\s+code)?)\b[^\d]{0,16}?(\d{3})\b", re.IGNORECASE
)


def _llm_error_diagnostic(
    exc: BaseException, _depth: int = 0
) -> tuple[int | None, str, bool]:
    """Классифицировать ошибку вызова модели: (status, kind, retryable).

    Retryable (один повтор ТОЙ ЖЕ модели) — только transient-шум upstream:
    HTTP 5xx и read timeout. 4xx, парсинг вердикта и прочие ошибки слепо
    не ретраятся (для них работает прежний переход к следующей модели).

    Статус достаётся из ``.status``/``.code`` (NvidiaHTTPError, HTTPError,
    фейки в тестах) либо из сообщения вида ``NVIDIA API 504: …`` /
    ``HTTP 503``. Timeout — из типа исключения (TimeoutError/socket.timeout,
    в т.ч. ``URLError.reason``) или из подстрок timed out/read timeout.
    """
    status: int | None = None
    for attr in ("status", "code"):
        value = getattr(exc, attr, None)
        if isinstance(value, int) and not isinstance(value, bool) and 100 <= value <= 599:
            status = value
            break
    if isinstance(exc, ReviewError) and str(exc).startswith(
        "NVIDIA API stream interrupted"
    ):
        # Обрыв SSE-потока (reset/IncompleteRead/...) проверяем ДО числовых
        # эвристик: в тексте вроде «IncompleteRead(400 bytes read)» есть
        # цифры, которые иначе классифицировались бы как http_4xx без retry.
        # Это транзиентный сетевой шум, как 5xx/read timeout: один повтор
        # той же модели в бюджете.
        return None, "stream_interrupted", True
    if isinstance(exc, NvidiaNonStreamResponseError):
        # Не-стримовый ответ маршрута — ЯВНАЯ fail-closed ошибка (канон
        # T43/UVA-13): без тихого переключения на non-stream контент и
        # без перебора моделей/потоков (нарушение контракта маршрута, не
        # модели).
        return None, "non_stream_response", False
    reason = getattr(exc, "reason", None)
    if (
        status is None
        and _depth < 3
        and isinstance(reason, BaseException)
        and reason is not exc
    ):
        nested_status, _nested_kind, _nested_retry = _llm_error_diagnostic(
            reason, _depth + 1
        )
        if nested_status is not None:
            status = nested_status
    if status is None:
        text = str(exc)
        match = _NVIDIA_STATUS_RE.search(text) or _HTTP_STATUS_RE.search(text)
        if match is None:
            lowered = text.lower()
            if any(
                hint in lowered
                for hint in ("http", "nvidia", "gateway", "upstream", "status")
            ):
                generic = re.search(r"\b([45]\d\d)\b", text)
                if generic:
                    match = generic
        if match is not None:
            try:
                parsed_status = int(match.group(1))
            except (TypeError, ValueError):
                parsed_status = None
            # Текстовые числа вне 4xx/5xx (напр. «timeout after 600») —
            # не HTTP-статус: не перекрываем ими timeout-диагностику ниже.
            if parsed_status is not None and 400 <= parsed_status <= 599:
                status = parsed_status
    if status is not None:
        if 500 <= status <= 599:
            return status, "http_5xx", True
        if status == 429:
            # Канон T43/UVA-13: 429 — provider-проблема, триггер failover
            # (следующая модель/поток), без слепого повтора той же модели.
            return status, "http_429", False
        if status == 401:
            # 401 — невалидный ключ маршрута, а не проблема модели/потока:
            # все потоки ходят с ОДНИМ общим REVIEW_API_KEY. Явный kind +
            # fail-closed без перебора (см. attempt loop).
            return status, "http_auth", False
        if 400 <= status <= 499:
            return status, "http_4xx", False
        return status, "http_status", False
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return None, "timeout", True
    if isinstance(reason, (TimeoutError, socket.timeout)):
        return None, "timeout", True
    combined = f"{exc} {reason or ''}".lower()
    if "timed out" in combined or "read timeout" in combined or "timeout" in combined:
        return None, "timeout", True
    return None, "error", False


def _sanitized_error(exc: BaseException, status: int | None, kind: str) -> str:
    """Диагностика ошибки без тела ответа/prompt/секретов: только тип+код."""
    if status is not None:
        return f"{type(exc).__name__} status={status} kind={kind}"
    return f"{type(exc).__name__} kind={kind}"


# Секрет-подобные фрагменты, которые могли попасть в текст исключения из
# upstream-ответа/URL/заголовков: вырезаются ДО обрезки до лимита.
_BEARER_RE = re.compile(r"(?i)\b(bearer)\s+[^\s,;\"']+")
_SECRET_PREFIX_RES = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{4,}"),
    re.compile(r"\bnvapi-[A-Za-z0-9_-]{4,}"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{8,}"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{8,}"),
)
# Длинный непрерывный токен (base64/hex/ключ) без пробелов: даже без
# известного префикса это не должно уехать в artifact.
_LONG_TOKEN_RE = re.compile(r"[A-Za-z0-9_+/=-]{32,}")


def _error_detail_enabled() -> bool:
    """Env-гейт artifact-диагностики: только явное истинное значение."""
    return os.environ.get(ERROR_DETAIL_ENV, "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _redact_error_text(text: object, *, secrets: Iterable[str] = ()) -> str:
    """Текст исключения для artifact: redaction, одна строка, ≤ лимита.

    Порядок: точные значения известных секретов → Bearer-заголовок →
    известные префиксы ключей → длинные токены → control-символы/пробелы.
    Только после redaction текст обрезается до ``ERROR_DETAIL_MAX_CHARS``,
    иначе обрезка могла бы разрезать ключ на «безопасный» хвост.
    """
    out = str(text or "")
    for secret in secrets:
        value = str(secret or "")
        if len(value) >= 8:
            out = out.replace(value, "[REDACTED]")
    out = _BEARER_RE.sub(r"\1 [REDACTED]", out)
    for pattern in _SECRET_PREFIX_RES:
        out = pattern.sub("[REDACTED]", out)
    out = _LONG_TOKEN_RE.sub("[REDACTED]", out)
    out = re.sub(r"[\x00-\x1f\x7f]+", " ", out)
    out = re.sub(r"\s+", " ", out).strip()
    if len(out) > ERROR_DETAIL_MAX_CHARS:
        out = out[: ERROR_DETAIL_MAX_CHARS - 1] + "…"
    return out


def _annotate_finish_reason(
    exc: BaseException, finish_reason: str
) -> BaseException:
    """Приложить ``finish_reason`` к исключению для artifact-диагностики.

    Атрибут читается в ``_run_review_unit``; текст ошибки не меняется, так
    что поведение/сообщения прежние. Непустое значение ставится всегда,
    даже для TimeoutError: обрыв ПОСЛЕ финального чанка важно отличить от
    обрыва без единого финального чанка.
    """
    if finish_reason:
        try:
            exc.finish_reason = finish_reason  # type: ignore[attr-defined]
        except (AttributeError, TypeError):
            pass
    return exc


def _finish_reason_of(exc: BaseException) -> str:
    value = getattr(exc, "finish_reason", "")
    return value[:64] if isinstance(value, str) and value else ""


def _iter_sse_events(resp: Any) -> Iterable[dict[str, Any]]:
    """Разобрать SSE-поток NVIDIA в события ``{"event": name, "data": dict}``.

    ``resp`` — ответ с ``readline() -> bytes`` (urllib/http.client); EOF =
    ``b""``. Контракт потока: CRLF/LF, пустая строка = граница события,
    строки-комментарии (``:`` keep-alive) и поля ``id:/retry:`` игнорируются
    по содержимому, но считаются SSE-полями, несколько ``data:`` строк одного
    события склеиваются через ``\\n``, ``[DONE]`` (после strip) завершает
    поток, пустой ``data:`` игнорируется. Не-JSON payload или не-объект →
    ReviewError.
    """
    data_lines: list[str] = []
    data_bytes = 0
    event_name = "message"
    saw_sse_field = False
    first_line_checked = False
    non_sse_lines: list[str] = []
    non_sse_bytes = 0

    def flush() -> dict[str, Any] | None:
        nonlocal data_lines, data_bytes, event_name
        if not data_lines:
            event_name = "message"
            return None
        payload = "\n".join(data_lines)
        data_lines = []
        data_bytes = 0
        name = event_name or "message"
        event_name = "message"
        try:
            data = json.loads(payload)
        except (ValueError, RecursionError) as exc:
            raise ReviewError(f"NVIDIA SSE: invalid event payload: {exc}") from exc
        if not isinstance(data, dict):
            raise ReviewError("NVIDIA SSE: event payload is not an object")
        return {"event": name, "data": data}

    while True:
        raw = _readline_bounded(resp, SSE_MAX_LINE_BYTES)
        if not raw:
            if non_sse_lines:
                # Тело не размечено как SSE: сервер вернул обычный JSON,
                # проигнорировав stream=true. Строки копились до парса:
                # компактный и pretty-printed JSON распознаются одинаково.
                try:
                    parsed = json.loads("\n".join(non_sse_lines))
                except (ValueError, RecursionError):
                    parsed = None
                if isinstance(parsed, (dict, list)):
                    raise NvidiaNonStreamResponseError(
                        "non-SSE response: expected text/event-stream, got JSON"
                    )
            # Последнее событие без завершающей пустой строки всё равно
            # диспатчится.
            event = flush()
            if event is not None:
                yield event
            return
        line = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
        line = line.rstrip("\r\n")
        if not line.strip():
            event = flush()
            if event is not None:
                yield event
            continue
        if line.startswith(":"):
            # keep-alive комментарий: не событие, но SSE-поле.
            saw_sse_field = True
            non_sse_lines = []
            continue
        field, _, value = line.partition(":")
        if value.startswith(" "):
            value = value[1:]
        if field in ("data", "event", "id", "retry"):
            saw_sse_field = True
            non_sse_lines = []
            non_sse_bytes = 0
        elif not saw_sse_field:
            # Возможный обычный JSON-ответ: копим строки до парса, но только
            # если первая непустая строка начинается с объекта/массива.
            if not first_line_checked:
                first_line_checked = True
                if line.strip().startswith(("{", "[")):
                    non_sse_bytes += len(line)
                    if non_sse_bytes > SSE_MAX_EVENT_BYTES:
                        raise ReviewError(
                            f"NVIDIA SSE: non-SSE response exceeds {SSE_MAX_EVENT_BYTES} bytes"
                        )
                    non_sse_lines.append(line)
            elif non_sse_lines:
                non_sse_bytes += len(line)
                if non_sse_bytes > SSE_MAX_EVENT_BYTES:
                    raise ReviewError(
                        f"NVIDIA SSE: non-SSE response exceeds {SSE_MAX_EVENT_BYTES} bytes"
                    )
                non_sse_lines.append(line)
            continue
        if field == "data":
            if not value.strip():
                # Пустой data: игнорировать (не пустое событие).
                continue
            if value.strip() == "[DONE]":
                # Штатный терминатор потока: pending-событие отдаётся до
                # остановки. Если finish_reason так и не пришёл,
                # _stream_completion остаётся fail-closed.
                event = flush()
                if event is not None:
                    yield event
                return
            data_bytes += len(value)
            if data_bytes > SSE_MAX_EVENT_BYTES:
                raise ReviewError(
                    f"NVIDIA SSE: event payload exceeds {SSE_MAX_EVENT_BYTES} bytes"
                )
            data_lines.append(value)
        elif field == "event":
            event_name = value.strip() or "message"
        # id/retry игнорируются по содержимому.


def _stream_completion(
    resp: Any,
    deadline: float,
    clock: Callable[[], float] = time.monotonic,
) -> tuple[str, str, bool]:
    """Аккумулировать SSE-дельты: (content, finish_reason, reasoning_seen).

    Event ``error`` (или данные с ``error``) с числовым code →
    NvidiaHTTPError(code), без code → ReviewError. Бюджет проверяется в
    начале и после каждого события: ``clock() >= deadline`` → TimeoutError,
    частичный ответ не возвращается. Момент ровно на deadline уже истёк.

    Deadline не прерывает блокирующий ``readline`` — его ограничивает
    socket timeout, переданный в urlopen.

    Premature EOF fail-closed: если ни один чанк не дал finish_reason,
    накопленный content НЕ возвращается. ``[DONE]`` без finish_reason
    имеет ту же семантику (терминатор без завершения ответа = обрыв).
    """
    parts: list[str] = []
    total_content_chars = 0
    finish_reason = ""
    reasoning_seen = False
    if clock() >= deadline:
        raise _annotate_finish_reason(
            TimeoutError("NVIDIA stream deadline exceeded"), finish_reason
        )

    def _events() -> Iterable[dict[str, Any]]:
        # H1: последний известный finish_reason не теряется, если поток
        # оборвался (readline: IncompleteRead/reset) или payload невалиден
        # ПОСЛЕ финального чанка: исключение аннотируется на выходе из
        # итератора, а finish_reason читается из объемлющего scope.
        try:
            yield from _iter_sse_events(resp)
        except Exception as exc:
            _annotate_finish_reason(exc, finish_reason)
            raise

    for event in _events():
        name = str(event.get("event") or "message")
        data = event.get("data")
        if not isinstance(data, dict):
            data = {}
        error = data.get("error")
        if name == "error" or error:
            code: Any = None
            message: Any = None
            if isinstance(error, dict):
                payload_type = "dict"
                code = error.get("code")
                message = error.get("message")
            elif isinstance(error, str):
                payload_type = "str"
                message = error
            else:
                payload_type = type(error).__name__
            if code is None:
                code = data.get("code")
            if message is None:
                message = data.get("message")
            message_text = str(message) if message is not None else ""
            if isinstance(code, int) and not isinstance(code, bool):
                raise _annotate_finish_reason(
                    NvidiaHTTPError(code, message_text), finish_reason
                )
            if isinstance(code, str):
                code_text = code.strip()
                # upstream иногда отдаёт code строкой ("504"): не терять
                # http_5xx-классификацию и retry. Только ASCII-цифры и
                # разумная длина: юникод-цифры ("²") и строки >4300 цифр
                # не должны ронять int() сырым ValueError.
                if (
                    code_text
                    and code_text.isascii()
                    and code_text.isdigit()
                    and len(code_text) <= 18
                ):
                    raise _annotate_finish_reason(
                        NvidiaHTTPError(int(code_text), message_text),
                        finish_reason,
                    )
            raise _annotate_finish_reason(
                ReviewError(
                    f"NVIDIA stream error: {payload_type}: {message_text[:200]}"
                ),
                finish_reason,
            )
        choices = data.get("choices")
        if choices:
            try:
                choice = choices[0]
            except (IndexError, KeyError, TypeError) as exc:
                raise ReviewError("NVIDIA SSE: invalid choices payload") from exc
            if not isinstance(choice, dict):
                raise ReviewError("NVIDIA SSE: choices[0] is not an object")
            delta = choice.get("delta")
            if isinstance(delta, dict):
                piece = delta.get("content")
                if isinstance(piece, str):
                    total_content_chars += len(piece)
                    if total_content_chars > SSE_MAX_CONTENT_CHARS:
                        raise _annotate_finish_reason(
                            ReviewError(
                                f"NVIDIA stream: response exceeds {SSE_MAX_CONTENT_CHARS} chars"
                            ),
                            finish_reason,
                        )
                    parts.append(piece)
                # NVIDIA: reasoning_content; SubQ: delta.reasoning
                # (docs.subq.ai: reasoning приходит отдельно от content).
                if delta.get("reasoning_content") or delta.get("reasoning"):
                    reasoning_seen = True
            finish = choice.get("finish_reason")
            if isinstance(finish, str) and finish:
                finish_reason = finish
        # Пустые usage/keep-alive чанки тоже проверяются: дедлайн не должен
        # обходиться через continue.
        if clock() >= deadline:
            raise _annotate_finish_reason(
                TimeoutError("NVIDIA stream deadline exceeded"), finish_reason
            )
    if not finish_reason:
        raise _annotate_finish_reason(
            ReviewError("NVIDIA stream ended before completion"), finish_reason
        )
    return "".join(parts).strip(), finish_reason, reasoning_seen


def _freellmapi_url() -> str:
    """Base URL FreeLLMAPI: env HARNESS_FREELLMAPI_BASE_URL или документированный default.

    Возвращается endpoint без хвостового ``/``; сам URL не секрет, ключ
    сюда не попадает. Мусор в env -- ReviewError (fail-closed), а не
    тихая подстановка другого адреса.
    """
    raw = os.environ.get(FREELLMAPI_URL_ENV, "").strip()
    base = (raw or FREELLMAPI_URL_DEFAULT).rstrip("/")
    if not base.startswith(("http://", "https://")) or len(base) < len("http://x"):
        raise ReviewError(
            f"{FREELLMAPI_URL_ENV}: expected http(s)://host[:port][/path], "
            f"got {base!r}"
        )
    return base


def call_nvidia(
    api_key: str,
    *,
    prompt: str,
    model: str = DEFAULT_MODEL,
    timeout: int = LLM_TIMEOUT,
    clock: Callable[[], float] | None = None,
) -> str:
    """Один вызов NVIDIA chat-completions; возвращает текст ответа.

    ``clock`` инжектируется тестами (дефолт ``time.monotonic``):
    ``deadline = clock() + timeout`` проверяется между SSE-событиями.
    Deadline не прерывает блокирующий readline — его ограничивает socket
    timeout, переданный в urlopen.
    """
    is_subq = model.startswith(SUBQ_MODEL_PREFIX)
    is_freellmapi = model.startswith(FREELLMAPI_MODEL_PREFIX)
    # Живые имена SubQ-семейства (base + _2..16) из явного allowlist env:
    # нужны и маршруту SubQ, и guard'у NVIDIA (чужой ключ не подставляется).
    subq_family = review_streams.discover_key_envs(
        os.environ, "SUBQ_API_KEY", start_index=2
    )
    subq_values = {
        str(os.environ.get(name) or "").strip() for name in subq_family
    }
    if is_subq:
        # SubQ: explicit reviewer key приоритетен, если это ключ SubQ-
        # семейства; иначе первый живой ключ семейства (base -> _2..16).
        # api_key параметра для SubQ не используется, если он чужой
        # (NVIDIA): ключ одного провайдера не уходит на endpoint другого.
        if not (str(api_key or "").strip() and str(api_key).strip() in subq_values):
            if subq_family:
                api_key = str(os.environ.get(subq_family[0]) or "")
            else:
                raise ReviewError("SUBQ_API_KEY is not set")
        upstream_model = model[len(SUBQ_MODEL_PREFIX):]
        url = SUBQ_URL
    elif is_freellmapi:
        if not api_key:
            raise ReviewError("FREELLMAPI_KEY is not set")
        if str(api_key).strip() in subq_values:
            # Fail-closed: SubQ-секрет не отправляется на чужой endpoint.
            raise ReviewError(
                "FREELLMAPI_KEY is a SubQ key; refusing to send it to the "
                "FreeLLMAPI endpoint (cross-provider key substitution is "
                "forbidden)"
            )
        upstream_model = model[len(FREELLMAPI_MODEL_PREFIX):]
        url = f"{_freellmapi_url()}/chat/completions"
    else:
        if not api_key:
            raise ReviewError("REVIEW_API_KEY is not set")
        if str(api_key).strip() in subq_values:
            # Fail-closed: SubQ-секрет не отправляется на NVIDIA-endpoint.
            raise ReviewError(
                "REVIEW_API_KEY is a SubQ key; refusing to send it to the "
                "NVIDIA endpoint (cross-provider key substitution is forbidden)"
            )
        upstream_model = model
        url = NVIDIA_URL
    if clock is not None and not callable(clock):
        raise ReviewError(f"invalid nvidia clock {clock!r}: expected a callable")
    clock_fn: Callable[[], float] = clock if clock is not None else time.monotonic
    if is_subq:
        # SubQ Chat Completions (docs.subq.ai): temperature обязан быть 1
        # или отсутствовать (0 → 400 unsupported_value); max_tokens опущен
        # — reasoning и ответ делят один бюджет, при капе content может
        # остаться null при finish_reason=length (рекомендация вендора:
        # >16000 или опустить); reasoning_effort=max — канон владельца
        # (каждый Savant-запуск только на максимальном варианте).
        payload = {
            "model": upstream_model,
            "messages": [{"role": "user", "content": prompt}],
            "reasoning_effort": "max",
            "stream": True,
        }
    else:
        payload = {
            "model": upstream_model,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0,
            # Reasoning-модели (kimi/minimax) расходуют токены на размышление:
            # при 2048 финальный ответ остаётся пустым (живой факт 2026-12-08,
            # verdict "unavailable: NVIDIA API returned an empty answer" на обеих
            # моделях). В run_chain для тех же моделей max_tokens=16384.
            # 2026-12-11 (kernel PR#59): и 8192 мало — finish_reason=length при
            # живом reasoning_content, поэтому держим тот же лимит, что run_chain.
            "max_tokens": 16384,
            # Streaming: серверный gateway отдаёт 504 ровно на ~302 с ожидания
            # полного ответа, но держит поток живым (факт 2026-12-16: 21/43
            # вызовов). С потоком мы получаем токены до gateway-deadline.
            "stream": True,
        }
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
            "User-Agent": USER_AGENT,
        },
        method="POST",
    )
    try:
        deadline = clock_fn() + timeout
        with _urlopen(req, timeout=timeout) as resp:
            # Парсер и аккумулятор живут внутри этого try: обрыв потока и
            # ошибки транспорта маппятся ниже, а не всплывают сырыми.
            content, finish_reason, reasoning_seen = _stream_completion(
                resp, deadline, clock_fn
            )
    except urllib.error.HTTPError as exc:
        body = _read_bounded_bytes(
            exc,
            ERROR_BODY_MAX_BYTES,
            label="NVIDIA error body",
            raise_on_limit=False,
        ).decode("utf-8", "replace")
        raise NvidiaHTTPError(exc.code, body) from exc
    except (TimeoutError, socket.timeout) as exc:
        raise _annotate_finish_reason(
            ReviewError(f"NVIDIA API unavailable: timed out: {exc}"),
            _finish_reason_of(exc),
        ) from exc
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, (TimeoutError, socket.timeout)):
            raise _annotate_finish_reason(
                ReviewError(f"NVIDIA API unavailable: timed out: {exc.reason}"),
                _finish_reason_of(exc),
            ) from exc
        if isinstance(exc.reason, (http.client.HTTPException, ConnectionResetError)):
            # Обрыв на этапе urlopen/getresponse (urllib заворачивает его в
            # URLError.reason): та же retryable-классификация, что mid-stream.
            raise _annotate_finish_reason(
                ReviewError(
                    "NVIDIA API stream interrupted: "
                    f"{type(exc.reason).__name__}: {exc.reason}"
                ),
                _finish_reason_of(exc),
            ) from exc
        raise _annotate_finish_reason(
            ReviewError(f"NVIDIA API unavailable: {exc.reason}"),
            _finish_reason_of(exc),
        ) from exc
    except (ValueError, RecursionError) as exc:
        # ValueError покрывает JSONDecodeError и int-лимит (огромное число),
        # RecursionError — глубокую вложенность: доменная ошибка, не traceback.
        raise _annotate_finish_reason(
            ReviewError(f"NVIDIA API returned invalid JSON: {exc}"),
            _finish_reason_of(exc),
        ) from exc
    except (http.client.HTTPException, ConnectionResetError) as exc:
        # IncompleteRead/RemoteDisconnected и прочие обрывы потока: ReviewError
        # с префиксом, который _llm_error_diagnostic считает retryable
        # (stream_interrupted) — один повтор той же модели. H1: finish_reason,
        # полученный до обрыва, переносится в новое исключение.
        raise _annotate_finish_reason(
            ReviewError(
                f"NVIDIA API stream interrupted: {type(exc).__name__}: {exc}"
            ),
            _finish_reason_of(exc),
        ) from exc
    content = content.strip()
    if not content:
        if finish_reason == "length" or reasoning_seen:
            raise _annotate_finish_reason(
                ReviewError(
                    "NVIDIA API: модель не выдала финальный ответ "
                    f"(finish_reason={finish_reason or 'unknown'}, есть reasoning_content) — "
                    "увеличьте max_tokens или используйте модель без длинного рассуждения"
                ),
                finish_reason,
            )
        raise _annotate_finish_reason(
            ReviewError("NVIDIA API returned an empty answer"), finish_reason
        )
    answer = Completion(content)
    answer.finish_reason = finish_reason
    return answer


# Имя модели NVIDIA-маршрута: сегменты [A-Za-z0-9][A-Za-z0-9._-]* через "/".
# Один сегмент тоже допустим (короткие алиасы/фейки в тестах); пробелы,
# кавычки, shell-метасимволы, пустые сегменты и ".." — мусор, fail-closed.
_MODEL_NAME_RE = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9._-]*(?:/[A-Za-z0-9][A-Za-z0-9._-]*)*$"
)
_MAX_MODEL_NAME_CHARS = 128
_MAX_BUDGET_SECONDS = 86_400
_MAX_LLM_TIMEOUT_SECONDS = 86_400
_MAX_ATTEMPTS_CAP = 20
_MAX_PUBLISH_RESERVE_SECONDS = 86_400


@dataclass(frozen=True)
class ReviewLLMConfig:
    """Настройки цепочки LLM-ревьюера после env/явного разбора."""

    fallback_models: tuple[str, ...]
    max_attempts: int
    budget_seconds: int
    llm_timeout: int
    publish_reserve_seconds: int
    # Таймаут preflight-пробы на кандидата; 0 — preflight отключён.
    preflight_timeout: int = 0
    chunk_threshold_chars: int = CHUNK_THRESHOLD_CHARS
    chunk_max_chars: int = CHUNK_MAX_CHARS
    max_chunks: int = MAX_CHUNKS


def _validate_model_name(name: object, *, field: str) -> str:
    if not isinstance(name, str):
        raise ReviewError(f"invalid {field} {name!r}: model name must be a string")
    text = name.strip()
    if (
        not text
        or len(text) > _MAX_MODEL_NAME_CHARS
        or ".." in text
        or not _MODEL_NAME_RE.fullmatch(text)
        or any(part.endswith(".") for part in text.split("/"))
    ):
        raise ReviewError(
            f"invalid {field} {name!r}: expected a model id like "
            "'provider/model' (letters/digits/._- segments separated by '/')"
        )
    return text


def _dedupe_models(candidates: Iterable[object], *, field: str) -> list[str]:
    ordered: list[str] = []
    for candidate in candidates:
        name = _validate_model_name(candidate, field=field)
        if name not in ordered:
            ordered.append(name)
    return ordered


def parse_fallback_models(raw: str | None) -> list[str]:
    """Разобрать comma-list fallback-моделей (env ``REVIEW_FALLBACK_MODELS``).

    ``None`` (переменная не задана) → default-цепочка ``FALLBACK_MODELS``.
    Заданное значение триммится и дедуплицируется с сохранением порядка;
    пустые записи (``"a,,b"``, висячие запятые, пустая строка), пробелы
    внутри имени и прочие невалидные id — мусор: ``ReviewError``,
    fail-closed, а не молчаливое расширение/урезание цепочки.
    """
    if raw is None:
        return list(FALLBACK_MODELS)
    if not isinstance(raw, str):
        raise ReviewError(
            f"invalid REVIEW_FALLBACK_MODELS {raw!r}: expected a comma-separated string"
        )
    if not raw.strip():
        raise ReviewError(
            "REVIEW_FALLBACK_MODELS is empty; unset it to use the default fallback chain"
        )
    parts = raw.split(",")
    if any(not part.strip() for part in parts):
        raise ReviewError(
            f"REVIEW_FALLBACK_MODELS contains an empty entry: {raw!r}"
        )
    return _dedupe_models(parts, field="REVIEW_FALLBACK_MODELS entry")


def _coerce_fallback_models(
    value: str | Iterable[str] | None,
    *,
    env_value: object,
) -> tuple[str, ...]:
    """Явный fallback (str comma-list или iterable) либо env/default."""
    if value is None:
        # parse_fallback_models сам решает: None → default, мусор → ReviewError.
        return tuple(parse_fallback_models(env_value))  # type: ignore[arg-type]
    if isinstance(value, str):
        return tuple(parse_fallback_models(value))
    if isinstance(value, Iterable) and not isinstance(value, (bytes, bytearray)):
        # Программно переданный пустой iterable = явное «без фолбэков».
        return tuple(_dedupe_models(list(value), field="fallback model"))
    raise ReviewError(
        f"invalid fallback models {value!r}: "
        "expected a comma-separated string or iterable"
    )


def _validate_int_value(
    value: object, *, name: str, minimum: int, maximum: int
) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ReviewError(f"invalid {name} {value!r}: expected an integer")
    if not minimum <= value <= maximum:
        raise ReviewError(
            f"invalid {name} {value!r}: expected an integer in [{minimum}, {maximum}]"
        )
    return value


def _parse_int_env(
    raw: object, *, name: str, default: int, minimum: int, maximum: int
) -> int:
    """Строгий разбор env-целого: только десятичные цифры после trim."""
    if raw is None:
        return default
    if isinstance(raw, int) and not isinstance(raw, bool):
        return _validate_int_value(raw, name=name, minimum=minimum, maximum=maximum)
    if not isinstance(raw, str):
        raise ReviewError(f"invalid {name} {raw!r}: expected an integer string")
    text = raw.strip()
    if not re.fullmatch(r"[0-9]+", text):
        raise ReviewError(f"invalid {name} {raw!r}: expected a non-negative integer")
    return _validate_int_value(
        int(text), name=name, minimum=minimum, maximum=maximum
    )


def _resolve_int(
    explicit: int | None,
    env_value: object,
    *,
    name: str,
    default: int,
    minimum: int,
    maximum: int,
) -> int:
    if explicit is not None:
        return _validate_int_value(
            explicit, name=name, minimum=minimum, maximum=maximum
        )
    return _parse_int_env(
        env_value, name=name, default=default, minimum=minimum, maximum=maximum
    )


def review_config_from_env(
    env: Mapping[str, Any] | None = None,
    *,
    fallback_models: str | Iterable[str] | None = None,
    max_attempts: int | None = None,
    budget_seconds: int | None = None,
    llm_timeout: int | None = None,
    publish_reserve_seconds: int | None = None,
    preflight_timeout: int | None = None,
    chunk_threshold_chars: int | None = None,
    chunk_max_chars: int | None = None,
    max_chunks: int | None = None,
) -> ReviewLLMConfig:
    """Собрать конфигурацию цепочки: явный аргумент > env > default.

    Env: ``REVIEW_FALLBACK_MODELS`` (default Nemotron), ``REVIEW_MAX_ATTEMPTS``
    (default 2), ``REVIEW_BUDGET_SECONDS`` (default 1500 — бюджет от начала
    review), ``REVIEW_LLM_TIMEOUT`` (default 600 на попытку),
    ``REVIEW_PUBLISH_RESERVE_SECONDS`` (default 60; алиас
    ``REVIEW_PUBLISH_RESERVE``), ``REVIEW_PREFLIGHT_TIMEOUT`` (default 0 --
    preflight выключен; короткая проба кандидатов перед циклом попыток,
    workflow включает 10), ``REVIEW_CHUNK_THRESHOLD_CHARS`` /
    ``REVIEW_CHUNK_MAX_CHARS`` / ``REVIEW_MAX_CHUNKS`` (порог и лимиты
    чанкинга diff). Любой мусор — ``ReviewError``.
    """
    source: Mapping[str, Any] = os.environ if env is None else env
    reserve_raw: object = source.get("REVIEW_PUBLISH_RESERVE_SECONDS")
    if reserve_raw is None:
        reserve_raw = source.get("REVIEW_PUBLISH_RESERVE")
    return ReviewLLMConfig(
        fallback_models=_coerce_fallback_models(
            fallback_models, env_value=source.get("REVIEW_FALLBACK_MODELS")
        ),
        max_attempts=_resolve_int(
            max_attempts,
            source.get("REVIEW_MAX_ATTEMPTS"),
            name="REVIEW_MAX_ATTEMPTS",
            default=DEFAULT_MAX_ATTEMPTS,
            minimum=1,
            maximum=_MAX_ATTEMPTS_CAP,
        ),
        budget_seconds=_resolve_int(
            budget_seconds,
            source.get("REVIEW_BUDGET_SECONDS"),
            name="REVIEW_BUDGET_SECONDS",
            default=DEFAULT_BUDGET_SECONDS,
            minimum=0,
            maximum=_MAX_BUDGET_SECONDS,
        ),
        llm_timeout=_resolve_int(
            llm_timeout,
            source.get("REVIEW_LLM_TIMEOUT"),
            name="REVIEW_LLM_TIMEOUT",
            default=LLM_TIMEOUT,
            minimum=1,
            maximum=_MAX_LLM_TIMEOUT_SECONDS,
        ),
        publish_reserve_seconds=_resolve_int(
            publish_reserve_seconds,
            reserve_raw,
            name="REVIEW_PUBLISH_RESERVE_SECONDS",
            default=PUBLISH_RESERVE_SECONDS,
            minimum=0,
            maximum=_MAX_PUBLISH_RESERVE_SECONDS,
        ),
        preflight_timeout=_resolve_int(
            preflight_timeout,
            source.get("REVIEW_PREFLIGHT_TIMEOUT"),
            name="REVIEW_PREFLIGHT_TIMEOUT",
            default=0,
            minimum=0,
            maximum=LLM_TIMEOUT,
        ),
        chunk_threshold_chars=_resolve_int(
            chunk_threshold_chars,
            source.get("REVIEW_CHUNK_THRESHOLD_CHARS"),
            name="REVIEW_CHUNK_THRESHOLD_CHARS",
            default=CHUNK_THRESHOLD_CHARS,
            minimum=0,
            maximum=_MAX_CHUNK_THRESHOLD,
        ),
        chunk_max_chars=_resolve_int(
            chunk_max_chars,
            source.get("REVIEW_CHUNK_MAX_CHARS"),
            name="REVIEW_CHUNK_MAX_CHARS",
            default=CHUNK_MAX_CHARS,
            minimum=1,
            maximum=_MAX_CHUNK_CHARS,
        ),
        max_chunks=_resolve_int(
            max_chunks,
            source.get("REVIEW_MAX_CHUNKS"),
            name="REVIEW_MAX_CHUNKS",
            default=MAX_CHUNKS,
            minimum=1,
            maximum=_MAX_CHUNKS_CAP,
        ),
    )


def reviewer_models(
    primary: str,
    fallback_models: str | Iterable[str] | None = None,
) -> list[str]:
    """Упорядоченный список моделей ревьюера: primary, затем fallback.

    Без явного ``fallback_models`` fallback берётся из
    ``REVIEW_FALLBACK_MODELS`` (default — ``FALLBACK_MODELS``, Nemotron).
    Дубликаты убираются (если primary уже равен fallback'у, цепочка короче),
    порядок = приоритет: первая доступная модель, давшая разборчивый
    вердикт, побеждает. Невалидные имена — ``ReviewError`` (fail-closed).
    """
    if fallback_models is None:
        fallbacks: list[str] = parse_fallback_models(
            os.environ.get("REVIEW_FALLBACK_MODELS")
        )
    elif isinstance(fallback_models, str):
        fallbacks = parse_fallback_models(fallback_models)
    elif isinstance(fallback_models, Iterable) and not isinstance(
        fallback_models, (bytes, bytearray)
    ):
        fallbacks = _dedupe_models(list(fallback_models), field="fallback model")
    else:
        raise ReviewError(
            f"invalid fallback models {fallback_models!r}: expected a comma-separated string or iterable"
        )
    primary_text = str(primary or "").strip()
    candidates: list[object] = ([primary_text] if primary_text else []) + list(
        fallbacks
    )
    return _dedupe_models(candidates, field="reviewer model")


# Потоки ревью: cap числа потоков в цепочке failover (primary + fallback'и).
# Env ``REVIEW_MAX_STREAMS``; мусор — ReviewError (fail-closed), не default.
# Без env цепочка покрывает ВСЕ объявленные потоки (число потоков
# декларативно; резервный поток в конце не теряется), но не больше cap.
_MAX_STREAMS_CAP = 10


def _resolve_attempt_chain(
    *,
    model: str,
    cfg: ReviewLLMConfig,
    stream: str | int | None,
    fallback_streams: str | None,
) -> tuple[int | None, list[tuple[int | None, str]]]:
    """Построить упорядоченную цепочку попыток (stream_id, model).

    Два режима:

    - **streams** (схема владельца 2026-12-17): задан ``stream`` (arg
      ``--stream`` / env ``REVIEW_STREAM``) — цепочка строится из
      декларативного списка потоков (``review_streams``): модели
      выбранного потока по порядку, затем разрешённые fallback-потоки
      (``fallback_streams``/``REVIEW_FALLBACK_STREAMS``, default — все
      остальные потоки по возрастанию). Distinct-моделей на поток — не
      больше ``max_attempts``; потоков в цепочке — не больше
      ``REVIEW_MAX_STREAMS`` (default — все объявленные потоки, cap 10).
    - **legacy**: ``stream`` не задан — прежняя цепочка
      ``reviewer_models(model, cfg.fallback_models)`` (primary + fallback
      из env), stream_id у попыток None.

    Любой мусор в конфигурации — ReviewError (fail-closed, ни одного
    вызова LLM), а не молчаливый default.
    """
    try:
        if stream is None or (isinstance(stream, str) and not stream.strip()):
            models = reviewer_models(model, cfg.fallback_models)[
                : cfg.max_attempts
            ]
            return None, [(None, name) for name in models]
        if isinstance(stream, bool) or not isinstance(stream, (str, int)):
            raise ReviewError(
                f"invalid review stream {stream!r}: expected a stream number"
            )
        try:
            primary_id = int(str(stream).strip())
        except ValueError as exc:
            raise ReviewError(
                f"invalid review stream {stream!r}: expected a stream number"
            ) from exc
        streams = review_streams.load_streams()
        fallback_ids = review_streams.parse_stream_ids(fallback_streams)
        chain_ids = review_streams.ordered_stream_ids(
            primary_id, fallback_ids, streams
        )
        max_streams = _parse_int_env(
            os.environ.get("REVIEW_MAX_STREAMS"),
            name="REVIEW_MAX_STREAMS",
            default=min(len(streams), _MAX_STREAMS_CAP),
            minimum=1,
            maximum=_MAX_STREAMS_CAP,
        )
        entries: list[tuple[int | None, str]] = []
        for sid in chain_ids[:max_streams]:
            stream_entry = review_streams.stream_by_id(streams, sid)
            for model_name in stream_entry.models[: cfg.max_attempts]:
                if (sid, model_name) not in entries:
                    entries.append((sid, model_name))
        if not entries:
            raise ReviewError(
                f"review stream {primary_id} produced an empty model chain"
            )
        return primary_id, entries
    except StreamConfigError as exc:
        # Мусор в декларативном списке потоков — fail-closed конфигурация.
        raise ReviewError(f"invalid review streams configuration: {exc}") from exc


@dataclass(frozen=True)
class _ReviewKeyPlan:
    """Env-имена ключей потоков на один review-прогон (значения не хранятся)."""

    env: Mapping[str, str]
    chain: tuple[str, ...] = ()
    streams: tuple[Any, ...] = ()
    error: str = ""


def _review_key_env(
    review_api_key: str, env: Mapping[str, str] | None = None
) -> dict[str, str]:
    """Env для резолва ключей потоков: explicit ``review_api_key`` = REVIEW_API_KEY.

    Копия env, в которой explicit-параметр виден под именем ``REVIEW_API_KEY``,
    если это имя ещё не задано. Ключ потока не подменяется: имя лишь делает
    переданный ключ доступным потоку, который объявлен с этим именем.
    Значения не логируются.
    """
    source = dict(env if env is not None else os.environ)
    explicit = str(review_api_key or "").strip()
    if explicit and not str(source.get(review_streams.REVIEW_KEY_ENV) or "").strip():
        source[review_streams.REVIEW_KEY_ENV] = explicit
    return source


def _first_live_key(env: Mapping[str, str], names: Iterable[str]) -> str | None:
    """Первое env-имя с непустым значением (только имя; значение не читается)."""
    for name in names:
        if str(env.get(name) or "").strip():
            return name
    return None


def _resolve_key_chain(
    stream: str | int | None,
    fallback_streams: str | None,
    env: Mapping[str, str],
) -> tuple[tuple[str, ...], tuple[Any, ...]]:
    """Env-имена ключей потоков в порядке failover + сами потоки.

    Только имена: значения не читаются наружу. Мусор в номере потока или
    списке потоков пробрасывается как ``ReviewError``/``StreamConfigError``
    в штатный путь «invalid review configuration».
    """
    if stream is None or (isinstance(stream, str) and not stream.strip()):
        return (), ()
    if isinstance(stream, bool) or not isinstance(stream, (str, int)):
        raise ReviewError(
            f"invalid review stream {stream!r}: expected a stream number"
        )
    try:
        primary_id = int(str(stream).strip())
    except ValueError as exc:
        raise ReviewError(
            f"invalid review stream {stream!r}: expected a stream number"
        ) from exc
    streams = review_streams.load_streams()
    fallback_ids = review_streams.parse_stream_ids(fallback_streams)
    chain_ids = review_streams.ordered_stream_ids(primary_id, fallback_ids, streams)
    max_streams = _parse_int_env(
        env.get("REVIEW_MAX_STREAMS"),
        name="REVIEW_MAX_STREAMS",
        default=min(len(streams), _MAX_STREAMS_CAP),
        minimum=1,
        maximum=_MAX_STREAMS_CAP,
    )
    identity = review_streams.key_identity_map(
        env, [review_streams.stream_key_env(item) for item in streams]
    )
    chain = review_streams.key_failover_chain(
        streams, chain_ids[:max_streams], identity=identity
    )
    return tuple(chain), tuple(streams)


def _plan_review_keys(
    stream: str | int | None,
    fallback_streams: str | None,
    review_api_key: str,
) -> _ReviewKeyPlan:
    """Preflight ключей: unavailable только если в цепочке нет живого ключа.

    Legacy-путь (без ``stream``) по-прежнему требует ``REVIEW_API_KEY``.
    Потоковый путь резолвит цепочку ключей потоков (``review_streams``):
    отсутствие ключа одного потока не фатально, пока жив ключ другого.
    """
    env = _review_key_env(review_api_key)
    if stream is None or (isinstance(stream, str) and not stream.strip()):
        if not str(env.get(review_streams.REVIEW_KEY_ENV) or "").strip():
            return _ReviewKeyPlan(
                env=env, error="reviewer unavailable: REVIEW_API_KEY is not set"
            )
        return _ReviewKeyPlan(env=env)
    try:
        chain, streams = _resolve_key_chain(stream, fallback_streams, env)
    except (review_streams.StreamConfigError, ReviewError):
        # Мусор конфига обрабатывает основной try («invalid review
        # configuration»): preflight не подменяет причину key-ошибкой.
        return _ReviewKeyPlan(env=env)
    if chain and _first_live_key(env, chain) is None:
        return _ReviewKeyPlan(
            env=env,
            chain=chain,
            streams=streams,
            error=(
                "reviewer unavailable: no live review key in stream chain "
                f"({', '.join(chain)}); a missing key is never substituted "
                "with another key"
            ),
        )
    return _ReviewKeyPlan(env=env, chain=chain, streams=streams)


def _resolve_attempt_key(
    attempt_stream: int | None,
    *,
    streams_by_id: Mapping[int, Any],
    key_env: Mapping[str, str],
    review_api_key: str,
) -> tuple[str, str]:
    """Env-имя и значение ключа попытки (значение никогда не логируется).

    Поток без известного ключа резолвится каноном ``review_streams``:
    отсутствующий ключ НЕ подменяется чужим (возвращается пустое значение).
    Legacy-попытка без потока ходит с ``REVIEW_API_KEY``. Один и тот же
    резолв используют основной цикл и preflight: ключ кандидата не может
    разойтись между пробой и попыткой.
    """
    if attempt_stream is None or attempt_stream not in streams_by_id:
        return (
            review_streams.REVIEW_KEY_ENV,
            str(review_api_key or "").strip(),
        )
    stream_entry = streams_by_id[attempt_stream]
    try:
        name = review_streams.resolve_stream_key(stream_entry, key_env)
    except review_streams.KeyUnavailableError:
        return review_streams.stream_key_env(stream_entry), ""
    return name, str(key_env.get(name) or "").strip()


@dataclass(frozen=True)
class _PreflightReport:
    """Итог preflight-пробы кандидатов: живые в прежнем порядке + audit.

    ``attempts`` — записи в формате model_attempts (``attempt=0``,
    ``preflight=True``) только по ОТСЕЯННЫМ кандидатам; ``pruned`` —
    человекочитаемые строки «поток/модель/key_env/класс» без секретов;
    ``all_dead`` = все кандидаты отсеяны, и ``reason`` даёт unavailable-
    диагностику (пустой вердикт/тихий reject запрещены).
    """

    live_entries: tuple[tuple[int | None, str], ...]
    attempts: tuple[dict[str, Any], ...]
    pruned: tuple[str, ...]
    budget_exhausted: bool
    last_error: str

    @property
    def all_dead(self) -> bool:
        return not self.live_entries

    def reason(self, *, total: int, preflight_timeout: int) -> str:
        detail = "; ".join(self.pruned) or "no candidates"
        last = f"; last error: {self.last_error}" if self.last_error else ""
        state = (
            " (review budget exhausted during preflight)"
            if self.budget_exhausted
            else ""
        )
        return (
            "reviewer unavailable: preflight pruned all "
            f"{total} candidate(s) before the review attempts "
            f"(preflight timeout {preflight_timeout}s){state}{last}: {detail}"
        )


def _preflight_entries(
    entries: Sequence[tuple[int | None, str]],
    *,
    llm: Any,
    review_api_key: str,
    key_env: Mapping[str, str],
    streams: Sequence[Any],
    cfg: ReviewLLMConfig,
    review_started: float,
    clock_fn: Callable[[], float],
    accepts_timeout: bool,
) -> _PreflightReport:
    """Короткая проба каждого кандидата (модель, ключ) ДО полного цикла.

    Каждая пара (stream, model) один раз вызывается с ``PREFLIGHT_PROMPT`` и
    таймаутом ``min(cfg.preflight_timeout, остаток - publish_reserve)``:
    мёртвый провайдер/модель отсеивается за секунды, а не за полный
    attempt-timeout. Проба НЕ ретраится и НЕ даёт вердикта: любой ответ
    означает «жив» (содержимое игнорируется), любое исключение — «мёртв»
    с классом из ``_llm_error_diagnostic``. Бюджет ревью общий: пробы идут
    на тех же часах от ``review_started``; исчерпанный остаток прекращает
    пробы (fail-closed, не вызов на честном слове). Порядок живых
    кандидатов сохраняется.
    """
    streams_by_id = {item.stream_id: item for item in streams}
    live: list[tuple[int | None, str]] = []
    attempts: list[dict[str, Any]] = []
    pruned: list[str] = []
    budget_exhausted = False
    last_error = ""
    # Дедуп проб по (ключ, модель): потоки 1-3,6-10 — один ключ и одна
    # модель, и без дедупа каждый run preflight'ил 10 одинаковых пар, а
    # 5 одновременных ревью = ~50 проб на ключ → NVIDIA 429. Проба пары
    # один раз; результат переиспользуется для всех потоков с той же
    # парой (жив/мёртв + попытка-запись). Ключ в dedup-ключ идёт ПО
    # ЗНАЧЕНИЮ (канон capacity: одинаковые секреты под разными именами —
    # один ключ), значение никогда не логируется.
    probe_outcomes: dict[tuple[str, str], tuple[bool, str, str, int, dict[str, Any] | None]] = {}

    def _prune(attempt_stream: int | None, attempt_model: str, why: str) -> None:
        pruned.append(f"stream {attempt_stream} model {attempt_model}: {why}")

    for attempt_stream, attempt_model in entries:
        if budget_exhausted:
            _prune(attempt_stream, attempt_model, "not probed (budget exhausted)")
            continue
        key_name, key_value = _resolve_attempt_key(
            attempt_stream,
            streams_by_id=streams_by_id,
            key_env=key_env,
            review_api_key=review_api_key,
        )
        if not key_value:
            last_error = f"stream {attempt_stream}: key env {key_name} is not set"
            _prune(
                attempt_stream, attempt_model, f"key_env {key_name}: key is not set"
            )
            continue
        dedup_key = (key_value, attempt_model)
        cached = probe_outcomes.get(dedup_key)
        if cached is not None:
            ok, why, err_status, duration_ms, attempt_rec = cached
            if ok:
                live.append((attempt_stream, attempt_model))
            else:
                last_error = why
                _prune(attempt_stream, attempt_model, f"key_env {key_name}: {why}")
                attempts.append({**attempt_rec, "stream": attempt_stream})
                print(
                    f"meta_review: preflight stream {attempt_stream} "
                    f"model {attempt_model} key_env {key_name} "
                    f"unavailable: {why}",
                    file=sys.stderr,
                )
            continue
        remaining = cfg.budget_seconds - (float(clock_fn()) - review_started)
        if remaining < MIN_REMAINING_SECONDS:
            budget_exhausted = True
            _prune(attempt_stream, attempt_model, "not probed (budget exhausted)")
            continue
        probe_timeout = min(
            cfg.preflight_timeout, int(remaining - cfg.publish_reserve_seconds)
        )
        if probe_timeout <= 0:
            budget_exhausted = True
            _prune(attempt_stream, attempt_model, "not probed (budget exhausted)")
            continue
        probe_started = float(clock_fn())
        try:
            if accepts_timeout:
                llm(
                    key_value,
                    prompt=PREFLIGHT_PROMPT,
                    model=attempt_model,
                    timeout=probe_timeout,
                )
            else:
                llm(key_value, prompt=PREFLIGHT_PROMPT, model=attempt_model)
        except Exception as exc:  # noqa: BLE001 — проба: ошибка = мёртвый
            status, kind, _retryable = _llm_error_diagnostic(exc)
            sanitized = _sanitized_error(exc, status, kind)
            last_error = sanitized
            _prune(attempt_stream, attempt_model, f"key_env {key_name}: {sanitized}")
            attempt_rec = {
                "model": attempt_model,
                "stream": attempt_stream,
                "attempt": 0,
                "ok": False,
                "duration_ms": max(
                    0,
                    int(round((float(clock_fn()) - probe_started) * 1000)),
                ),
                "error": sanitized,
                "error_status": status,
                "error_kind": kind,
                "preflight": True,
            }
            attempts.append(attempt_rec)
            probe_outcomes[dedup_key] = (
                False, sanitized, status, attempt_rec["duration_ms"], attempt_rec
            )
            print(
                f"meta_review: preflight stream {attempt_stream} "
                f"model {attempt_model} key_env {key_name} "
                f"unavailable: {sanitized}",
                file=sys.stderr,
            )
            continue
        probe_outcomes[dedup_key] = (
            True, "", 0, int(round((float(clock_fn()) - probe_started) * 1000)), None
        )
        live.append((attempt_stream, attempt_model))
    return _PreflightReport(
        live_entries=tuple(live),
        attempts=tuple(attempts),
        pruned=tuple(pruned),
        budget_exhausted=budget_exhausted,
        last_error=last_error,
    )


def _llm_accepts_timeout(llm: Any) -> bool:
    """Принимает ли callable параметр ``timeout`` (или ``**kwargs``).

    Реальный ``call_nvidia`` timeout принимает; legacy-фейки в тестах
    без ``**kwargs`` не должны падать на новом kwarg'е — бюджет для них
    enforce'ится только проверкой остатка перед вызовом.
    """
    try:
        signature = inspect.signature(llm)
    except (TypeError, ValueError):
        return True
    params = signature.parameters
    if "timeout" in params:
        return True
    return any(
        param.kind is inspect.Parameter.VAR_KEYWORD for param in params.values()
    )


_LONE_SURROGATE_RE = re.compile(r"[\ud800-\udfff]")


def _replace_lone_surrogates(text: str) -> str:
    """Lone surrogates из JSON-escape → U+FFFD (кодируется в UTF-8)."""
    return _LONE_SURROGATE_RE.sub("\ufffd", text)


def parse_verdict(content: str) -> tuple[str, list[str]]:
    """Разобрать ответ LLM в (verdict, reasons). Fail-closed при мусоре."""
    text = str(content or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\s*", "", text)
        text = re.sub(r"\s*```$", "", text).strip()
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        raise ReviewError("reviewer answer is not a JSON object")
    try:
        payload = json.loads(text[start : end + 1])
    except (ValueError, RecursionError) as exc:
        raise ReviewError(f"reviewer answer is not valid JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise ReviewError("reviewer answer is not a JSON object")
    verdict = str(payload.get("verdict") or "").strip().lower()
    if verdict not in ("approve", "reject"):
        raise ReviewError(f"reviewer verdict {verdict!r} is not approve/reject")
    raw_reasons = payload.get("reasons")
    if isinstance(raw_reasons, str):
        raw_reasons = [raw_reasons]
    if not isinstance(raw_reasons, list) or not raw_reasons:
        raise ReviewError("reviewer answer has no reasons")
    reasons: list[str] = []
    for item in raw_reasons:
        # LLM-ответ недоверенный: JSON-escape "\\ud800" даёт lone surrogate,
        # валидный для json.loads, но не кодируемый в UTF-8. Без замены на
        # U+FFFD _write_result/print(ensure_ascii=False) падали бы сырым
        # UnicodeEncodeError (traceback, артефакт не записан).
        text_reason = _replace_lone_surrogates(str(item)).strip()
        if not text_reason:
            continue
        reasons.append(text_reason[:MAX_REASON_CHARS])
        if len(reasons) >= MAX_REASONS:
            break
    if not reasons:
        raise ReviewError("reviewer answer has no usable reasons")
    return verdict, reasons


def _run_review_unit(
    prompt: str,
    *,
    llm: Any,
    review_api_key: str,
    entries: list[tuple[int | None, str]],
    key_env: Mapping[str, str] | None = None,
    streams: Sequence[Any] = (),
    key_chain: Sequence[str] = (),
    cfg: ReviewLLMConfig,
    review_started: float,
    clock_fn: Callable[[], float],
    sleep_fn: Callable[[float], None],
    retry_backoff: Callable[[], float],
    accepts_timeout: bool,
    attempts: list[dict[str, Any]],
) -> dict[str, Any]:
    """Прогнать ОДИН prompt через цепочку (stream, model) в общем бюджете review.

    Возвращает ``{"verdict": approve|reject|unavailable, "reasons": [...],
    "model": <модель вердикта или "">, "stream": <поток вердикта или None>,
    "budget_exhausted": bool, "auth_failed": bool, "fatal_kind": str}``.
    ``attempts`` пополняется записями прежнего формата (с stream для аудита).
    Бюджет считается от ``review_started``, поэтому несколько вызовов
    (чанков) делят одни часы: timeout каждой попытки =
    ``min(llm_timeout, remaining - reserve)``.
    """
    last_exc: Exception | None = None
    budget_exhausted = False
    auth_failed = False
    fatal_kind = ""
    last_detail = "no attempt made"
    env_map: Mapping[str, str] = key_env if key_env is not None else {}
    streams_by_id = {item.stream_id: item for item in streams}
    failed_key_values: set[str] = set()
    failed_key_env = ""

    def _attempt_key(attempt_stream: int | None) -> tuple[str, str]:
        """Env-имя и значение ключа попытки (значение никогда не логируется)."""
        return _resolve_attempt_key(
            attempt_stream,
            streams_by_id=streams_by_id,
            key_env=env_map,
            review_api_key=review_api_key,
        )

    def _live_key_candidates() -> list[str]:
        """Имена живых ключей цепочки, исключая уже отказавшие (401) значения."""
        return [
            name
            for name in key_chain
            if str(env_map.get(name) or "").strip()
            and str(env_map.get(name)).strip() not in failed_key_values
        ]

    def _remaining_seconds() -> float:
        return cfg.budget_seconds - (float(clock_fn()) - review_started)

    def _duration_ms(started_at: float) -> int:
        return max(0, int(round((float(clock_fn()) - started_at) * 1000)))

    for attempt_stream, attempt_model in entries:
        if budget_exhausted or auth_failed:
            break
        key_name, key_value = _attempt_key(attempt_stream)
        if not key_value:
            # Ключ этого потока не задан: чужой ключ не подставляется,
            # поток пропускается (failover к следующему живому ключу).
            last_detail = (
                f"stream {attempt_stream}: key env {key_name} is not set"
            )
            continue
        if key_value in failed_key_values:
            # 401 на этом ключе (или его alias): не повторяем.
            continue
        # model_attempt=1 — основной вызов; =2 — единственный повтор ТОЙ ЖЕ
        # модели при transient 5xx/read timeout. Distinct-модели на поток
        # ограничены срезом models[:max_attempts] в _resolve_attempt_chain:
        # повтор не расширяет цепочку, после исчерпания потока она
        # переходит к следующему разрешённому fallback-потоку.
        for model_attempt in range(1, MAX_RETRY_PER_MODEL + 2):
            remaining = _remaining_seconds()
            if remaining < MIN_REMAINING_SECONDS:
                # Остатка не хватит даже на минимальную попытку и
                # публикацию — цепочку останавливаем без вызова.
                budget_exhausted = True
                break
            attempt_timeout = min(
                cfg.llm_timeout,
                int(remaining - cfg.publish_reserve_seconds),
            )
            if attempt_timeout <= 0:
                budget_exhausted = True
                break
            attempt_started = float(clock_fn())
            try:
                if accepts_timeout:
                    answer = llm(
                        key_value,
                        prompt=prompt,
                        model=attempt_model,
                        timeout=attempt_timeout,
                    )
                else:
                    answer = llm(
                        key_value,
                        prompt=prompt,
                        model=attempt_model,
                    )
            except Exception as exc:  # noqa: BLE001 — недоступность модели
                # Read timeout / HTTP / пустой ответ reasoning-модели и
                # прочие сбои вызова — недоступность МОДЕЛИ, а не вердикт.
                # Только 5xx/read timeout получают один повтор той же
                # модели (с backoff в бюджете); 4xx и прочие — сразу
                # переход к следующей модели.
                status, kind, retryable = _llm_error_diagnostic(exc)
                sanitized = _sanitized_error(exc, status, kind)
                last_exc = exc
                last_detail = sanitized
                attempt_entry: dict[str, Any] = {
                    "model": attempt_model,
                    "stream": attempt_stream,
                    "attempt": model_attempt,
                    "ok": False,
                    "duration_ms": _duration_ms(attempt_started),
                    "error": sanitized,
                    "error_status": status,
                    "error_kind": kind,
                }
                # e3: finish_reason и (env-gated) текст исключения для
                # kind=error идут ТОЛЬКО в artifact JSON. _format_attempts_
                # summary выбирает поля явно, поэтому в публичный check-run
                # они не попадают.
                finish_reason = _finish_reason_of(exc)
                if finish_reason:
                    attempt_entry["finish_reason"] = finish_reason
                if kind == "error" and _error_detail_enabled():
                    attempt_entry["error_detail"] = _redact_error_text(
                        str(exc),
                        secrets=(
                            key_value,
                            review_api_key,
                            os.environ.get("SUBQ_API_KEY", ""),
                        ),
                    )
                attempts.append(attempt_entry)
                print(
                    f"meta_review: model {attempt_model} "
                    f"attempt={model_attempt} unavailable: {sanitized}",
                    file=sys.stderr,
                )
                if status == 401 and not attempt_model.startswith(
                    SUBQ_MODEL_PREFIX
                ):
                    # 401 одного NVIDIA-ключа не фатален, пока в цепочке
                    # потоков есть ДРУГОЙ живой ключ (потоки могут ходить
                    # разными key_env): помечаем значение отказавшим и
                    # продолжаем failover. Нет альтернативы -- fail-closed.
                    failed_key_values.add(key_value)
                    failed_key_env = key_name
                    candidates = _live_key_candidates()
                    nxt = (
                        review_streams.next_live_key(
                            env_map, key_name, candidates
                        )
                        if candidates
                        else None
                    )
                    if nxt is not None:
                        last_detail = (
                            f"auth error (HTTP 401) on key env {key_name}; "
                            f"failover to next live key {nxt}"
                        )
                        break
                    fatal_kind = kind
                    auth_failed = True
                    break
                if kind == "non_stream_response":
                    # Явный fail-closed класс без перебора моделей/потоков
                    # (канон T43/UVA-13): маршрут вернул не-SSE контент,
                    # тихое переключение на non-stream запрещено.
                    fatal_kind = kind
                    auth_failed = True
                    break
                if retryable and model_attempt == 1:
                    remaining_now = _remaining_seconds()
                    if remaining_now < MIN_REMAINING_SECONDS:
                        budget_exhausted = True
                        break
                    try:
                        backoff = retry_backoff()
                    except Exception as backoff_exc:  # noqa: BLE001
                        b_status, b_kind, _b_retry = _llm_error_diagnostic(
                            backoff_exc
                        )
                        last_exc = backoff_exc
                        last_detail = _sanitized_error(backoff_exc, b_status, b_kind)
                        break
                    projected = remaining_now - backoff
                    if (
                        projected < MIN_REMAINING_SECONDS
                        or projected - cfg.publish_reserve_seconds < 1
                    ):
                        budget_exhausted = True
                        break
                    try:
                        sleep_fn(backoff)
                    except Exception as sleep_exc:  # noqa: BLE001
                        # Сбой самого backoff — fail-closed: повтор не
                        # делаем, идём к следующей модели.
                        s_status, s_kind, _s_retry = _llm_error_diagnostic(sleep_exc)
                        last_exc = sleep_exc
                        last_detail = _sanitized_error(sleep_exc, s_status, s_kind)
                        break
                    continue
                break
            # Ответ получен, но ещё не разобран: непарсимый ответ — тоже
            # недоступность модели, пробуем следующую. Слепого повтора той
            # же модели при парсинге нет. Распарсенный verdict финален.
            try:
                verdict, reasons = parse_verdict(answer)
            except ReviewError as exc:
                sanitized = _sanitized_error(exc, None, "parse_error")
                last_exc = exc
                last_detail = sanitized
                parse_entry: dict[str, Any] = {
                    "model": attempt_model,
                    "stream": attempt_stream,
                    "attempt": model_attempt,
                    "ok": False,
                    "duration_ms": _duration_ms(attempt_started),
                    "error": sanitized,
                    "error_status": None,
                    "error_kind": "parse_error",
                }
                # H2: ответ получен, но не разобран. Самый частый случай —
                # finish_reason=length + обрезанный JSON: finish_reason
                # сохраняется в artifact, текст ошибки парсинга (в нём бывает
                # фрагмент ответа модели) — только при env-гейте, redacted.
                answer_finish = getattr(answer, "finish_reason", "")
                if isinstance(answer_finish, str) and answer_finish:
                    parse_entry["finish_reason"] = answer_finish[:64]
                if _error_detail_enabled():
                    parse_entry["error_detail"] = _redact_error_text(
                        str(exc),
                        secrets=(
                            key_value,
                            review_api_key,
                            os.environ.get("SUBQ_API_KEY", ""),
                        ),
                    )
                attempts.append(parse_entry)
                print(
                    f"meta_review: model {attempt_model} "
                    f"attempt={model_attempt} returned an "
                    f"unparsable answer: {sanitized}",
                    file=sys.stderr,
                )
                break
            success_entry: dict[str, Any] = {
                "model": attempt_model,
                "stream": attempt_stream,
                "attempt": model_attempt,
                "ok": True,
                "duration_ms": _duration_ms(attempt_started),
            }
            # e3: finish_reason успешного ответа — тоже artifact-диагностика
            # (например, stop при пустом reasoning-ответе).
            answer_finish = getattr(answer, "finish_reason", "")
            if isinstance(answer_finish, str) and answer_finish:
                success_entry["finish_reason"] = answer_finish[:64]
            attempts.append(success_entry)
            return {
                "verdict": verdict,
                "reasons": reasons,
                "model": attempt_model,
                "stream": attempt_stream,
                "budget_exhausted": False,
                "auth_failed": False,
                "fatal_kind": "",
            }
    detail = last_detail if last_exc is not None else "no attempt made"
    chain_models = [name for _sid, name in entries]
    stream_chain = list(
        dict.fromkeys(sid for sid, _name in entries if sid is not None)
    )
    stream_label = f", streams {stream_chain}" if stream_chain else ""
    if auth_failed:
        fatal_model = "?"
        for entry in reversed(attempts):
            if isinstance(entry, dict) and entry.get("model"):
                fatal_model = str(entry["model"])
                break
        if fatal_kind == "non_stream_response":
            reasons = [
                "reviewer unavailable: non-stream response: "
                f"маршрут вернул не-SSE контент для модели "
                f"{fatal_model} там, где контракт требует "
                "text/event-stream — тихое переключение на "
                "non-stream контент запрещено (канон "
                "T43/UVA-13), перебор моделей/потоков не "
                "выполняется (chain: "
                + ", ".join(chain_models)
                + f"); last error: {detail}"
            ]
        else:
            key_note = f" (key env {failed_key_env})" if failed_key_env else ""
            provider_label = (
                "FreeLLMAPI"
                if fatal_model.startswith(FREELLMAPI_MODEL_PREFIX)
                else "NVIDIA"
            )
            reasons = [
                f"reviewer unavailable: {provider_label} auth error "
                f"(HTTP 401) on model {fatal_model}{key_note}: "
                "в цепочке потоков не осталось другого живого ключа — "
                "failover моделей/потоков остановлен, нужна рабочая "
                "версия ключа (chain: "
                + ", ".join(chain_models)
                + f"); last error: {detail}"
            ]
    elif budget_exhausted:
        reasons = [
            "reviewer unavailable: review budget exhausted "
            f"(budget {cfg.budget_seconds}s, attempted {len(attempts)} "
            f"attempts across {len(chain_models)} models{stream_label}: "
            + ", ".join(chain_models)
            + f"); last error: {detail}"
        ]
    elif last_exc is None and last_detail == "no attempt made":
        reasons = [
            "reviewer unavailable: all models failed ("
            + ", ".join(chain_models)
            + "); last error: no reviewer model configured"
        ]
    else:
        reasons = [
            "reviewer unavailable: all models failed ("
            + ", ".join(chain_models)
            + f"{stream_label}); last error: {detail}"
        ]
    return {
        "verdict": "unavailable",
        "reasons": reasons,
        "model": "",
        "stream": None,
        "budget_exhausted": budget_exhausted,
        "auth_failed": auth_failed,
        "fatal_kind": fatal_kind,
    }


# ------------------------------------------------------------------- verdicts
def format_comment(
    *,
    verdict: str,
    reasons: list[str],
    lesson_id: str,
    head_sha: str,
    run_url: str = "",
    mode: str = "meta-edit",
) -> str:
    title = {
        "approve": "meta-review: approve",
        "reject": "meta-review: reject",
        "unavailable": "meta-review: reviewer unavailable",
    }.get(verdict, "meta-review")
    if mode == MODE_MANUAL_CHANNEL:
        subject = f"- Channel: `{lesson_id or 'unknown'}`"
    elif mode in ("kernel", "target-register"):
        subject = f"- Issue: `{lesson_id or 'unknown'}`"
    else:
        subject = f"- Lesson id: `{lesson_id or 'unknown'}`"
    lines = [
        f"## {title}",
        "",
        f"- Mode: `{mode}`",
        subject,
        f"- Head SHA: `{head_sha}`",
        f"- Verdict: `{verdict}`",
        "",
        "Причины:",
    ]
    for reason in reasons:
        lines.append(f"- {reason}")
    if run_url:
        lines.extend(["", f"_Прогон: {run_url}_"])
    lines.append("")
    return "\n".join(lines)


def _format_attempts_summary(result: dict[str, Any]) -> str:
    """Диагностика попыток для check-run summary — без prompt/ответов/секретов.

    В summary попадают только структурные поля попытки: поток, модель,
    номер попытки этой модели, ok, длительность и код/вид ошибки. Сырой
    текст ошибки намеренно не публикуется.
    """
    attempts = result.get("model_attempts")
    if not isinstance(attempts, list) or not attempts:
        return "- (none)"
    lines: list[str] = []
    for entry in attempts:
        if not isinstance(entry, dict):
            continue
        model = re.sub(r"\s+", "_", str(entry.get("model") or "unknown"))[:128]
        raw_attempt = entry.get("attempt")
        try:
            attempt_no = int(raw_attempt) if raw_attempt is not None else 1
        except (TypeError, ValueError):
            attempt_no = 1
        try:
            duration_ms = int(entry.get("duration_ms") or 0)
        except (TypeError, ValueError):
            duration_ms = 0
        parts = [
            f"model={model}",
            f"attempt={attempt_no}",
            f"ok={str(bool(entry.get('ok'))).lower()}",
            f"duration_ms={duration_ms}",
        ]
        if entry.get("preflight"):
            # attempt=0 -- короткая проба до основного цикла, не вердикт.
            parts.append("preflight=true")
        raw_stream = entry.get("stream")
        if isinstance(raw_stream, int) and not isinstance(raw_stream, bool):
            # Audit trail потока: вставляем сразу после model.
            parts.insert(1, f"stream={raw_stream}")
        status = entry.get("error_status")
        if isinstance(status, int) and not isinstance(status, bool):
            parts.append(f"error_status={status}")
        kind = entry.get("error_kind")
        if isinstance(kind, str) and kind and "\n" not in kind and "\r" not in kind:
            parts.append(f"error_kind={kind[:64]}")
        lines.append("- " + " ".join(parts))
    return "\n".join(lines) or "- (none)"


def _publish(
    gh: GitHub,
    *,
    repo: str,
    pr_number: int,
    head_sha: str,
    result: dict[str, Any],
    run_url: str,
) -> dict[str, Any]:
    """Опубликовать комментарий и check run по готовому вердикту."""
    mode = str(result.get("mode") or "meta-edit")
    if mode == MODE_MANUAL_CHANNEL:
        subject = str(result.get("channel_id") or "unknown")
    elif mode in ("kernel", "target-register"):
        subject = f"issue #{result.get('issue')}"
    else:
        subject = str(result.get("lesson_id") or "")
    comment_body = format_comment(
        verdict=str(result.get("verdict") or "reject"),
        reasons=list(result.get("reasons") or []),
        lesson_id=subject,
        head_sha=head_sha,
        run_url=run_url,
        mode=mode,
    )
    result["comment"] = comment_body
    try:
        gh.comment(repo, pr_number, comment_body)
        result["comment_posted"] = True
    except Exception as exc:  # noqa: BLE001 — комментарий не должен ломать вердикт
        print(f"meta_review: cannot comment PR #{pr_number}: {exc}", file=sys.stderr)
        result["comment_error"] = f"{type(exc).__name__}: {str(exc)[:200]}"

    summary = "\n".join(f"- {reason}" for reason in result.get("reasons") or []) or "- (без причин)"
    verdict = str(result.get("verdict") or "reject")
    context_kind = (
        "Channel"
        if mode == MODE_MANUAL_CHANNEL
        else ("Issue" if mode in ("kernel", "target-register") else "Lesson")
    )
    # Base SHA -- контракт reuse для merger'а (T133 PR-M2): строка ровно
    # ``Base: <40 lowercase hex>`` в metadata-блоке ДО ``diff_truncated:``.
    # Неизвестный/битый base не публикуется вовсе: пустая или чужая строка
    # позволяла бы merger'у сопоставить reuse с неверным base.
    base_sha = str(result.get("base_sha") or "")
    base_line = (
        f"Base: {base_sha}\n\n" if _EXACT_SHA_RE.fullmatch(base_sha) else ""
    )
    stream_line = ""
    if isinstance(result.get("stream"), int):
        # Audit trail потока ревью: назначенный primary и упорядоченная
        # цепочка failover-потоков (без секретов).
        chain = result.get("stream_chain")
        chain_text = (
            "[" + ", ".join(str(sid) for sid in chain) + "]"
            if isinstance(chain, list) and chain
            else "[]"
        )
        stream_line = (
            f"stream: {result['stream']} (failover chain {chain_text})\n\n"
        )
    # Harness² (fah-verify#77): служебные строки схемы ПОСЛЕ stream_line и
    # ДО diff_truncated (метаданные, не причины; парсер причин meta_review_
    # task их отфильтрует по префиксам, контракт merger-а не ломается).
    harness2_line = ""
    harness2_block = result.get("harness2")
    if isinstance(harness2_block, dict):
        candidates = harness2_block.get("candidates")
        parts: list[str] = []
        if isinstance(candidates, list):
            labels = [
                "s{}:{}={}".format(
                    item.get("stream"),
                    re.sub(r"\s+", "_", str(item.get("strategy") or "?"))[:32],
                    item.get("verdict"),
                )
                for item in candidates
                if isinstance(item, dict)
            ]
            parts.append("candidates [" + ", ".join(labels) + "]")
        assembler = harness2_block.get("assembler")
        if isinstance(assembler, dict):
            parts.append(
                "assembler s{}={}".format(
                    assembler.get("stream"), assembler.get("verdict") or "-"
                )
            )
        parts.append(f"agreement={harness2_block.get('agreement')}")
        parts.append(
            "degraded="
            + ("true" if harness2_block.get("degraded") else "false")
        )
        changed = harness2_block.get("assembler_changed_majority")
        parts.append(
            "assembler_changed_majority="
            + ("true" if changed else "false")
        )
        harness2_line = "harness2: " + "; ".join(parts) + "\n\n"
    # Диагностика blob-fallback (kernel-PR#282): какие файлы без patch были
    # покрыты синтезированными секциями (только имена, без содержимого), и
    # какие остались непокрытыми info-секцией (approve при них запрещён).
    fallback_files = result.get("blob_fallback_files")
    fallback_line = ""
    if isinstance(fallback_files, list) and fallback_files:
        fallback_line = (
            "blob_fallback: "
            + ", ".join(str(name) for name in fallback_files)
            + "\n\n"
        )
    incomplete_files = result.get("blob_fallback_incomplete")
    if isinstance(incomplete_files, list) and incomplete_files:
        fallback_line += (
            "blob_fallback_incomplete: "
            + ", ".join(str(name) for name in incomplete_files)
            + "\n\n"
        )
    fallback_error = result.get("blob_fallback_error")
    if isinstance(fallback_error, str) and fallback_error:
        fallback_line += f"blob_fallback_error: {fallback_error}\n\n"
    # Immune decision panel (Harness²): контракт binding merger'а — ровно одна
    # строка ``Immune verdict: approve|reject`` в metadata-блоке ДО
    # ``diff_truncated:`` (как ``Base:``). Причины после маркера недоверенны и
    # эталоном immune-вердикта не являются. Для non-immune PR строка не
    # публикуется — summary байт-совместим.
    immune_line = ""
    if result.get("immune_touch"):
        immune_value = str(result.get("immune_verdict") or "reject")
        if immune_value not in ("approve", "reject"):
            immune_value = "reject"
        immune_line = f"Immune verdict: {immune_value}\n\n"
    gh.create_check_run(
        repo,
        head_sha,
        conclusion=str(result.get("conclusion") or "failure"),
        title=(
            f"meta-review: {verdict}"
            if verdict != "unavailable"
            else "meta-review: reviewer unavailable"
        ),
        summary=(
            f"{context_kind}: `{subject or 'unknown'}`\n\n"
            f"Verdict: `{verdict}`\n\n"
            f"{base_line}"
            f"{stream_line}"
            f"{harness2_line}"
            f"{immune_line}"
            f"diff_truncated: {str(bool(result.get('diff_truncated'))).lower()}\n\n"
            f"{fallback_line}"
            f"prompt_chars: {result.get('prompt_chars') if isinstance(result.get('prompt_chars'), int) else 0}\n\n"
            f"model_attempts:\n{_format_attempts_summary(result)}\n\n"
            f"{summary}"
        ),
        details_url=run_url,
    )
    result["check_posted"] = True
    return result


def review_pull(
    gh: GitHub,
    *,
    repo: str,
    pr_number: int,
    head_sha_hint: str = "",
    review_api_key: str = "",
    model: str = DEFAULT_MODEL,
    run_url: str = "",
    prompt_template: str | None = None,
    llm: Any = call_nvidia,
    requested_mode: str = MODE_AUTO,
    channel_id: str = "",
    issue_repo: str = "",
    issue_number: int = 0,
    budget_seconds: int | None = None,
    llm_timeout: int | None = None,
    fallback_models: str | Iterable[str] | None = None,
    max_attempts: int | None = None,
    publish_reserve_seconds: int | None = None,
    preflight_timeout: int | None = None,
    stream: str | int | None = None,
    fallback_streams: str | None = None,
    clock: Callable[[], float] | None = None,
    sleep: Callable[[float], None] | None = None,
    retry_backoff_seconds: Callable[[], float] | None = None,
) -> dict[str, Any]:
    """Провести ревью PR и опубликовать вердикт (check run + комментарий).

    Любой отказ (guard, LLM, парсинг) даёт conclusion ``failure``; approve
    возможен только при успешном вердикте LLM ``approve``.

    Цепочка моделей deadline-aware: бюджет (``budget_seconds`` /
    ``REVIEW_BUDGET_SECONDS``, default 1500) считается от начала этого
    вызова; timeout попытки — ``min(llm_timeout, remaining -
    publish_reserve)``; остаток < 60 с останавливает цепочку без новых
    вызовов (failure). Fallback пробуется при ошибке вызова и при
    непарсимом ответе; распарсенный verdict финален. Незаданные параметры
    берутся из env (см. ``review_config_from_env``). ``clock`` — монотонные
    часы (инжектируется тестами; по умолчанию ``time.monotonic``).

    Transient 5xx/read timeout на модели: ровно один повтор ТОЙ ЖЕ модели
    после jitter-backoff 5–15 с (``retry_backoff_seconds``/``sleep``
    инжектятся тестами), и только если после backoff в бюджете остаётся
    минимум на попытку и публикацию. 4xx и непарсимый вердикт того же
    слепого повтора не получают. Повтор не расширяет distinct-цепочку:
    моделей на поток не больше ``max_attempts``, третья модель одного
    потока не появляется.

    Preflight (``preflight_timeout`` / ``REVIEW_PREFLIGHT_TIMEOUT`` > 0):
    каждая пара (модель, ключ) цепочки один раз пробуется коротким
    запросом ДО основного цикла; мёртвые (timeout/5xx/недоступный
    endpoint/нет ключа) отсеиваются с явной строкой лога, живые идут в
    прежнем порядке. Все мёртвые -- verdict ``unavailable`` с явной
    диагностикой (не reject и не пустой вердикт); успешная проба сама
    вердиктом не является, её ошибки не превращаются в success.

    Потоки ревью (схема владельца 2026-12-17): при заданном ``stream``
    (arg ``--stream`` / env ``REVIEW_STREAM``) цепочка строится из
    декларативного списка потоков ``review_streams`` — модели выбранного
    потока, затем разрешённые fallback-потоки (``fallback_streams`` /
    ``REVIEW_FALLBACK_STREAMS``, default — остальные по возрастанию).
    Ordered failover: ошибка вызова/парсинга — следующая модель того же
    потока, затем следующий поток. Распарсенный reject/approve финален и
    не переспрашивается. HTTP 401 (общий ключ всех потоков) — fail-closed
    немедленно, без перебора моделей/потоков. Гард-ошибки (allow-list,
    immune-пути, SHA mismatch и т.п.) возникают до цепочки и в failover
    не входят — surfaced с точной причиной.
    """
    if clock is not None and not callable(clock):
        raise ReviewError(f"invalid review clock {clock!r}: expected a callable")
    if sleep is not None and not callable(sleep):
        raise ReviewError(f"invalid review sleep {sleep!r}: expected a callable")
    if retry_backoff_seconds is not None and not callable(retry_backoff_seconds):
        raise ReviewError(
            f"invalid review retry backoff {retry_backoff_seconds!r}: "
            "expected a callable"
        )
    repo = validate_repo_full_name(repo)
    if isinstance(pr_number, bool) or not isinstance(pr_number, int) or pr_number <= 0:
        raise ReviewError(f"invalid PR number {pr_number!r}")
    head_sha_hint = str(head_sha_hint or "")
    if head_sha_hint and not _EXACT_SHA_RE.fullmatch(head_sha_hint):
        raise ReviewError(
            f"invalid head SHA hint {head_sha_hint!r}: expected 40 lowercase hex"
        )
    clock_fn: Callable[[], float] = clock if clock is not None else time.monotonic
    sleep_fn: Callable[[float], None] = sleep if sleep is not None else time.sleep

    def _retry_backoff() -> float:
        if retry_backoff_seconds is not None:
            raw = float(retry_backoff_seconds())
        else:
            raw = random.uniform(
                RETRY_BACKOFF_MIN_SECONDS, RETRY_BACKOFF_MAX_SECONDS
            )
        # Jitter всегда в заданном коридоре, даже если инжекция вернула край.
        if raw != raw or raw in (float("inf"), float("-inf")):
            raw = RETRY_BACKOFF_MIN_SECONDS
        return min(
            RETRY_BACKOFF_MAX_SECONDS,
            max(RETRY_BACKOFF_MIN_SECONDS, raw),
        )
    review_started = float(clock_fn())
    result: dict[str, Any] = {
        "repo": repo,
        "pr": pr_number,
        "verdict": "reject",
        "conclusion": "failure",
        "reasons": [],
        "lesson_id": "",
        "issue": None,
        "issue_repo": "",
        "issue_number": 0,
        "channel_id": "",
        "mode": MODE_AUTO,
        "head_sha": "",
        "diff_truncated": False,
        "dispatched_head_sha": head_sha_hint,
        "check_posted": False,
        "comment_posted": False,
        "model": model,
        "model_chain": [],
        "stream": None,
        "stream_chain": [],
        "budget_seconds": None,
        "model_attempts": [],
        "prompt_chars": 0,
        # Harness² (fah-verify#77): по умолчанию схема выключена; блок
        # появляется в result только на harness2-пути.
        "harness2": None,
        "degraded": False,
    }

    # Единственный шаг, который может поднять наружу: PR недоступен целиком.
    pr = gh.get_pull(repo, pr_number)
    head = pr.get("head") or {}
    base = pr.get("base") or {}
    head_sha = str(head.get("sha") or "")
    result["head_sha"] = head_sha
    result["base_sha"] = str(base.get("sha") or "")
    if not head_sha:
        raise ReviewError("PR has no head SHA")

    publication_sha = head_sha
    diff_truncated = False
    try:
        requested = str(requested_mode or MODE_AUTO).strip().lower()
        if requested == MODE_MANUAL_CHANNEL:
            result["mode"] = MODE_MANUAL_CHANNEL
            result["channel_id"] = str(channel_id or "")
            result["issue_repo"] = str(issue_repo or "")
            result["issue_number"] = int(issue_number or 0)
            (
                channel_id,
                expected_sha,
                issue_repo,
                issue_number,
            ) = validate_manual_channel_context(
                channel_id=channel_id,
                head_sha=head_sha_hint,
                issue_repo=issue_repo,
                issue_number=issue_number,
            )
            result["channel_id"] = channel_id
            result["issue_repo"] = issue_repo
            result["issue_number"] = issue_number
            result["dispatched_head_sha"] = expected_sha
            # Failure manual-channel относится к отправленному snapshot, а не
            # к новому head, который мог появиться после dispatch.
            publication_sha = expected_sha
        elif requested != MODE_AUTO:
            raise ReviewError(f"unsupported review mode {requested!r}")

        if head_sha_hint and head_sha_hint != head_sha:
            # Событие устарело (PR перезапушен после dispatch). publication_sha
            # уже выбран выше: manual-channel публикует failure на dispatched
            # snapshot, legacy — на актуальный head PR. Diff при этом не читаем.
            raise ReviewError(
                "head SHA mismatch: event says "
                f"{head_sha_hint[:12]}, PR head is {head_sha[:12]}"
            )
        if str(pr.get("state") or "") != "open":
            raise ReviewError(f"PR is not open (state={pr.get('state')})")

        labels = {
            str(item.get("name") or "")
            for item in (pr.get("labels") or [])
            if isinstance(item, dict)
        }
        result["labels"] = sorted(labels)
        mode = (
            MODE_MANUAL_CHANNEL
            if requested == MODE_MANUAL_CHANNEL
            else detect_mode(pr, labels)
        )
        result["mode"] = mode

        files_raw = gh.get_pull_files(repo, pr_number)
        check_changed_files_count(pr, files_raw)
        entries = changed_file_entries(files_raw)
        file_names = [filename for filename, _ in entries]
        previous_names = [previous for _, previous in entries if previous]
        result["files"] = file_names
        result["previous_files"] = previous_names
        body = str(pr.get("body") or "")

        # Immune-пути (verify/, manage-settings/): при immune_review.enabled
        # (default true) жёсткий path-бан снят — результат помечает
        # immune_touch=true и вердикт выносит обязательная панель Harness²
        # (assembleр); при enabled=false — прежний hard ban в
        # check_kernel_files. Конфиг читается/валидируется fail-closed только
        # когда PR реально трогает immune-пути (non-immune PR байт-совместим).
        immune_paths_touched = bool(
            immune_path_offenders(file_names, previous_names)
        )
        immune_review_enabled = False
        if immune_paths_touched:
            try:
                immune_review_enabled = harness2_review.immune_review_enabled()
            except harness2_review.Harness2Error as exc:
                result["verdict"] = "unavailable"
                result["conclusion"] = "failure"
                result["reasons"] = [
                    "reviewer unavailable: invalid review configuration: "
                    f"{exc}"
                ]
                result["unavailable"] = True
                raise _Harness2ConfigAbort() from exc

        # Blob-fallback (kernel-PR#282): файлы без patch (removed/modified)
        # тянутся blob-ами из base и синтезируются в обычные diff-секции.
        # После успешного fallback усечённый diff чанкуется по ПОЛНОМУ
        # тексту (force_full), вместо детерминированного reject'а до LLM.
        # content_complete — доказательство, что источник ревью покрывает
        # весь манифест: без него approve в chunk-пути запрещён.
        blob_fallback_applied = False
        blob_fallback_resolved: frozenset[str] = frozenset()
        blob_fallback_incomplete: frozenset[str] = frozenset()
        content_complete = False
        chunk_diff_source = ""

        def _prepare_review_diff(raw_diff: str) -> tuple[str, bool]:
            """prepare_diff + blob-fallback + детерминированный reject без patch.

            Флаг усечения пишется в result JSON (и дальше в summary check
            run) сразу, до вызова LLM. Если diff усечён, а files API не
            отдал ``patch`` для какого-то файла (binary/too large),
            содержимое removed/modified файла сначала пробуется достать
            blob-ами из base и синтезировать в diff-секции; если fallback
            не удался (404, бинарный, слишком большой blob, cap) — reject
            здесь, независимо от модели (fail-closed, имя файла в причине).
            Малый diff без усечения: blob-fallback тоже пробуется, но его
            ошибка не становится reject'ом (legacy: секция «Binary files
            differ» и манифест видны модели, причина пишется в
            blob_fallback_error); успешный fallback заменяет raw-секции
            покрытых файлов синтезированными (fah-chronicle#128: иначе raw
            oversized-секция без patch ломает chunk-план), остальные секции
            diff'а сохраняются.
            ``content_complete`` вычисляется здесь же: modified info-секция
            (incomplete) не покрывает файл, файл манифеста вне источника
            diff'а тоже; approve при неполном покрытии запрещён.
            """
            nonlocal diff_truncated
            nonlocal blob_fallback_applied
            nonlocal blob_fallback_resolved
            nonlocal blob_fallback_incomplete
            nonlocal content_complete
            nonlocal chunk_diff_source
            missing = files_without_patch(files_raw)
            if missing and not blob_fallback_applied:
                try:
                    synthesized = synthesize_missing_patch_sections(
                        gh,
                        repo=repo,
                        base_ref=str(result.get("base_sha") or ""),
                        head_ref=head_sha,
                        files_raw=files_raw,
                    )
                except ReviewError as exc:
                    if len(raw_diff) > MAX_DIFF_CHARS:
                        # Усечённый diff + недоступное содержимое: прежний
                        # детерминированный reject, имя файла в причине.
                        raise ReviewError(
                            "diff truncated: files API returned no patch "
                            "(binary/too large) for: " + ", ".join(missing)
                            + f"; blob fallback failed: {exc}"
                        ) from exc
                    # Малый diff: файловая секция (например «Binary files
                    # differ») и манифест видны модели; legacy-поведение.
                    result["blob_fallback_error"] = str(exc)[:300]
                    if isinstance(exc, BlobContentError):
                        # Невалидный UTF-8 не маскируется replace'ом: контент
                        # непригоден для ревью и при повторе не появится,
                        # поэтому файлы остаются НЕ покрытыми, а approve
                        # запрещён (fail-closed) даже без усечения diff'а.
                        blob_fallback_incomplete = frozenset(missing)
                        result["blob_fallback_incomplete"] = sorted(
                            blob_fallback_incomplete
                        )
                else:
                    if synthesized.text:
                        # Секции покрытых файлов заменяются синтезированными:
                        # raw diff мог содержать их oversized-секцию (без
                        # patch files API), которая ломала chunk-план.
                        raw_diff = replace_covered_file_sections(
                            raw_diff, synthesized
                        )
                        blob_fallback_applied = True
                        blob_fallback_resolved = frozenset(synthesized.covered)
                        blob_fallback_incomplete = frozenset(
                            synthesized.incomplete
                        )
                        if synthesized.covered:
                            result["blob_fallback_files"] = list(
                                synthesized.covered
                            )
                        if synthesized.incomplete:
                            result["blob_fallback_incomplete"] = list(
                                synthesized.incomplete
                            )
            prepared, truncated = prepare_diff(raw_diff)
            diff_truncated = truncated
            result["diff_truncated"] = truncated
            chunk_diff_source = raw_diff
            if truncated:
                unresolved = [
                    name
                    for name in files_without_patch(files_raw)
                    if name not in blob_fallback_resolved
                ]
                if unresolved:
                    raise ReviewError(
                        "diff truncated: files API returned no patch "
                        "(binary/too large) for: " + ", ".join(unresolved)
                    )
            # Манифест против источника: файл files API без секции в
            # diff'е не ревьюится вообще. info-секция modified-файла
            # (incomplete) покрытием не считается. Оба случая запрещают
            # approve (fail-closed), даже если модель его выдала.
            outside_source = manifest_files_outside_source(file_names, raw_diff)
            if outside_source:
                result["manifest_files_outside_source"] = outside_source
            content_complete = (
                not blob_fallback_incomplete and not outside_source
            )
            result["content_complete"] = content_complete
            return prepared, truncated

        # Сборщик chunk-prompt'ов того же режима: чанкинг не меняет ни
        # контекст (issue/lesson/channel), ни полный манифест файлов — только
        # значение {{DIFF}}. Чанкуются все четыре режима (план
        # mode-independent), но meta-edit/target-register по своим guard'ам
        # меняют ровно один файл, поэтому там план всегда None и работает
        # прежний single-call путь; реально дробятся kernel/manual diff'ы.
        chunk_builder: Callable[[str], str] | None = None

        immune_touch = False

        if mode == "target-register":
            if check_kernel_files(
                file_names, previous_names, immune_review=immune_review_enabled
            ):
                immune_touch = True
                result["immune_touch"] = True
                result["immune_verdict"] = "reject"
            check_target_register_files(pr, file_names, previous_names)
            issue_ref = extract_issue_ref(pr, repo)
            if issue_ref is None:
                raise ReviewError(
                    "target-register PR: cannot determine issue number "
                    "(body must link the repository-creation issue)"
                )
            result["issue"] = issue_ref.number
            result["issue_repo"] = issue_ref.repo
            result["issue_number"] = issue_ref.number
            try:
                issue = gh.get_issue(issue_ref.repo, issue_ref.number)
            except Exception as exc:
                raise ReviewError(
                    "target-register PR: cannot fetch issue "
                    f"{issue_ref.repo}#{issue_ref.number}: {exc}"
                ) from exc
            if str(issue.get("pull_request") or ""):
                raise ReviewError(
                    "target-register PR: "
                    f"{issue_ref.repo}#{issue_ref.number} is a pull request, "
                    "not an issue"
                )
            issue_title = str(issue.get("title") or "")
            issue_body = str(issue.get("body") or "")
            diff = gh.get_pull_diff(repo, pr_number)
            if not diff.strip():
                raise ReviewError("PR diff is empty")
            prepared_diff, is_truncated = _prepare_review_diff(diff)
            alias = _TARGET_REGISTER_BRANCH_RE.fullmatch(
                str(head.get("ref") or "")
            ).group(1)  # detect_mode уже подтвердил формат ветки
            template = (
                prompt_template
                if prompt_template is not None
                else _read_prompt_file(TARGET_REGISTER_PROMPT_PATH)
            )
            prompt = build_target_register_prompt(
                template,
                issue_title=issue_title,
                issue_body=issue_body,
                diff=prepared_diff,
                title=str(pr.get("title") or ""),
                body=body,
                alias=alias,
                files=file_names,
                diff_truncated=is_truncated,
            )

            def chunk_builder(chunk: str) -> str:
                return build_target_register_prompt(
                    template,
                    issue_title=issue_title,
                    issue_body=issue_body,
                    diff=chunk,
                    title=str(pr.get("title") or ""),
                    body=body,
                    alias=alias,
                    files=file_names,
                )
        elif mode == "kernel":
            if check_kernel_files(
                file_names, previous_names, immune_review=immune_review_enabled
            ):
                immune_touch = True
                result["immune_touch"] = True
                result["immune_verdict"] = "reject"
            issue_ref = extract_issue_ref(pr, repo)
            if issue_ref is None:
                raise ReviewError(
                    "kernel PR: cannot determine issue number "
                    "(no issues/<n> link in body and branch is not harness/issue-<n>)"
                )
            result["issue"] = issue_ref.number
            result["issue_repo"] = issue_ref.repo
            result["issue_number"] = issue_ref.number
            try:
                issue = gh.get_issue(issue_ref.repo, issue_ref.number)
            except Exception as exc:
                raise ReviewError(
                    "kernel PR: cannot fetch issue "
                    f"{issue_ref.repo}#{issue_ref.number}: {exc}"
                ) from exc
            if str(issue.get("pull_request") or ""):
                raise ReviewError(
                    "kernel PR: "
                    f"{issue_ref.repo}#{issue_ref.number} is a pull request, "
                    "not an issue"
                )
            issue_title = str(issue.get("title") or "")
            issue_body = str(issue.get("body") or "")
            diff = gh.get_pull_diff(repo, pr_number)
            if not diff.strip():
                raise ReviewError("PR diff is empty")
            prepared_diff, is_truncated = _prepare_review_diff(diff)
            template = (
                prompt_template
                if prompt_template is not None
                else _read_prompt_file(KERNEL_PROMPT_PATH)
            )
            prompt = build_kernel_prompt(
                template,
                issue_title=issue_title,
                issue_body=issue_body,
                diff=prepared_diff,
                title=str(pr.get("title") or ""),
                body=body,
                files=file_names,
                diff_truncated=is_truncated,
            )

            def chunk_builder(chunk: str) -> str:
                return build_kernel_prompt(
                    template,
                    issue_title=issue_title,
                    issue_body=issue_body,
                    diff=chunk,
                    title=str(pr.get("title") or ""),
                    body=body,
                    files=file_names,
                )
        elif mode == MODE_MANUAL_CHANNEL:
            if not file_names:
                raise ReviewError("manual-channel PR has no changed files")
            # Manual-channel тоже не доверяет PR: immune-пути
            # manage-settings/ и verify/ — тот же кодовый guard, что
            # kernel/target-register: hard ban при immune_review.enabled=false,
            # иначе immune_touch=true и обязательная панель Harness².
            if check_kernel_files(
                file_names, previous_names, immune_review=immune_review_enabled
            ):
                immune_touch = True
                result["immune_touch"] = True
                result["immune_verdict"] = "reject"
            diff = gh.get_pull_diff(repo, pr_number)
            if not diff.strip():
                raise ReviewError("manual-channel PR diff is empty")
            # Флаг усечения фиксируем сразу: даже если дальше сработает
            # guard контекста, result/summary честно покажут diff_truncated.
            prepared_diff, is_truncated = _prepare_review_diff(diff)

            # Audit head self-канала (пишется до коммита) не сравниваем с
            # exact head; для не-self блока того же PR расхождение остаётся
            # reject'ом. Exact-head проверка PR выше не ослабляется.
            policy_note = ""
            policy_lines = policy_diff_new_lines(prepared_diff)
            if policy_lines is not None:
                blocking, audit_notes = policy_audit_head_problems(
                    parse_policy_audit_blocks(policy_lines),
                    repo=repo,
                    pr_number=pr_number,
                    head_ref=str((pr.get("head") or {}).get("ref") or ""),
                    exact_head=head_sha,
                )
                if blocking:
                    raise ReviewError(
                        "policy audit head mismatch: " + "; ".join(blocking)
                    )
                policy_note = policy_audit_note_text(audit_notes)
                if audit_notes:
                    result["policy_audit_notes"] = audit_notes

            title = str(pr.get("title") or "").strip()
            issue_title = ""
            issue_body = ""
            if issue_number:
                result["issue"] = issue_number
                try:
                    issue = gh.get_issue(issue_repo, issue_number)
                except Exception as exc:
                    raise ReviewError(
                        "manual-channel: cannot fetch issue "
                        f"{issue_repo}#{issue_number}: {exc}"
                    ) from exc
                if str(issue.get("pull_request") or ""):
                    raise ReviewError(
                        "manual-channel: "
                        f"{issue_repo}#{issue_number} is a pull request, not an issue"
                    )
                issue_title = str(issue.get("title") or "").strip()
                issue_body = str(issue.get("body") or "").strip()
                if not issue_title and not issue_body:
                    raise ReviewError(
                        "manual-channel: issue context is empty; "
                        "reviewer must not guess the task"
                    )
            elif not title or not body.strip():
                # Без явного issue допустимы только title+body PR. Пустой
                # контекст нельзя превращать в approve по догадкам.
                raise ReviewError(
                    "manual-channel without issue context requires non-empty "
                    "PR title and body; reviewer must not guess the task"
                )

            template = (
                prompt_template
                if prompt_template is not None
                else _read_prompt_file(MANUAL_CHANNEL_PROMPT_PATH)
            )
            prompt = build_manual_channel_prompt(
                template,
                channel_id=channel_id,
                issue_title=issue_title,
                issue_body=issue_body,
                issue_repo=issue_repo,
                issue_number=issue_number,
                head_sha=publication_sha,
                files=file_names,
                diff=prepared_diff,
                title=title,
                body=body,
                diff_truncated=is_truncated,
            ) + policy_note

            def chunk_builder(chunk: str) -> str:
                return build_manual_channel_prompt(
                    template,
                    channel_id=channel_id,
                    issue_title=issue_title,
                    issue_body=issue_body,
                    issue_repo=issue_repo,
                    issue_number=issue_number,
                    head_sha=publication_sha,
                    files=file_names,
                    diff=chunk,
                    title=title,
                    body=body,
                ) + policy_note
        else:
            check_meta_edit_files(files_raw)

            lesson_id = parse_lesson_id(body) or ""
            result["lesson_id"] = lesson_id
            if not lesson_id:
                raise ReviewError("PR body does not reference a lesson id")

            ref = result["base_sha"] or "main"
            snapshot_text = gh.get_file_text(repo, "memory/published.json", ref)
            try:
                snapshot = json.loads(snapshot_text)
            except (ValueError, RecursionError) as exc:
                raise ReviewError(f"published snapshot is not valid JSON: {exc}") from exc
            lesson = find_lesson(snapshot, lesson_id)
            if lesson is None:
                raise ReviewError(f"lesson {lesson_id!r} not found in published snapshot")

            diff = gh.get_pull_diff(repo, pr_number)
            if not diff.strip():
                raise ReviewError("PR diff is empty")
            prepared_diff, is_truncated = _prepare_review_diff(diff)

            template = (
                prompt_template
                if prompt_template is not None
                else _read_prompt_file(PROMPT_PATH)
            )
            prompt = build_prompt(
                template,
                lesson=lesson,
                diff=prepared_diff,
                title=str(pr.get("title") or ""),
                body=body,
                files=file_names,
                diff_truncated=is_truncated,
            )

            def chunk_builder(chunk: str) -> str:
                return build_prompt(
                    template,
                    lesson=lesson,
                    diff=chunk,
                    title=str(pr.get("title") or ""),
                    body=body,
                    files=file_names,
                )

        # Только длина prompt'а/чанков — содержимое в диагностику не попадает.
        result["prompt_chars"] = len(prompt)
        # Preflight ключей: потоковый путь резолвит цепочку env-имён потоков
        # (review_streams), legacy-путь по-прежнему требует REVIEW_API_KEY.
        # Unavailable -- только если ни одного живого ключа в цепочке.
        key_plan = _plan_review_keys(stream, fallback_streams, review_api_key)
        if key_plan.error:
            result["verdict"] = "unavailable"
            result["reasons"] = [key_plan.error]
            result["unavailable"] = True
        else:
            try:
                cfg = review_config_from_env(
                    fallback_models=fallback_models,
                    max_attempts=max_attempts,
                    budget_seconds=budget_seconds,
                    llm_timeout=llm_timeout,
                    publish_reserve_seconds=publish_reserve_seconds,
                    preflight_timeout=preflight_timeout,
                )
                primary_stream, entries = _resolve_attempt_chain(
                    model=model,
                    cfg=cfg,
                    stream=stream,
                    fallback_streams=fallback_streams,
                )
                # План чанков зависит от env-настроек (REVIEW_CHUNK_*),
                # поэтому считается в том же try, что и конфиг: мусорный env
                # → unavailable, а не reject. None = прежний single-call путь.
                # Blob-fallback (kernel-PR#282): после успешного покрытия
                # файлов без patch усечённый diff чанкуется по полному
                # тексту (force_full) — approve не блокируется лимитом
                # single-call'а; лимит чанков этого пути — MAX_FORCED_CHUNKS
                # с fail-closed ошибкой при превышении.
                force_chunks = diff_truncated and blob_fallback_applied
                # Immune-touching PR: панель Harness² обязательна, а она
                # исполняется только в single-call ветке (кандидаты+assembleр
                # поверх одного prompt'а) — чанкинг для них не планируем.
                planned_chunks = (
                    plan_diff_chunks(
                        chunk_diff_source or diff,
                        truncated=diff_truncated,
                        threshold=cfg.chunk_threshold_chars,
                        max_chars=cfg.chunk_max_chars,
                        max_chunks=(
                            MAX_FORCED_CHUNKS if force_chunks else cfg.max_chunks
                        ),
                        force_full=force_chunks,
                    )
                    if chunk_builder is not None and not immune_touch
                    else None
                )
                chunk_prompts = [
                    _chunk_prompt(
                        chunk_builder(chunk.text),
                        chunk,
                        manifest=file_names,
                        planned=planned_chunks,
                    )
                    for chunk in (planned_chunks or [])
                ]
            except ReviewError as exc:
                # Мусор в env/явной конфигурации цепочки (включая
                # декларативный список потоков) или чанкинга — fail-closed:
                # ни одного вызова LLM, verdict unavailable, не approve.
                result["verdict"] = "unavailable"
                result["conclusion"] = "failure"
                result["reasons"] = [
                    f"reviewer unavailable: invalid review configuration: {exc}"
                ]
                result["unavailable"] = True
                result["model_chain"] = []
                result["budget_seconds"] = None
                result["model_attempts"] = []
            else:
                # Harness² (fah-verify#77): конфиг схемы читается/валидируется
                # здесь, ДО LLM-вызовов, внутри того же fail-closed try:
                # мусор в секции/REVIEW_HARNESS2_* или в плане (неизвестный
                # поток, нет файла стратегии) — unavailable «invalid review
                # configuration», а не тихий спуск к single-call и не reject.
                # None = схема выключена, single-call путь байт-в-байт прежний.
                try:
                    harness2_plan = harness2_review.enabled_config()
                    if immune_touch:
                        # Панель ОБЯЗАТЕЛЬНА для immune-touching PR даже при
                        # глобально выключенной схеме review.harness2.enabled=false
                        # (и REVIEW_HARNESS2_ENABLED=0): берём секцию как есть,
                        # с полной валидацией; нет секции/мусор — unavailable.
                        harness2_plan = harness2_review.panel_config()
                    if harness2_plan is not None:
                        known_ids = [
                            item.stream_id
                            for item in review_streams.load_streams()
                        ]
                        harness2_plan = harness2_review.validate_plan(
                            harness2_plan, stream_ids=known_ids
                        )
                except harness2_review.Harness2Error as exc:
                    result["verdict"] = "unavailable"
                    result["conclusion"] = "failure"
                    result["reasons"] = [
                        "reviewer unavailable: invalid review configuration: "
                        f"{exc}"
                    ]
                    result["unavailable"] = True
                    result["model_chain"] = []
                    result["budget_seconds"] = None
                    result["model_attempts"] = []
                    result["stream"] = None
                    result["stream_chain"] = []
                else:
                    result["model_chain"] = [name for _sid, name in entries]
                    result["budget_seconds"] = cfg.budget_seconds
                    result["stream"] = primary_stream
                    result["stream_chain"] = list(
                        dict.fromkeys(
                            sid for sid, _name in entries if sid is not None
                        )
                    )
                if result.get("unavailable"):
                    # Harness²-конфиг сломан: ни одного LLM-вызова и без
                    # attempt-записей (префлайт/цикл не запускаются).
                    raise _Harness2ConfigAbort()
                attempts: list[dict[str, Any]] = []
                accepts_timeout = _llm_accepts_timeout(llm)
                # #58: полный текст файла на exact head тянется только при
                # reject'е с явным утверждением об отсутствии символа; кеш
                # общий на весь review (один файл -- один API-вызов).
                file_text_cache: dict[str, str | None] = {}

                def run_unit(text: str) -> dict[str, Any]:
                    return _run_review_unit(
                        text,
                        llm=llm,
                        review_api_key=review_api_key,
                        entries=entries,
                        key_env=key_plan.env,
                        streams=key_plan.streams,
                        key_chain=key_plan.chain,
                        cfg=cfg,
                        review_started=review_started,
                        clock_fn=clock_fn,
                        sleep_fn=sleep_fn,
                        retry_backoff=_retry_backoff,
                        accepts_timeout=accepts_timeout,
                        attempts=attempts,
                    )

                # Preflight доступности кандидатов ДО полного цикла попыток
                # (FIX provider-preflight): короткая проба каждой пары
                # (модель, ключ), мёртвые отсеиваются, чтобы недоступный
                # провайдер не выжигал бюджет attempt-timeout'ами. Все
                # кандидаты мёртвые -- прежний unavailable-путь с явной
                # диагностикой (не тихий reject и не пустой вердикт).
                preflight_reason = ""
                if cfg.preflight_timeout > 0:
                    preflight = _preflight_entries(
                        entries,
                        llm=llm,
                        review_api_key=review_api_key,
                        key_env=key_plan.env,
                        streams=key_plan.streams,
                        cfg=cfg,
                        review_started=review_started,
                        clock_fn=clock_fn,
                        accepts_timeout=accepts_timeout,
                    )
                    attempts.extend(preflight.attempts)
                    if preflight.all_dead:
                        preflight_reason = preflight.reason(
                            total=len(entries),
                            preflight_timeout=cfg.preflight_timeout,
                        )
                    else:
                        # Живые идут в основной цикл в прежнем порядке.
                        entries = list(preflight.live_entries)

                if preflight_reason:
                    result["verdict"] = "unavailable"
                    result["conclusion"] = "failure"
                    result["unavailable"] = True
                    result["reasons"] = [preflight_reason]
                elif chunk_prompts:
                    total = len(chunk_prompts)
                    result["prompt_chars"] = sum(len(text) for text in chunk_prompts)
                    result["chunks"] = total
                    outcomes: list[ChunkOutcome] = []
                    last_model = ""
                    last_stream: int | None = None
                    for index, chunk_prompt in enumerate(chunk_prompts, start=1):
                        # Каждый chunk-call берёт timeout
                        # min(llm_timeout, remaining - publish_reserve) на
                        # общих часах review: бюджет не дублируется на чанк.
                        # #58: reject с опровергнутым полным файлом
                        # утверждением об отсутствии символа переспрашивается
                        # один раз с доказательством.
                        chunk = (planned_chunks or [])[index - 1]
                        unit = _review_with_absence_retry(
                            chunk_prompt,
                            run=run_unit,
                            files=chunk.files,
                            diff_text=chunk.text,
                            gh=gh,
                            repo=repo,
                            ref=publication_sha,
                            cache=file_text_cache,
                        )
                        if unit["model"]:
                            last_model = str(unit["model"])
                        if unit["stream"] is not None:
                            last_stream = unit["stream"]
                        outcomes.append(
                            ChunkOutcome(
                                index=index,
                                total=total,
                                verdict=str(unit["verdict"]),
                                reasons=tuple(str(r) for r in unit["reasons"]),
                                model=str(unit["model"]),
                            )
                        )
                        # Early-stop только на reject: approve НЕ
                        # короткозамыкается (все чанки ревьюятся), а
                        # unavailable продолжается ради reject в позднем
                        # чанке (reject приоритетнее). После исчерпания
                        # бюджета остаток станет unavailable без вызовов.
                        # auth/non-stream fatal классы не перебирают
                        # модели/потоки и не повторяются на следующем чанке.
                        if unit["verdict"] == "reject" or unit.get("auth_failed"):
                            break
                    if last_model:
                        result["model"] = last_model
                    if last_stream is not None:
                        result["verdict_stream"] = last_stream
                    result["chunk_outcomes"] = [
                        {
                            "index": item.index,
                            "verdict": item.verdict,
                            "reason": (
                                item.reasons[0] if item.reasons else ""
                            )[:MAX_REASON_CHARS],
                        }
                        for item in outcomes
                    ]
                    table = _chunk_table(outcomes)
                    aggregate = aggregate_chunk_outcomes(outcomes)
                    if aggregate == "reject":
                        details = [
                            f"chunk {item.index}/{item.total}: {reason}"
                            for item in outcomes
                            if item.verdict == "reject"
                            for reason in item.reasons[:1]
                        ]
                        result["verdict"] = "reject"
                        result["conclusion"] = "failure"
                        result["reasons"] = [table] + (
                            details or ["diff chunking: reject"]
                        )
                    elif aggregate == "unavailable":
                        details = [
                            "chunk "
                            f"{item.index}/{item.total}: "
                            + (item.reasons[0] if item.reasons else "no verdict")
                            for item in outcomes
                            if item.verdict == "unavailable"
                        ]
                        result["verdict"] = "unavailable"
                        result["conclusion"] = "failure"
                        result["unavailable"] = True
                        result["reasons"] = [
                            table,
                            "reviewer unavailable: chunk review incomplete: "
                            + ("; ".join(details[:MAX_REASONS]) or "no chunk verdict"),
                        ]
                    else:
                        if not content_complete:
                            # Риск 1: approve в chunk-пути требует
                            # доказанного content_complete, а не голого
                            # aggregate/finalize: info-секция modified-
                            # файла или файл манифеста вне источника не
                            # покрыты ревью. Removed-кейс (полный base
                            # контент) content_complete не ломает.
                            blocked = sorted(
                                set(blob_fallback_incomplete)
                                | set(
                                    result.get(
                                        "manifest_files_outside_source"
                                    ) or []
                                )
                            )
                            result["verdict"] = "reject"
                            result["conclusion"] = "failure"
                            result["reasons"] = [
                                table,
                                "diff chunking: approve blocked: incomplete "
                                "content coverage"
                                + (
                                    ": " + ", ".join(blocked)
                                    if blocked
                                    else ""
                                ),
                            ]
                        else:
                            result["verdict"] = "approve"
                            result["conclusion"] = "success"
                            result["reasons"] = [
                                table,
                                f"diff chunking: all {total} chunks approve",
                            ]
                else:
                    # #58: тот же один retry для single-call пути; кандидаты --
                    # файлы показанного (prepared) diff'а.
                    if harness2_plan is not None:
                        # Harness² (fah-verify#77): N кандидатов параллельно +
                        # assembler поверх ТОГО ЖЕ single-call механизма.
                        # Деградация/assembler-мёртв/все-мертвы решает
                        # движок; покрывающие финализаторы применяются ниже
                        # как к обычному вердикту.
                        unit = harness2_review.run_harness2_review(
                            harness2=harness2_plan,
                            base_prompt=prompt,
                            run_for=_harness2_run_for(
                                llm=llm,
                                review_api_key=review_api_key,
                                key_env=key_plan.env,
                                streams=key_plan.streams,
                                key_chain=key_plan.chain,
                                cfg=cfg,
                                review_started=review_started,
                                clock_fn=clock_fn,
                                sleep_fn=sleep_fn,
                                retry_backoff=_retry_backoff,
                                accepts_timeout=accepts_timeout,
                            ),
                            cfg=cfg,
                            review_started=review_started,
                            clock_fn=clock_fn,
                            attempts=attempts,
                        )
                    else:
                        unit = _review_with_absence_retry(
                            prompt,
                            run=run_unit,
                            files=file_names,
                            diff_text=prepared_diff,
                            gh=gh,
                            repo=repo,
                            ref=publication_sha,
                            cache=file_text_cache,
                        )
                    if unit["verdict"] == "unavailable":
                        # Ни одна модель не дала вердикта — fail-closed.
                        result["verdict"] = "unavailable"
                        result["conclusion"] = "failure"
                        result["unavailable"] = True
                        result["verdict_stream"] = unit["stream"]
                        result["reasons"] = list(unit["reasons"])
                    else:
                        result["model"] = str(unit["model"]) or result["model"]
                        result["verdict_stream"] = unit["stream"]
                        verdict = str(unit["verdict"])
                        finalized = finalize_coverage_verdict(
                            verdict,
                            truncated=diff_truncated,
                            content_complete=content_complete,
                        )
                        if finalized != verdict:
                            # Fail-closed контракт покрытия: approve запрещён
                            # при усечённом diff или неполном покрытии, даже
                            # если модель его всё равно выдала (prompt-
                            # инжекция или ошибка модели не должны открывать
                            # непоказанный хвост).
                            blocked = sorted(
                                set(blob_fallback_incomplete)
                                | set(
                                    result.get(
                                        "manifest_files_outside_source"
                                    )
                                    or []
                                )
                            )
                            if diff_truncated:
                                reason = (
                                    "diff truncated: approve запрещён при "
                                    "усечённом diff"
                                )
                            else:
                                reason = (
                                    "content incomplete: approve запрещён "
                                    "(info-section не покрывает файл или "
                                    "файл манифеста вне diff-источника)"
                                )
                                if blocked:
                                    reason += ": " + ", ".join(blocked)
                            result["verdict"] = "reject"
                            result["conclusion"] = "failure"
                            result["reasons"] = [reason]
                        else:
                            result["verdict"] = verdict
                            result["reasons"] = list(unit["reasons"])
                            result["conclusion"] = (
                                "success" if verdict == "approve" else "failure"
                            )
                    if unit.get("harness2") is not None:
                        # Audit-блок Harness² (fah-verify#77): кандидаты,
                        # assembler, согласие и флаг деградации — в result JSON.
                        result["harness2"] = unit["harness2"]
                        result["degraded"] = bool(unit.get("degraded"))
                    if immune_touch:
                        # immune_verdict (approve/reject) — вердикт assembler'а
                        # панели, привязанный к exact head (check run публикуется
                        # на нём же). Approve только когда панель не деградировала,
                        # assembler сам дал approve, и финальный вердикт (после
                        # coverage-финализатора) — approve. Всё прочее — reject
                        # (fail-closed: degraded/unavailable/усечение не approve).
                        assembler_verdict = ""
                        h2_block = unit.get("harness2")
                        if isinstance(h2_block, dict):
                            assembler = h2_block.get("assembler")
                            if isinstance(assembler, dict):
                                assembler_verdict = str(
                                    assembler.get("verdict") or ""
                                )
                        panel_approve = (
                            result.get("verdict") == "approve"
                            and not unit.get("degraded")
                            and str(unit.get("verdict") or "") == "approve"
                            and assembler_verdict == "approve"
                        )
                        result["immune_verdict"] = (
                            "approve" if panel_approve else "reject"
                        )
                result["model_attempts"] = attempts
    except _Harness2ConfigAbort:
        # Вердикт unavailable уже записан: публикация идёт как есть.
        pass
    except ReviewError as exc:
        result["verdict"] = "reject"
        result["conclusion"] = "failure"
        result["reasons"] = [str(exc)]

    # Re-check exact head непосредственно перед публикацией: между чтением
    # PR и публикацией вердикта head мог измениться (TOCTOU) — approve/reject
    # относятся только к отревьюенному head. При расхождении вердикт
    # инвалидируется (failure), а legacy-публикация идёт на актуальный head,
    # чтобы stale success не мог закрыть гейт; manual-channel по контракту
    # публикует failure на dispatched snapshot.
    try:
        fresh_pr = gh.get_pull(repo, pr_number)
        fresh_sha = str((fresh_pr.get("head") or {}).get("sha") or "")
    except Exception as exc:  # noqa: BLE001 — head не подтверждён: fail-closed
        fresh_sha = ""
        result["head_recheck_error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
    if fresh_sha != head_sha:
        result["head_recheck"] = {"reviewed": head_sha, "current": fresh_sha}
        result["verdict"] = "reject"
        result["conclusion"] = "failure"
        if result.get("immune_touch"):
            result["immune_verdict"] = "reject"
        result["reasons"] = [
            "head changed during review: "
            f"reviewed {head_sha[:12]}, current {fresh_sha[:12] or 'unavailable'}; "
            "the verdict is not valid for the current head"
        ]
        if requested_mode != MODE_MANUAL_CHANNEL and fresh_sha:
            publication_sha = fresh_sha

    return _publish(
        gh,
        repo=repo,
        pr_number=pr_number,
        head_sha=publication_sha,
        result=result,
        run_url=run_url,
    )


def post_failure_check(
    gh: GitHub,
    *,
    repo: str,
    head_sha: str,
    reason: str,
    pr_number: int | None = None,
    run_url: str = "",
    mode: str = MODE_AUTO,
    channel_id: str = "",
    issue_repo: str = "",
    issue_number: int = 0,
    diff_truncated: bool = False,
) -> dict[str, Any]:
    """Fail-closed fallback: check run ``failure`` + комментарий (если можно)."""
    result: dict[str, Any] = {
        "repo": repo,
        "pr": pr_number,
        "verdict": "unavailable",
        "conclusion": "failure",
        "reasons": [reason],
        "lesson_id": "",
        "issue": issue_number or None,
        "issue_repo": issue_repo,
        "issue_number": issue_number,
        "channel_id": channel_id,
        "mode": mode,
        "head_sha": head_sha,
        "diff_truncated": bool(diff_truncated),
        "check_posted": False,
        "comment_posted": False,
        "model_attempts": [],
        "prompt_chars": 0,
    }
    if pr_number:
        body = format_comment(
            verdict="unavailable",
            reasons=[reason],
            lesson_id=channel_id,
            head_sha=head_sha,
            run_url=run_url,
            mode=mode,
        )
        try:
            gh.comment(repo, pr_number, body)
            result["comment_posted"] = True
        except Exception as exc:  # noqa: BLE001
            print(f"meta_review: cannot comment PR #{pr_number}: {exc}", file=sys.stderr)
            result["comment_error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
    gh.create_check_run(
        repo,
        head_sha,
        conclusion="failure",
        title="meta-review: reviewer unavailable",
        summary=(
            f"diff_truncated: {str(bool(diff_truncated)).lower()}\n\n"
            f"prompt_chars: 0\n\n"
            f"model_attempts:\n- (none)\n\n"
            f"{reason}"
        ),
        details_url=run_url,
    )
    result["check_posted"] = True
    return result


_OUTPUT_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]*$")


def _write_output(name: str, value: str) -> None:
    """Записать step output без инъекций.

    ``$GITHUB_OUTPUT`` — построчный файл: перевод строки в имени/значении
    позволил бы подделать соседние outputs (например ``check_posted``).
    Недопустимое имя/значение не пишется вовсе (fail-closed: workflow
    увидит отсутствие output и сработает fallback).
    """
    output_path = os.environ.get("GITHUB_OUTPUT")
    if not output_path:
        return
    text = str(value)
    if not _OUTPUT_NAME_RE.fullmatch(name) or "\n" in text or "\r" in text:
        print(
            f"meta_review: refusing unsafe GITHUB_OUTPUT {name}={text!r}",
            file=sys.stderr,
        )
        return
    try:
        fd = os.open(
            output_path,
            os.O_WRONLY | os.O_APPEND | os.O_CREAT | _NOFOLLOW | getattr(os, "O_NONBLOCK", 0),
            0o644,
        )
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise OSError(errno.EINVAL, "GITHUB_OUTPUT is not a regular file")
            with os.fdopen(fd, "a", encoding="utf-8") as fh:
                fd = -1
                fh.write(f"{name}={text}\n")
        finally:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
    except OSError as exc:
        print(f"meta_review: cannot write GITHUB_OUTPUT: {exc}", file=sys.stderr)


def _write_result(path: str | None, result: dict[str, Any]) -> None:
    if not path:
        return
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    text = _replace_lone_surrogates(
        json.dumps(result, ensure_ascii=False, indent=2)
    )
    fd = os.open(
        target,
        os.O_WRONLY | os.O_CREAT | os.O_TRUNC | _NOFOLLOW | getattr(os, "O_NONBLOCK", 0),
        0o644,
    )
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(errno.EINVAL, f"{target.name} is not a regular file")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fd = -1
            fh.write(text + "\n")
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


# Поля попыток, которые пишутся только в artifact JSON (--out): stdout шага
# попадает в лог Actions, видимый всему репозиторию, и диагностика
# исключений туда не дублируется.
_ARTIFACT_ONLY_ATTEMPT_FIELDS = ("finish_reason", "error_detail")


def _stdout_result(result: dict[str, Any]) -> dict[str, Any]:
    """Копия результата для stdout без artifact-only полей model_attempts.

    ``finish_reason``/``error_detail`` остаются в artifact JSON, который
    пишется через ``_write_result``; исходный result не мутируется.
    """
    view = dict(result)
    attempts = view.get("model_attempts")
    if isinstance(attempts, list):
        view["model_attempts"] = [
            {
                key: value
                for key, value in entry.items()
                if key not in _ARTIFACT_ONLY_ATTEMPT_FIELDS
            }
            if isinstance(entry, dict)
            else entry
            for entry in attempts
        ]
    return view


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, help="owner/<work-repo>")
    parser.add_argument("--pr", type=int, default=0, help="номер PR")
    parser.add_argument("--head-sha", default="", help="ожидаемый head SHA PR")
    parser.add_argument(
        "--mode",
        choices=(MODE_AUTO, MODE_MANUAL_CHANNEL),
        default=MODE_AUTO,
        help=(
            "режим ревью; manual-channel включается только явно, "
            "auto сохраняет meta-edit/kernel/target-register semantics"
        ),
    )
    parser.add_argument(
        "--channel-id",
        default="",
        help="строгий id manual-channel (обязателен в этом режиме)",
    )
    parser.add_argument(
        "--issue-repo",
        default="",
        help="owner/name репозитория issue для manual-channel",
    )
    parser.add_argument(
        "--issue-number",
        type=int,
        default=0,
        help="номер issue для manual-channel",
    )
    parser.add_argument("--run-url", default="", help="ссылка на прогон workflow")
    parser.add_argument("--out", default="", help="куда писать JSON-результат")
    parser.add_argument("--model", default=os.environ.get("REVIEW_MODEL", DEFAULT_MODEL))
    parser.add_argument(
        "--stream",
        default=os.environ.get("REVIEW_STREAM", ""),
        help=(
            "номер потока ревью (декларативный список review_streams); "
            "пусто — legacy-цепочка из --model/REVIEW_FALLBACK_MODELS"
        ),
    )
    parser.add_argument(
        "--fallback-streams",
        default=os.environ.get("REVIEW_FALLBACK_STREAMS", ""),
        help=(
            "comma-list разрешённых fallback-потоков (пусто — все остальные "
            "потоки по возрастанию номеров)"
        ),
    )
    parser.add_argument(
        "--skip-existing",
        action="store_true",
        help=(
            "T133 PR-V1: переиспользовать completed success meta-review на "
            "exact head SHA с тем же base SHA (поток и бюджет не расходуются); "
            "сбой чтения check-runs -- fail-closed"
        ),
    )
    parser.add_argument(
        "--check-only",
        action="store_true",
        help=(
            "вместе с --skip-existing: только записать решение "
            "(skip/reason) в GITHUB_OUTPUT/--out, ревью не запускать"
        ),
    )
    parser.add_argument(
        "--verify-repo",
        default=os.environ.get("VERIFY_REPO", ""),
        help=(
            "owner/name репозитория ревьюера для проверки details_url "
            "check run'а (fah-verify); пусто -- проверка URL не выполняется"
        ),
    )
    parser.add_argument(
        "--reviewer-app-id",
        type=int,
        default=os.environ.get("EXPECTED_REVIEWER_APP_ID") or 0,
        help=(
            "id reviewer App: reuse засчитывается только его check run'ам "
            "(default: env EXPECTED_REVIEWER_APP_ID)"
        ),
    )
    parser.add_argument(
        "--post-failure",
        action="store_true",
        help="fallback-режим: поставить failure check run без ревью",
    )
    parser.add_argument("--reason", default="meta-review did not complete")
    args = parser.parse_args(argv)

    try:
        args.repo = validate_repo_full_name(args.repo, field="--repo")
    except ReviewError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if args.pr < 0:
        print("error: --pr must be a positive number", file=sys.stderr)
        return 2
    if args.head_sha and not _EXACT_SHA_RE.fullmatch(args.head_sha):
        print(
            "error: --head-sha must be an exact 40-character lowercase SHA",
            file=sys.stderr,
        )
        return 2
    if args.check_only and not args.skip_existing:
        print("error: --check-only requires --skip-existing", file=sys.stderr)
        return 2
    verify_repo = str(args.verify_repo or "")
    if verify_repo:
        try:
            verify_repo = validate_repo_full_name(verify_repo, field="--verify-repo")
        except ReviewError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2

    token = os.environ.get("GH_TOKEN", "").strip()
    if not token:
        print("error: GH_TOKEN is required", file=sys.stderr)
        return 2
    gh = GitHub(token)
    review_api_key = os.environ.get("REVIEW_API_KEY", "")

    if args.post_failure:
        if not args.head_sha:
            print("error: --head-sha is required for --post-failure", file=sys.stderr)
            return 2
        try:
            result = post_failure_check(
                gh,
                repo=args.repo,
                head_sha=args.head_sha,
                reason=args.reason,
                pr_number=args.pr or None,
                run_url=args.run_url,
                mode=args.mode,
                channel_id=args.channel_id,
                issue_repo=args.issue_repo,
                issue_number=args.issue_number,
            )
        except Exception as exc:  # noqa: BLE001
            print(
                f"meta_review: cannot post fallback check run: {exc}", file=sys.stderr
            )
            return 2
        _write_result(args.out, result)
        _write_output("check_posted", "true")
        _write_output("conclusion", "failure")
        print(json.dumps(_stdout_result(result), ensure_ascii=False))
        return 0

    if not args.pr:
        print("error: --pr is required", file=sys.stderr)
        return 2

    reuse: ReuseDecision | None = None
    if args.skip_existing:
        if args.reviewer_app_id <= 0:
            print(
                "error: --skip-existing requires a positive --reviewer-app-id "
                "(or EXPECTED_REVIEWER_APP_ID)",
                file=sys.stderr,
            )
            return 2
        try:
            reuse = reuse_decision_for_pull(
                gh,
                repo=args.repo,
                pr_number=args.pr,
                head_sha_hint=args.head_sha,
                verify_repo=verify_repo,
                reviewer_app_id=args.reviewer_app_id,
            )
        except Exception as exc:  # noqa: BLE001 -- fail-closed без skip
            # Ни «нет прогона» (тихое ревью), ни «есть» (тихий skip):
            # решение неизвестно -- явный отказ. Workflow fallback публикует
            # failure check run, merger применяет retry-класс unavailable.
            print(
                "meta_review: reviewer unavailable: cannot determine existing "
                f"{CHECK_RUN_NAME} check runs: {type(exc).__name__}: {str(exc)[:200]}",
                file=sys.stderr,
            )
            return 2
        reused_run = reuse.check_run or {}
        print(
            "meta_review: reuse decision "
            f"skip={'true' if reuse.skip else 'false'} "
            f"reason={_safe_output_reason(reuse.reason)} "
            f"head={reuse.head_sha or 'unknown'} "
            f"base={reuse.base_sha or 'unknown'} "
            f"check_id={_check_run_id(reused_run) or 'none'} "
            f"app={_check_run_app_id(reused_run) or 'none'}"
        )
        if args.check_only:
            # Только решение: ревью не запускается, поток не занимается.
            _write_output("skip", "true" if reuse.skip else "false")
            _write_output("reason", _safe_output_reason(reuse.reason))
            decision_result = {
                "repo": args.repo,
                "pr": args.pr,
                "skip": reuse.skip,
                "reason": reuse.reason,
                "head_sha": reuse.head_sha,
                "base_sha": (
                    reuse.base_sha
                    if _EXACT_SHA_RE.fullmatch(reuse.base_sha or "")
                    else ""
                ),
                "reused_check_run_id": _check_run_id(reused_run) or None,
            }
            _write_result(args.out, decision_result)
            print(json.dumps(decision_result, ensure_ascii=False))
            return 0
        if reuse.skip:
            result = {
                "repo": args.repo,
                "pr": args.pr,
                "verdict": "skipped",
                "conclusion": "success",
                "reasons": [
                    "existing completed meta-review success on exact head SHA "
                    f"{reuse.head_sha} with matching base SHA {reuse.base_sha} "
                    f"(check id {_check_run_id(reused_run)}); new review was "
                    "not started: review stream and budget are not used"
                ],
                "lesson_id": "",
                "issue": args.issue_number or None,
                "issue_repo": args.issue_repo,
                "issue_number": args.issue_number,
                "channel_id": args.channel_id,
                "mode": args.mode,
                "head_sha": reuse.head_sha,
                "base_sha": reuse.base_sha,
                "diff_truncated": False,
                # Check на exact SHA уже существует (переиспользован):
                # fallback failure check run не должен публиковать второй,
                # пустой failure поверх валидного success.
                "check_posted": True,
                "comment_posted": False,
                "skipped": True,
                "skip_reason": reuse.reason,
                "reused_check_run_id": _check_run_id(reused_run),
                "model_chain": [],
                "stream": None,
                "stream_chain": [],
                "budget_seconds": None,
                "model_attempts": [],
                "prompt_chars": 0,
            }
            _write_output("skip", "true")
            _write_output("check_posted", "true")
            _write_output("conclusion", "success")
            _write_result(args.out, result)
            print(json.dumps(_stdout_result(result), ensure_ascii=False))
            return 0
        _write_output("skip", "false")

    try:
        result = review_pull(
            gh,
            repo=args.repo,
            pr_number=args.pr,
            head_sha_hint=args.head_sha,
            review_api_key=review_api_key,
            model=args.model,
            run_url=args.run_url,
            requested_mode=args.mode,
            channel_id=args.channel_id,
            issue_repo=args.issue_repo,
            issue_number=args.issue_number,
            stream=args.stream,
            fallback_streams=args.fallback_streams,
        )
    except Exception as exc:  # noqa: BLE001 — любой сбой = failure, не success
        reason = f"reviewer unavailable: {type(exc).__name__}: {str(exc)[:300]}"
        print(f"meta_review: {reason}", file=sys.stderr)
        result = {
            "repo": args.repo,
            "pr": args.pr,
            "verdict": "unavailable",
            "conclusion": "failure",
            "reasons": [reason],
            "lesson_id": "",
            "issue": args.issue_number or None,
            "issue_repo": args.issue_repo,
            "issue_number": args.issue_number,
            "channel_id": args.channel_id,
            "mode": args.mode,
            "head_sha": args.head_sha,
            "diff_truncated": False,
            "check_posted": False,
            "comment_posted": False,
            "error": reason,
            "model_chain": [],
            "stream": None,
            "stream_chain": [],
            "budget_seconds": None,
            "model_attempts": [],
            "prompt_chars": 0,
        }
        if args.head_sha:
            try:
                fallback = post_failure_check(
                    gh,
                    repo=args.repo,
                    head_sha=args.head_sha,
                    reason=reason,
                    pr_number=args.pr,
                    run_url=args.run_url,
                    mode=args.mode,
                    channel_id=args.channel_id,
                    issue_repo=args.issue_repo,
                    issue_number=args.issue_number,
                )
                result["check_posted"] = fallback["check_posted"]
                result["comment_posted"] = fallback["comment_posted"]
            except Exception as fallback_exc:  # noqa: BLE001
                print(
                    f"meta_review: cannot post fallback check run: {fallback_exc}",
                    file=sys.stderr,
                )
        _write_output("check_posted", "true" if result["check_posted"] else "false")
        _write_output("conclusion", "failure")
        _write_result(args.out, result)
        print(json.dumps(_stdout_result(result), ensure_ascii=False))
        return 2

    _write_output("check_posted", "true" if result.get("check_posted") else "false")
    _write_output("conclusion", str(result.get("conclusion") or "failure"))
    _write_result(args.out, result)
    print(json.dumps(_stdout_result(result), ensure_ascii=False))
    # Non-zero при любом вердикте кроме approve: failure check run не должен
    # выглядеть как успешный прогон workflow.
    return 0 if result.get("conclusion") == "success" else 1


if __name__ == "__main__":
    raise SystemExit(main())
