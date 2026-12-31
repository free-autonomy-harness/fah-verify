#!/usr/bin/env python3
"""Декларативный список параллельных потоков ревью (streams) meta-review.

Единый источник правды схемы владельца (2026-12-17, канон T43/UVA-12;
SubQ-поток добавлен по предложению владельца 2026-12-18): потоки
распределяют одновременные meta-review по разным моделям. Сам список
декларативен и живёт в ``fah.config.yml`` (``review.streams``); ниже —
текущая схема владельца:

- Потоки 1–4 и 6: ``nvidia/nemotron-3-ultra-550b-a55b`` — единая
  NVIDIA-модель харнеса (владелец 2026-12-22: качество ниже
  minimax/inkling/glm, но она всегда работает); поток 5 — резерв-роутер
  ``freellmapi/auto`` (``FREELLMAPI_KEY``, base URL из
  ``HARNESS_FREELLMAPI_BASE_URL``). glm в потоках не используется;
  запрет glm как модели OpenCode-субагентов остаётся (другой контур).
  deepseek/mistral dormant (deepseek — только декларативно через
  ``CHEAPLLM_API_KEY`` с graceful skip без секрета; mistral на NVIDIA
  мёртв, HTTP 410, и не воскрешается). Поток 4 объявлен с
  ``key_env: NVIDIA_API_KEY_2`` (lease/ёмкость), поток 5 — с
  ``FREELLMAPI_KEY``, остальные — с ``REVIEW_API_KEY``; вызов LLM идёт с
  ключом потока, а при его отсутствии/401 — со следующим живым ключом
  цепочки.

Мульти-ключ (канон MULTI_KEY_SUPPORT 2026-12-19): поток несёт ЯВНЫЙ
``key_env`` — имя env-переменной со своим ключом. Если ``key_env`` не задан,
ключ выбирается по маршруту: модели с префиксом ``subq/`` идут на
``SUBQ_API_KEY``, остальные — на ``REVIEW_API_KEY``. Отсутствующий ключ
НИКОГДА не подменяется чужим (``KeyUnavailableError``, fail-closed); при
401 одного ключа цепочка переходит на следующий живой ключ
(``next_live_key``). Значения ключей не возвращаются и не логируются:
наружу отдаются только имена. Явный ``key_env`` обязан принадлежать
провайдеру моделей потока: смешанный поток (NVIDIA+SubQ модели) и
``SUBQ_API_KEY`` у NVIDIA-модели отклоняются fail-closed
(``StreamConfigError``), чтобы чужой секрет не ушёл на другой endpoint.

Список потоков декларативен: ``review.streams`` в ``fah.config.yml``
(env ``REVIEW_STREAMS`` — явный JSON-override). Число потоков не
хардкодится. Лимит ключа тоже декларативен: ``providers.<name>.limit``
(единое имя, O 2026-12-19), env-override ``HARNESS_KEY_LIMIT_<PROVIDER>``:
слоты = сумма лимитов живых ключей, а не магическая константа.

Свободный SubQ-поток при выборе предпочтительнее lowest-numbered
(безлимитный провайдер не делит ключ с NVIDIA-очередями) — см.
``select_stream``; занят SubQ — работает прежнее lowest-free правило.

Правило выбора (канон UVA-12): берётся lowest-numbered СВОБОДНЫЙ поток;
**исчерпание всех потоков — явная ошибка** (``StreamCapacityError``,
fail-closed), а не общий занятый поток.

Резервирование (lease) — детерминированная схема по ФАКТИЧЕСКИ занятым
id потоков, без аппроксимаций:

- каждый активный meta-review прогон держит check run
  ``meta-review-stream-lease`` (статус in_progress) с номером потока в
  заголовке на ЗАКРЕПЛЁННОМ anchor-коммите fah-verify
  (``LEASE_ANCHOR_SHA`` — первый коммит репозитория: не дрейфует при
  движении main, leases всегда перечислимы одним запросом);
- «занято» = существует активная lease с этим номером потока (status
  queued/in_progress и created_at внутри TTL — умерший прогон не держит
  поток дольше ``LEASE_TTL_SECONDS``);
- гонка двух прогонов разрешается детерминированно по id check run:
  побеждает меньший id (создан раньше); проигравший завершает свою lease
  и берёт следующий свободный поток (``resolve_lease_race``);
- payload-поток от dispatcher'а — предпочтение, а не авторитет: ревьюер
  берёт lowest free по свежим lease'ам (аудит ``stream_source``);
  исключение — ручной workflow_dispatch с явным inputs.stream:
  ``force_stream`` авторитетен (``stream_source=forced``), занят/
  неизвестен — явная ошибка без подмены другим потоком;
- выбор потока выполняет и dispatcher (best-effort, fail-soft при ошибке
  API), и ревьюер (авторитетно, fail-closed: нельзя ни промолчать о
  занятости, ни занять чужой поток).

Fail-closed: невалидный конфиг (дубликаты, мусорные model id, пустой
список) — ``StreamConfigError``; исчерпание потоков —
``StreamCapacityError``; молчаливых default'ов и shared-потоков нет.
"""
from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import stat
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence


class StreamConfigError(RuntimeError):
    """Невалидная конфигурация потоков: fail-closed, без молчаливых default'ов."""


class StreamCapacityError(StreamConfigError):
    """Все потоки ревью заняты: явная fail-closed ошибка выбора (канон UVA-12)."""


class KeyUnavailableError(StreamConfigError):
    """Ключ потока отсутствует: fail-closed, чужой ключ не подставляется."""


class LeasePayloadError(StreamConfigError):
    """Мусорный payload lease check-runs: явный отказ вместо тихого выбора.

    Наследуется от ``StreamConfigError``, чтобы CLI и вызывающие получали
    документированный fail-closed отказ (exit 2 / verdict unavailable), а
    не неожиданный ``TypeError``/``KeyError``.
    """


# Тот же синтаксис model id, что в meta_review._MODEL_NAME_RE: сегменты
# [A-Za-z0-9][A-Za-z0-9._-]* через "/", пробелы/кавычки/shell-символы/".."
# запрещены.
_MODEL_NAME_RE = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9._-]*(?:/[A-Za-z0-9][A-Za-z0-9._-]*)*$"
)
_MAX_MODEL_NAME_CHARS = 128
_MAX_MODELS_PER_STREAM = 8
_STREAMS_ENV = "REVIEW_STREAMS"

# ------------------------------------------------------- keys (multi-key)
# Корневой декларативный конфиг репозитория: список потоков и лимиты
# ключей. Путь от файла модуля, а не от cwd: тесты и workflow не зависят
# от рабочей директории.
CONFIG_PATH = Path(__file__).resolve().parents[1] / "fah.config.yml"
# Потолок чтения декларативного fah.config.yml: реальный файл ~10 КБ; 256 КиБ
# с большим запасом выровнен с MAX_MANIFEST_BYTES из module_manifest.py
# ядра (YAML-манифесты). Читаем limit + 1 байт; превышение/симлинк/
# не-regular — StreamConfigError (fail-closed).
MAX_CONFIG_BYTES = 256 * 1024
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)


def _read_config_text(path: Path, limit: int) -> str:
    """Прочитать обычный UTF-8 файл конфига без следования симлинку."""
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
    return raw.decode("utf-8")
# Явное env-имя ключа: ASCII uppercase + цифры/подчёркивания. Мусорные
# имена в конфиге потока — fail-closed (это явная настройка, а не discovery).
_KEY_ENV_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")
_MAX_KEY_ENV_CHARS = 128
# Allowlist владельца для нумерованных ключей провайдера: 1..16
# (MULTI_KEY_SUPPORT). Верхняя граница — это allowlist имён, а не ёмкость:
# ёмкость считается по живым ключам ниже.
_KEY_INDEX_MAX = 16
# Стартовый индекс нумерации семейства декларативен:
# ``providers.<name>.key_index_start``. Default 1 (NVIDIA: ``_1`` легитимен,
# Q1/Q2); SubQ объявляет 2 (``SUBQ_API_KEY`` = ключ 1, ``SUBQ_API_KEY_2..16``;
# ``SUBQ_API_KEY_1`` не существует и игнорируется как мусор).
_KEY_INDEX_START_DEFAULT = 1
# Жёсткий канонический минимум нумерации по семейству: SUBQ_API_KEY_1 не
# существует (SUBQ_API_KEY = ключ 1). Декларативный key_index_start может
# поднять старт, но не опустить ниже канона - иначе забытый start_index
# вернёт мусорный _1 в ёмкость.
_KEY_INDEX_MIN = {"SUBQ_API_KEY": 2}
# Дефолт ключа по маршруту, если поток не задал key_env явно.
REVIEW_KEY_ENV = "REVIEW_API_KEY"
SUBQ_KEY_ENV = "SUBQ_API_KEY"
# Единое имя env-override лимита провайдера (O 2026-12-19):
# HARNESS_KEY_LIMIT_<PROVIDER>; источник истины — providers.<p>.limit.
_KEY_LIMIT_ENV_PREFIX = "HARNESS_KEY_LIMIT_"
_SUBQ_MODEL_PREFIX = "subq/"
# OpenAI-compatible роутер FreeLLMAPI: модель ``freellmapi/<id>`` (резерв —
# ``freellmapi/auto``), ключ -- FREELLMAPI_KEY, endpoint -- env
# HARNESS_FREELLMAPI_BASE_URL (default документирован в meta_review/README).
FREELLMAPI_KEY_ENV = "FREELLMAPI_KEY"
_FREELMAPI_MODEL_PREFIX = "freellmapi/"
_ROUTE_KEY_ENV = {
    "subq": SUBQ_KEY_ENV,
    "nvidia": REVIEW_KEY_ENV,
    "freellmapi": FREELLMAPI_KEY_ENV,
}

# ---------------------------------------------------------------- leases
# Единственный источник констант lease-схемы в этом репозитории. Значения
# ниже берутся только из ``STREAM_ANCHOR``: второго литерала в коде нет.
# ``anchor_sha`` задаёт ТОЛЬКО verify-копия (fah-verify); core/manage-копии
# сверяются с ней и не меняют anchor (drift = несовместимый выбор потока).
# Цепочка моделей/потоков у ревьюера декларативна (fah.config.yml
# review.streams) и здесь не дублируется: у неё один источник —
# ``stream_anchor_payload`` собирает полный снимок для кросс-репо сверки.
STREAM_ANCHOR: dict[str, Any] = {
    # Закреплённый anchor: первый (корневой) коммит fah-verify. Check run
    # можно ставить на любой существующий SHA; закрепление за несменяемым
    # коммитом даёт один стабильный список lease'ов без дрейфа при
    # движении main.
    "anchor_sha": "886c68151da5851f26d4b49812c4dcaddc570253",
    # Check run-lease резервирует поток на время активного meta-review.
    "lease_check_name": "meta-review-stream-lease",
    # TTL lease: живой прогон укладывается в 40-минутный timeout workflow
    # (2400s < TTL 2700s), поэтому lease старше TTL — от умершего прогона
    # (crash/cancel) и capacity не держит. Строгий upper bound на «занятость»
    # после сбоя.
    "lease_ttl_seconds": 2700,
    # Размер страницы листинга check-runs: листинг обязан читать все
    # страницы, а не только первую.
    "lease_per_page": 100,
    # Попыток разрешить гонку lease (каждая: select → create → resolve).
    "lease_max_attempts": 3,
}

_ANCHOR_KEYS = frozenset(STREAM_ANCHOR)
_ANCHOR_SHA_RE = re.compile(r"[0-9a-f]{40}")


def validate_stream_anchor(anchor: Any) -> None:
    """Строгая валидация ``STREAM_ANCHOR``: отклонение — StreamConfigError.

    Форма: ровно известные ключи; ``anchor_sha`` — 40 lowercase hex;
    ``lease_check_name`` — непустая строка; ``lease_ttl_seconds``,
    ``lease_per_page`` и ``lease_max_attempts`` — положительные int
    (bool не число).
    """
    if not isinstance(anchor, dict):
        raise StreamConfigError(f"STREAM_ANCHOR is not an object: {anchor!r}")
    keys = set(anchor)
    if keys != _ANCHOR_KEYS:
        raise StreamConfigError(
            f"STREAM_ANCHOR keys mismatch: missing={sorted(_ANCHOR_KEYS - keys)}, "
            f"unknown={sorted(keys - _ANCHOR_KEYS)}"
        )
    anchor_sha = anchor["anchor_sha"]
    if not isinstance(anchor_sha, str) or not _ANCHOR_SHA_RE.fullmatch(anchor_sha):
        raise StreamConfigError(
            f"anchor_sha must be 40 lowercase hex chars: {anchor_sha!r}"
        )
    check_name = anchor["lease_check_name"]
    if not isinstance(check_name, str) or not check_name.strip():
        raise StreamConfigError(
            f"lease_check_name must be a non-empty string: {check_name!r}"
        )
    for field in ("lease_ttl_seconds", "lease_per_page", "lease_max_attempts"):
        value = anchor[field]
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise StreamConfigError(
                f"{field} must be a positive integer: {value!r}"
            )


validate_stream_anchor(STREAM_ANCHOR)

# Производные константы: значения берутся только из STREAM_ANCHOR, второй
# копии литералов нет. Имена LEASE_* сохранены для существующих импортов.
LEASE_CHECK_NAME: str = STREAM_ANCHOR["lease_check_name"]
LEASE_ANCHOR_SHA: str = STREAM_ANCHOR["anchor_sha"]
LEASE_TTL_SECONDS: int = STREAM_ANCHOR["lease_ttl_seconds"]
LEASE_PER_PAGE: int = STREAM_ANCHOR["lease_per_page"]
LEASE_MAX_ATTEMPTS: int = STREAM_ANCHOR["lease_max_attempts"]

# --- A-39: identity репозиториев из fah.config.yml -------------------------
# Карта owner/repos живёт в fah.config.yml каждого репо; здесь — её пин
# (REPO_ANCHOR + хеш) по образцу STREAM_ANCHOR выше: копии карты в репо
# сверяются пином, дрейф = StreamConfigError (fail-closed). Значения —
# только здесь (+ конфиг); второго литерала owner/fah-* в коде нет.
REPO_ANCHOR: dict[str, Any] = {
    "owner": "free-autonomy-harness",
    "repos": {
        "core": "fah-core",
        "manage": "fah-manage-settings",
        "verify": "fah-verify",
        "work": "fah-work",
        "shell": "fah-shell",
        "docs": "fah-docs",
        "connection": "fah-connection",
        "console": "fah-console",

        "proxy": "fah-proxy",
    },
}
# sha256 канонического JSON карты (sort_keys, separators=(",", ":")) выше.
REPO_MAP_SHA256 = (
    "4c3f6fc9ca0d09f0b64d98b0a8904f66f1bed7e7a11831d7bbfb400cf4c2a269"
)
_REPO_ANCHOR_ROLES = frozenset(REPO_ANCHOR["repos"])
_REPO_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


def _repo_map_digest(owner: Any, repos: Any) -> str:
    payload = json.dumps(
        {"owner": owner, "repos": repos}, sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def validate_repo_anchor(anchor: Any = None) -> dict[str, Any]:
    """Строгая валидация пина карты owner/repos → StreamConfigError."""
    anchor = REPO_ANCHOR if anchor is None else anchor
    if not isinstance(anchor, dict) or set(anchor) != {"owner", "repos"}:
        raise StreamConfigError("REPO_ANCHOR: нужны ровно ключи owner/repos")
    owner, repos = anchor.get("owner"), anchor.get("repos")
    if not isinstance(owner, str) or not _REPO_NAME_RE.match(owner):
        raise StreamConfigError(f"REPO_ANCHOR: битый owner {owner!r}")
    if not isinstance(repos, dict) or set(repos) != _REPO_ANCHOR_ROLES:
        raise StreamConfigError(
            f"REPO_ANCHOR: роли {sorted(repos or {})} != {sorted(_REPO_ANCHOR_ROLES)}"
        )
    for role, name in repos.items():
        if not isinstance(name, str) or not _REPO_NAME_RE.match(name):
            raise StreamConfigError(f"REPO_ANCHOR: битое имя роли {role}={name!r}")
    if len(set(repos.values())) != len(repos):
        raise StreamConfigError("REPO_ANCHOR: дубли канонических имён")
    if _repo_map_digest(owner, repos) != REPO_MAP_SHA256:
        raise StreamConfigError("REPO_ANCHOR: хеш карты не совпал с REPO_MAP_SHA256")
    return anchor


validate_repo_anchor(REPO_ANCHOR)


def canonical_repo(role: str, config: Mapping[str, Any] | None = None) -> str:
    """Канонический full_name по роли из fah.config.yml (fail-closed).

    Конфиг без явной карты не подменяется якорем молча: отсутствие
    owner/repos или расхождение с пином — StreamConfigError."""
    cfg = load_config() if config is None else dict(config)
    owner, repos = cfg.get("owner"), cfg.get("repos")
    if not isinstance(owner, str) or not isinstance(repos, dict) or not repos:
        raise StreamConfigError("fah.config.yml: нет owner/repos — canonical_repo недоступен")
    if owner != REPO_ANCHOR["owner"] or dict(repos) != REPO_ANCHOR["repos"]:
        raise StreamConfigError("fah.config.yml: карта owner/repos разошлась с REPO_ANCHOR-пином")
    if role not in repos:
        resolved = normalize_repo(role, cfg)
        if resolved.casefold() != str(role).strip().casefold():
            return resolved
        raise StreamConfigError(f"неизвестная роль репо {role!r}; роли: {sorted(repos)}")
    return f"{owner}/{repos[role]}"


def normalize_repo(value: Any, config: Mapping[str, Any] | None = None) -> str:
    """Переходная нормализация к каноническому full_name (A-39): канон или
    алиас из ``repo_aliases`` конфига → канон; неизвестное внешнее — как есть.
    Карта при этом сверяется с пином. Сравнения — через same_repo()."""
    cfg = load_config() if config is None else dict(config)
    owner, repos = cfg.get("owner"), cfg.get("repos")
    if not isinstance(owner, str) or not isinstance(repos, dict) or not repos:
        raise StreamConfigError("fah.config.yml: нет owner/repos — normalize_repo недоступен")
    if owner != REPO_ANCHOR["owner"] or dict(repos) != REPO_ANCHOR["repos"]:
        raise StreamConfigError("fah.config.yml: карта owner/repos разошлась с REPO_ANCHOR-пином")
    text = str(value or "").strip()
    if not text:
        return text
    by_full = {f"{owner}/{name}".casefold(): f"{owner}/{name}" for name in repos.values()}
    by_bare = {name.casefold(): full for name, full in
               ((name, f"{owner}/{name}") for name in repos.values())}
    low = text.casefold()
    if low in by_full:
        return by_full[low]
    if low in by_bare:
        return by_bare[low]
    aliases = cfg.get("repo_aliases") or {}
    if isinstance(aliases, dict):
        for alias_key, target in aliases.items():
            if str(alias_key).strip().casefold() != low:
                continue
            tgt = str(target).strip()
            if tgt in repos:
                return f"{owner}/{repos[tgt]}"
            if tgt.casefold() in by_full:
                return by_full[tgt.casefold()]
            if tgt.casefold() in by_bare:
                return by_bare[tgt.casefold()]
            raise StreamConfigError(f"repo_aliases: битый target {target!r} для {alias_key!r}")
    return text


def same_repo(left: Any, right: Any, config: Mapping[str, Any] | None = None) -> bool:
    return normalize_repo(left, config).casefold() == normalize_repo(right, config).casefold()


def canonical_owner(config: Mapping[str, Any] | None = None) -> str:
    cfg = load_config() if config is None else dict(config)
    canonical_repo("core", cfg)
    return str(cfg["owner"])


def repo_anchor_payload(config: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Сверенный снимок карты для кросс-репо сравнения (как stream_anchor_payload)."""
    cfg = load_config() if config is None else dict(config)
    canonical_repo("core", cfg)
    return {"owner": cfg["owner"], "repos": dict(cfg["repos"])}

# Точная форма заголовка lease: live API отдаёт ``stream=<N>`` в
# ``output.title``; ``key_env`` (только ИМЯ ключа) — опциональный суффикс.
# Знак у числа допускается, чтобы мусорный ``stream=0``/отрицательный
# отсеивался явно, а не парсился молча.
_TITLE_STREAM_RE = re.compile(
    r"stream=(-?\d+)(?: key_env=([A-Z][A-Z0-9_]*))?"
)
# Статусы, при которых check run считается активной lease. Ответ API с
# любым другим статусом поток не занимает (серверный filter=status — не
# гарантия).
_ACTIVE_LEASE_STATUSES = ("queued", "in_progress")


@dataclass(frozen=True)
class ReviewStream:
    """Один поток ревью: номер, модели (primary → fallback) и key_env.

    ``key_env`` — явное имя env-переменной ключа потока; ``None`` означает
    маршрутный default (``stream_key_env``), а не подстановку чужого ключа.
    """

    stream_id: int
    models: tuple[str, ...]
    key_env: str | None = None


def _validate_model_name(name: object, *, field: str) -> str:
    """Валидировать exact model id; мусор — StreamConfigError."""
    if not isinstance(name, str):
        raise StreamConfigError(
            f"invalid {field} {name!r}: model name must be a string"
        )
    text = name.strip()
    if (
        not text
        or len(text) > _MAX_MODEL_NAME_CHARS
        or ".." in text
        or not _MODEL_NAME_RE.fullmatch(text)
        or any(part.endswith(".") for part in text.split("/"))
    ):
        raise StreamConfigError(
            f"invalid {field} {name!r}: expected a model id like "
            "'provider/model' (letters/digits/._- segments separated by '/')"
        )
    return text


def _validate_key_env(name: object, *, field: str) -> str:
    """Валидировать явное env-имя ключа; мусор — StreamConfigError.

    Имя ключа — это только имя: значения здесь не принимаются и не
    возвращаются. Мусор (lowercase, пробелы, ``..``, слишком длинное)
    отклоняется, а не «нормализуется». Само невалидное значение в ошибку
    не попадает: в поле имени может оказаться секрет, а значения не
    логируются.
    """
    if not isinstance(name, str):
        raise StreamConfigError(
            f"invalid {field}: key env name must be a string"
        )
    text = name.strip()
    if (
        not text
        or len(text) > _MAX_KEY_ENV_CHARS
        or not _KEY_ENV_RE.fullmatch(text)
    ):
        raise StreamConfigError(
            f"invalid {field}: expected an env name like "
            "'SUBQ_API_KEY_2' (uppercase ASCII letters, digits, underscore)"
        )
    return text


def model_provider(model: str) -> str:
    """Провайдер одной модели по маршруту meta_review.

    Та же маршрутизация, что в meta_review.call_nvidia: префикс ``subq/``
    означает прямой маршрут на api.subq.ai, ``freellmapi/`` -- на
    OpenAI-compatible роутер FreeLLMAPI, всё остальное идёт на NVIDIA.
    """
    text = str(model)
    if text.startswith(_FREELMAPI_MODEL_PREFIX):
        return "freellmapi"
    if text.startswith(_SUBQ_MODEL_PREFIX):
        return "subq"
    return "nvidia"


def stream_provider(stream: ReviewStream) -> str:
    """Провайдер потока: единственный провайдер всех его моделей.

    Смешанный поток (NVIDIA + SubQ модели) невалиден: у потока один
    ``key_env`` и одна lease, поэтому общий ключ ушёл бы на чужой endpoint.
    Такой поток отклоняется fail-closed, а не считается SubQ-потоком по
    одной модели.
    """
    providers = {model_provider(model) for model in stream.models}
    if len(providers) > 1:
        raise StreamConfigError(
            f"stream {stream.stream_id}: models mix providers "
            f"({', '.join(sorted(providers))}); a stream must route to one "
            "provider"
        )
    return providers.pop() if providers else "nvidia"


def stream_key_env(stream: ReviewStream) -> str:
    """Env-имя ключа потока: явный ``key_env`` или default маршрута.

    Default маршрута не является подстановкой «чужого» ключа: это
    объявленный маршрут провайдера (SubQ → ``SUBQ_API_KEY``, NVIDIA →
    ``REVIEW_API_KEY``). Отсутствие ключа проверяет ``resolve_stream_key``.

    Явный ``key_env`` чужого провайдера (``SUBQ_API_KEY`` у NVIDIA-модели)
    отклоняется до выбора ключа: секрет одного провайдера не уходит на
    endpoint другого.
    """
    validate_stream_key_provider(stream)
    if stream.key_env is not None:
        return stream.key_env
    return _ROUTE_KEY_ENV[stream_provider(stream)]


def validate_stream_key_provider(
    stream: ReviewStream, *, config: Mapping[str, Any] | None = None
) -> str:
    """Сверить провайдера явного ``key_env`` с провайдером моделей потока.

    Провайдер потока однороден (``stream_provider``: смешанный поток
    отклоняется). Семейство ключа резолвится декларативно
    (``providers.*.key_family``/``secret``) или по маршрутным default'ам;
    если провайдер семейства известен и не совпадает с провайдером моделей
    (``SUBQ_API_KEY`` у NVIDIA-модели или ``NVIDIA_API_KEY`` у SubQ), это
    fail-closed ``StreamConfigError``: чужой секрет не отправляется на
    другой endpoint. Поток без явного ``key_env`` берёт ключ из своего
    маршрута (прежнее поведение) и не проверяется. Возвращается провайдер
    потока; значения ключей не читаются.
    """
    provider = stream_provider(stream)
    if stream.key_env is None:
        return provider
    key_provider = _key_provider(stream.key_env, config)
    if key_provider is None and config is None:
        # Без явного config резолвится дефолтный fah.config.yml: иначе
        # декларативные семейства (NVIDIA_API_KEY_*) не распознавались бы
        # и чужой key_env проходил бы через load_streams/parse_streams
        # (fail-open). Маршрутные default'ы распознаются кодом и без файла.
        key_provider = _key_provider(stream.key_env, load_config())
    if key_provider is not None and key_provider != provider:
        raise StreamConfigError(
            f"stream {stream.stream_id}: key env {stream.key_env} belongs "
            f"to provider {key_provider!r} but models route to {provider!r}; "
            "a stream may not use another provider's key"
        )
    return provider


def resolve_stream_key(
    stream: ReviewStream, env: Mapping[str, str]
) -> str:
    """Env-имя живого ключа потока; нет ключа — KeyUnavailableError.

    Возвращается ТОЛЬКО имя. Ключ другого потока/провайдера не
    подставляется даже при его наличии: подмена запрещена каноном.
    """
    name = stream_key_env(stream)
    if str(env.get(name) or "").strip():
        return name
    raise KeyUnavailableError(
        f"stream {stream.stream_id}: key env {name} is not set; "
        "a missing key is never substituted with another key"
    )


def _validated_key_index_start(start_index: object, *, family: str) -> int:
    """Стартовый индекс нумерации семейства: строго int 1..16.

    bool не число, строка не нормализуется: мусор — fail-closed
    ``StreamConfigError`` (как в ``discover_key_envs``).
    """
    if (
        isinstance(start_index, bool)
        or not isinstance(start_index, int)
        or not 1 <= start_index <= _KEY_INDEX_MAX
    ):
        raise StreamConfigError(
            f"invalid key index start for family {family}: expected an "
            f"integer 1..{_KEY_INDEX_MAX}"
        )
    return start_index


def discover_key_envs(
    env: Mapping[str, str],
    base_name: str,
    *,
    start_index: int = _KEY_INDEX_START_DEFAULT,
) -> list[str]:
    """Живые env-имена ключей провайдера в каноническом порядке (только имена).

    ``base_name`` (ключ 1) первым, затем ``_<start_index>..16`` по
    возрастанию (allowlist владельца). Стартовый индекс provider-aware и
    декларативен (``providers.<name>.key_index_start``): NVIDIA начинает с
    ``_1`` (Q1/Q2), SubQ — с ``_2`` (``SUBQ_API_KEY`` = ключ 1;
    ``SUBQ_API_KEY_1`` не существует и игнорируется как мусор). Канонический
    минимум семейства (``_KEY_INDEX_MIN``) - жёсткий пол: декларативный
    старт может его поднять, но не опустить. Пустые
    значения и мусорные имена (не ASCII-цифры, ``0``, ``>16``, leading zero,
    lowercase) игнорируются: опрашиваются только канонические имена.
    Одинаковое ЗНАЧЕНИЕ под двумя именами (alias одного ключа) считается
    одним слотом; значения не возвращаются и не логируются. Срез на 10
    отсутствует: потоки/ключи не теряются.
    """
    base = _validate_key_env(base_name, field="key family")
    start_index = _validated_key_index_start(start_index, family=base)
    # Канонический минимум семейства главнее декларативного старта:
    # SUBQ_API_KEY_1 не существует ни при каком key_index_start.
    first_index = max(start_index, _KEY_INDEX_MIN.get(base, _KEY_INDEX_START_DEFAULT))
    seen_values: list[str] = []
    names: list[str] = []
    for name in [base] + [
        f"{base}_{index}"
        for index in range(first_index, _KEY_INDEX_MAX + 1)
    ]:
        value = str(env.get(name) or "").strip()
        if not value:
            continue
        if value in seen_values:
            # Alias того же ключа: ёмкость не удваивается.
            continue
        seen_values.append(value)
        names.append(name)
    return names


def key_identity_map(
    env: Mapping[str, str], names: Iterable[str]
) -> dict[str, str]:
    """Имя ключа → каноническая identity (по ЗНАЧЕНИЮ, не по имени).

    Один и тот же секрет под разными именами (alias, например
    ``REVIEW_API_KEY`` и ``NVIDIA_API_KEY_2``) обязан считаться ОДНИМ ключом
    во всех местах учёта ёмкости, иначе лимит удваивается. Представитель
    группы детерминирован: первое имя в отсортированном наборе. Значения
    сравниваются только внутри функции и никогда не возвращаются и не
    логируются; наружу отдаются имена.
    """
    ordered = sorted(
        {
            _validate_key_env(name, field="key identity")
            for name in names
        }
    )
    by_value: dict[str, str] = {}
    identity: dict[str, str] = {}
    for name in ordered:
        value = str(env.get(name) or "").strip()
        if not value:
            # Нет живого значения: имя остаётся своей identity.
            identity[name] = name
            continue
        identity[name] = by_value.setdefault(value, name)
    return identity


def _provider_limit_env(provider: str) -> str:
    """Env-override имени лимита провайдера: ``HARNESS_KEY_LIMIT_<PROVIDER>``."""
    suffix = re.sub(r"[^A-Za-z0-9]+", "_", str(provider)).upper()
    return f"{_KEY_LIMIT_ENV_PREFIX}{suffix}"


def provider_limits(
    config: Mapping[str, Any], env: Mapping[str, str] | None = None
) -> dict[str, int]:
    """Декларативные лимиты задач на ключ: ``providers.<name>.limit``.

    Единое имя лимита (O 2026-12-19): ``limit`` в fah.config.yml —
    источник истины; env ``HARNESS_KEY_LIMIT_<PROVIDER>`` перекрывает его
    для workflow без файла. Значение обязано быть положительным int (bool
    не число); отсутствие лимита у объявленного провайдера — fail-closed,
    а не молчаливая константа. Env неизвестного провайдера и мусорное
    значение env — fail-closed; значения env в ошибку не попадают.
    """
    if not isinstance(config, Mapping):
        raise StreamConfigError(
            f"invalid config {config!r}: expected a mapping"
        )
    providers = config.get("providers")
    if not isinstance(providers, Mapping) or not providers:
        raise StreamConfigError("config has no providers section")
    source = env if env is not None else os.environ
    declared = {str(provider) for provider in providers}
    known_envs = {_provider_limit_env(name) for name in declared}
    for raw_name in source:
        name = str(raw_name)
        if name.startswith(_KEY_LIMIT_ENV_PREFIX) and name not in known_envs:
            raise StreamConfigError(
                f"env {name} does not match any declared provider "
                f"({', '.join(sorted(declared))})"
            )
    limits: dict[str, int] = {}
    for provider, entry in providers.items():
        name = str(provider)
        if not isinstance(entry, Mapping):
            raise StreamConfigError(
                f"provider {name!r}: expected a mapping"
            )
        raw = entry.get("limit")
        override = str(source.get(_provider_limit_env(name)) or "").strip()
        if override:
            try:
                # regex сохраняет прежнюю строгость (без "+1"/пробелов), int
                # ограничен 4300 цифрами в Python 3.11+: мусор → не 500.
                raw = int(override) if re.fullmatch(r"[0-9]+", override) else 0
            except ValueError as exc:
                raise StreamConfigError(
                    f"env {_provider_limit_env(name)} must be a positive "
                    "integer"
                ) from exc
            if raw < 1:
                raise StreamConfigError(
                    f"env {_provider_limit_env(name)} must be a positive "
                    "integer"
                )
        if raw is None:
            if (
                entry.get("key_family") is not None
                or entry.get("secret") is not None
            ):
                raise StreamConfigError(
                    f"provider {name!r}: limit is required for a provider "
                    "with keys (providers.<provider>.limit or "
                    f"{_provider_limit_env(name)})"
                )
            continue
        if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
            raise StreamConfigError(
                f"provider {name!r}: limit must be a positive integer"
            )
        limits[name] = raw
    return limits


def _key_family(name: str) -> str:
    """Семейство env-имени ключа: ``SUBQ_API_KEY_2`` → ``SUBQ_API_KEY``.

    Только имя, без значения: суффикс ``_<digits>`` отбрасывается.
    """
    validated = _validate_key_env(name, field="key env")
    match = re.fullmatch(r"(.*?)_([0-9]+)", validated)
    return match.group(1) if match else validated


def _provider_of_key(
    name: str, config: Mapping[str, Any]
) -> str | None:
    """Провайдер ключа по декларативным семействам имён (или None)."""
    family = _key_family(name)
    providers = config.get("providers") if isinstance(config, Mapping) else None
    if not isinstance(providers, Mapping):
        return None
    for provider, entry in providers.items():
        if not isinstance(entry, Mapping):
            continue
        bases = {
            str(entry.get("key_family") or "").strip(),
            str(entry.get("secret") or "").strip(),
        }
        if family in bases:
            return str(provider)
    return None


def _key_provider(
    name: str, config: Mapping[str, Any] | None = None
) -> str | None:
    """Провайдер env-имени ключа по семейству (или None, если неизвестен).

    Сначала маршрутные default'ы (``SUBQ_API_KEY`` → subq,
    ``REVIEW_API_KEY`` → nvidia): это объявленный маршрут в коде, и
    декларация конфига не может «перевесить» его. Затем декларативные
    семейства ``providers.*.key_family``/``secret`` (``NVIDIA_API_KEY`` →
    nvidia и т.п.). Только имя, без значения.
    """
    family = _key_family(name)
    for provider, base in _ROUTE_KEY_ENV.items():
        if family == base:
            return provider
    if config is not None:
        return _provider_of_key(name, config)
    return None


def _family_start_index(
    family: str, config: Mapping[str, Any] | None = None
) -> int:
    """Канонический первый индекс семейства: как у discovery, не ниже пола.

    Декларативный ``providers.<p>.key_index_start`` (если семейство объявлено
    через ``key_family``/``secret``) может поднять старт, но не опустить его
    ниже жёсткого канонического пола ``_KEY_INDEX_MIN``: ``SUBQ_API_KEY_1`` не
    существует ни при каком конфиге.
    """
    start = _KEY_INDEX_START_DEFAULT
    providers = config.get("providers") if isinstance(config, Mapping) else None
    if isinstance(providers, Mapping):
        for entry in providers.values():
            if not isinstance(entry, Mapping):
                continue
            bases = {
                str(entry.get("key_family") or "").strip(),
                str(entry.get("secret") or "").strip(),
            }
            if family in bases:
                start = _validated_key_index_start(
                    entry.get("key_index_start", _KEY_INDEX_START_DEFAULT),
                    family=family,
                )
                break
    return max(start, _KEY_INDEX_MIN.get(family, _KEY_INDEX_START_DEFAULT))


def canonical_key_name(
    name: str,
    *,
    config: Mapping[str, Any] | None = None,
    field: str = "key env",
) -> str:
    """Явное имя ключа обязано входить в allowlist провайдера (MULTI_KEY).

    Discovery опрашивает только ``base`` и ``base_<i>`` без leading zero при
    ``i`` в диапазоне ``max(key_index_start, _KEY_INDEX_MIN)..16``. Явный
    ``key_env`` вне этого набора дал бы лимит ключу, которого discovery
    никогда не увидит (лимит и ёмкость расходятся), поэтому это fail-closed
    ``StreamConfigError``, а не молчаливое принятие. С ``config``
    дополнительно проверяется allowlist семейств: база (ключ 1) может быть
    маршрутным default'ом (``_ROUTE_KEY_ENV``) или объявленным семейством, а
    нумерованное имя обязано принадлежать семейству, которое discovery
    реально опрашивает (``key_family``, иначе ``secret``). Возвращается
    только имя: значение ключа не читается.
    """
    validated = _validate_key_env(name, field=field)
    match = re.fullmatch(r"(.*?)_([0-9]+)", validated)
    family = match.group(1) if match else validated
    if config is not None:
        # Allowlist: база может быть маршрутным default'ом или объявленным
        # семейством; нумерованное имя обязано принадлежать семейству,
        # которое discovery реально опрашивает (key_family, иначе secret) -
        # иначе лимит снова разойдётся с ёмкостью.
        route_defaults = set(_ROUTE_KEY_ENV.values())
        declared: set[str] = set(route_defaults)
        discovered: set[str] = set()
        providers = config.get("providers") if isinstance(config, Mapping) else None
        if isinstance(providers, Mapping):
            for entry in providers.values():
                if not isinstance(entry, Mapping):
                    continue
                key_family = str(entry.get("key_family") or "").strip()
                secret = str(entry.get("secret") or "").strip()
                declared.update({key_family, secret})
                discovered.add(key_family or secret)
        declared.discard("")
        discovered.discard("")
        allowed = discovered if match is not None else declared
        if family not in allowed:
            raise StreamConfigError(
                f"invalid {field} {validated}: family {family} is not "
                "declared by any provider"
            )
    if match is None:
        return validated
    digits = match.group(2)
    index = int(digits)
    if digits != str(index):
        raise StreamConfigError(
            f"invalid {field} {validated}: non-canonical index (leading "
            "zero); discovery ignores this name"
        )
    start = _family_start_index(family, config)
    if not start <= index <= _KEY_INDEX_MAX:
        raise StreamConfigError(
            f"invalid {field} {validated}: index {index} is outside the "
            f"provider allowlist {start}..{_KEY_INDEX_MAX} for family "
            f"{family}; discovery ignores this name (limit and capacity "
            "would diverge)"
        )
    return validated


def stream_key_limits(
    streams: Sequence[ReviewStream],
    config: Mapping[str, Any],
    *,
    identity: Mapping[str, str] | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, int]:
    """Декларативный лимит задач на ключ для каждого ``key_env`` потоков.

    Провайдер ключа определяется по семейству имени (``providers.*.
    key_family``/``secret``), иначе по маршруту потока. Лимит берётся из
    ``providers.<provider>.limit`` (env-override
    ``HARNESS_KEY_LIMIT_<PROVIDER>``). Нет объявленного лимита — fail-closed:
    магическая константа не подставляется.

    ``identity`` (см. ``key_identity_map``) схлопывает alias-имена одного
    ключа: одно значение под двумя именами даёт ОДИН лимит, а не 2×. Если
    alias-имена объявляют разные лимиты (разные провайдеры) — fail-closed.
    """
    limits = provider_limits(config, env)
    result: dict[str, int] = {}
    for stream in validate_streams(streams, config=config):
        name = canonical_key_name(
            stream_key_env(stream),
            config=config,
            field=f"stream {stream.stream_id} key env",
        )
        provider = _key_provider(name, config) or stream_provider(stream)
        if provider not in limits:
            raise StreamConfigError(
                f"stream {stream.stream_id}: key {name} has no declarative "
                f"limit (provider {provider!r})"
            )
        canonical = (
            str(identity.get(name) or name) if identity is not None else name
        )
        limit = limits[provider]
        if canonical in result and result[canonical] != limit:
            raise StreamConfigError(
                f"alias key names {canonical} and {name} declare different "
                "limits"
            )
        result[canonical] = limit
    return result


def provider_capacity(
    env: Mapping[str, str], config: Mapping[str, Any]
) -> dict[str, int]:
    """Ёмкость задач по провайдерам: сумма лимитов ЖИВЫХ ключей.

    Например SubQ с лимитом 5 и двумя живыми ключами даёт 10, без ключей —
    0 (прежний коридор решает вызывающий). Имена берутся из allowlist
    ``base + _<key_index_start>..16`` через ``discover_key_envs``
    (``key_family``, иначе ``secret``; стартовый индекс семейства —
    ``key_index_start``, NVIDIA 1, SubQ 2); значения ключей не покидают
    функцию.
    """
    providers = config.get("providers") if isinstance(config, Mapping) else None
    if not isinstance(providers, Mapping) or not providers:
        raise StreamConfigError("config has no providers section")
    limits = provider_limits(config, env)
    capacity: dict[str, int] = {}
    for provider, entry in providers.items():
        name = str(provider)
        if not isinstance(entry, Mapping):
            raise StreamConfigError(f"provider {name!r}: expected a mapping")
        base = entry.get("key_family") or entry.get("secret")
        if base is None:
            continue
        family = _validate_key_env(base, field=f"provider {name} key family")
        limit = limits.get(name)
        if limit is None:
            raise StreamConfigError(
                f"provider {name!r} has a key family but no declarative "
                "limit (providers.<provider>.limit)"
            )
        capacity[name] = limit * len(
            discover_key_envs(
                env,
                family,
                start_index=entry.get(
                    "key_index_start", _KEY_INDEX_START_DEFAULT
                ),
            )
        )
    return capacity


def key_failover_chain(
    streams: Sequence[ReviewStream],
    stream_ids: Iterable[int],
    *,
    identity: Mapping[str, str] | None = None,
) -> list[str]:
    """Уникальные env-имена ключей в порядке цепочки потоков (только имена).

    ``identity`` (см. ``key_identity_map``) схлопывает alias-имена одного
    ключа: один ключ не повторяется в цепочке под разными именами.
    """
    ordered = validate_streams(streams)
    by_id = {stream.stream_id: stream for stream in ordered}
    chain: list[str] = []
    for stream_id in stream_ids:
        if stream_id not in by_id:
            raise StreamConfigError(
                f"unknown review stream {stream_id!r} in key failover chain"
            )
        name = stream_key_env(by_id[stream_id])
        canonical = (
            str(identity.get(name) or name) if identity is not None else name
        )
        if canonical not in chain:
            chain.append(canonical)
    return chain


def next_live_key(
    env: Mapping[str, str],
    failed_key_env: str,
    candidates: Iterable[str],
) -> str | None:
    """Следующий живой ключ после отказа одного (401): только имя или None.

    Отказ одного ключа не фатален: перебираем кандидатов по порядку,
    пропуская отказавший, его alias-имена (то же ЗНАЧЕНИЕ под другим
    именем — это тот же ключ) и пустые env. Никакое значение не читается
    наружу и не логируется.
    """
    failed = _validate_key_env(failed_key_env, field="failed key env")
    failed_value = str(env.get(failed) or "").strip()
    for candidate in candidates:
        name = _validate_key_env(candidate, field="candidate key env")
        if name == failed:
            continue
        value = str(env.get(name) or "").strip()
        if not value:
            continue
        if failed_value and value == failed_value:
            # Alias того же ключа: 401 повторится, это не новый ключ.
            continue
        return name
    return None


def load_config(path: str | os.PathLike[str] | None = None) -> dict[str, Any]:
    """Прочитать декларативный ``fah.config.yml`` (имена/очереди/лимиты).

    PyYAML импортируется лениво: модуль остаётся импортируемым без него,
    а отсутствие зависимости при реальном чтении конфига — явная
    fail-closed ошибка с причиной, не молчаливый default.
    """
    config_path = Path(path) if path is not None else CONFIG_PATH
    try:
        text = _read_config_text(config_path, MAX_CONFIG_BYTES)
    except (OSError, UnicodeDecodeError) as exc:
        raise StreamConfigError(
            f"cannot read declarative config {config_path}: {exc}"
        ) from exc
    try:
        import yaml  # noqa: PLC0415 — ленивый импорт: не тянуть yaml без нужды
    except ImportError as exc:
        raise StreamConfigError(
            "PyYAML is required to read fah.config.yml; install "
            "'PyYAML>=6.0,<7' or pass REVIEW_STREAMS explicitly"
        ) from exc
    try:
        payload = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise StreamConfigError(
            f"invalid YAML in {config_path}: {exc}"
        ) from exc
    if payload is None:
        return {}
    if not isinstance(payload, dict):
        raise StreamConfigError(
            f"invalid config {config_path}: expected a mapping"
        )
    return payload


def _streams_from_payload(
    payload: object,
    *,
    source: str,
    config: Mapping[str, Any] | None = None,
) -> tuple[ReviewStream, ...]:
    """Строгий разбор списка потоков из JSON/YAML (общий для env и config)."""
    if not isinstance(payload, list) or not payload:
        raise StreamConfigError(
            f"invalid {source}: expected a non-empty array of streams"
        )
    streams: list[ReviewStream] = []
    for item in payload:
        if not isinstance(item, dict):
            # Без repr элемента: в конфиге мог оказаться секрет.
            raise StreamConfigError(
                f"invalid {source} entry: expected an object with "
                "stream_id/models/key_env"
            )
        unknown = set(item) - {"stream_id", "models", "key_env"}
        if unknown:
            raise StreamConfigError(
                f"invalid {source} entry: unknown fields {sorted(unknown)}; "
                "expected stream_id/models/key_env"
            )
        sid = item.get("stream_id")
        models = item.get("models")
        if isinstance(models, str) or not isinstance(models, list) or not models:
            raise StreamConfigError(
                f"invalid {source} entry stream_id={sid!r}: "
                "models must be a non-empty array of strings"
            )
        key_env = item.get("key_env")
        if key_env is not None:
            key_env = _validate_key_env(key_env, field=f"{source} key_env")
        streams.append(
            ReviewStream(
                stream_id=sid, models=tuple(models), key_env=key_env
            )
        )
    return validate_streams(streams, config=config)


def config_streams(config: Mapping[str, Any]) -> tuple[ReviewStream, ...]:
    """Потоки из декларативного конфига (``review.streams``)."""
    if not isinstance(config, Mapping):
        raise StreamConfigError(
            f"invalid config {config!r}: expected a mapping"
        )
    review = config.get("review")
    if not isinstance(review, Mapping):
        raise StreamConfigError(
            "config has no review section; streams must be declared in "
            "fah.config.yml (review.streams)"
        )
    return _streams_from_payload(
        review.get("streams"), source="review.streams", config=config
    )


def default_streams(
    config: Mapping[str, Any] | None = None,
) -> tuple[ReviewStream, ...]:
    """Декларативные потоки по умолчанию (fah.config.yml), без константы 4."""
    return config_streams(load_config() if config is None else config)


def stream_anchor_payload(
    config: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Полный снимок streams-схемы для кросс-репо сверки drift'а.

    Lease-константы берутся из ``STREAM_ANCHOR`` (единственный источник),
    цепочка моделей/потоков — из декларативного конфига (``review.streams``;
    второй копии в коде нет). Форма совместима со ``STREAM_ANCHOR``
    core/manage-копий: ``anchor_sha``, lease-поля и ``streams``
    (``[{"stream", "models"}]``). Расхождение значений = drift, который
    решается отчётом, а не молчаливым выбором «правильной» копии.
    """
    streams = default_streams(config)
    return {
        **STREAM_ANCHOR,
        "streams": [
            {"stream": stream.stream_id, "models": list(stream.models)}
            for stream in streams
        ],
    }


# ------------------------------------------------- Harness² (review.harness2)
# Декларативная схема Harness² для мета-ревью (спека fah-verify#77): N
# ревью-кандидатов параллельно + assembler, который всегда пишет СВОЮ
# улучшенную версию вердикта. Анти-хардкор (устав C0): констант схемы в
# коде нет — значения живут в ``fah.config.yml`` (``review.harness2``),
# env ``REVIEW_HARNESS2_*`` перекрывает файл (канон ``provider_limits``).
# Секция целиком опциональна: нет секции — валидатор молчит (схема
# выключена); есть секция — каждый ключ обязателен (отсутствующий ключ —
# fail-closed, а не молчаливый default), мусор — ``StreamConfigError``.
# Схема будет меняться: новые поля добавляются в явный список ниже и в
# конфиг, а не выводятся из «удобных» дефолтов.
_HARNESS2_ENV_PREFIX = "REVIEW_HARNESS2_"
# Env-оверрайды: имя env → поле секции. Значение перекрывает файл; список
# имён закрытый: неизвестный REVIEW_HARNESS2_* — fail-closed (опечатка не
# игнорируется молча, как чужой HARNESS_KEY_LIMIT_* в provider_limits).
_HARNESS2_ENV_FIELDS = {
    "REVIEW_HARNESS2_ENABLED": "enabled",
    "REVIEW_HARNESS2_CANDIDATES": "candidates",
    "REVIEW_HARNESS2_MIN_CANDIDATES": "min_candidates",
    "REVIEW_HARNESS2_CANDIDATE_STREAMS": "candidate_streams",
    "REVIEW_HARNESS2_ASSEMBLER_STREAM": "assembler_stream",
    "REVIEW_HARNESS2_MERGE_POLICY": "merge_policy",
    "REVIEW_HARNESS2_FALLBACK_POLICY": "fallback_policy",
}
# Поля секции review.harness2: форма контракта, а не значения схемы.
# Секция с лишним или недостающим ключом отклоняется: дрейф схемы (она
# будет меняться) обязан быть явным, а не «совместимым по умолчанию».
_HARNESS2_FIELDS = (
    "enabled",
    "candidates",
    "min_candidates",
    "candidate_streams",
    "assembler_stream",
    "strategies",
    "memory_modes",
    "assembler_reserve_seconds",
    "merge_policy",
    "fallback_policy",
    "scope",
)
_HARNESS2_FIELD_SET = frozenset(_HARNESS2_FIELDS)
# Enum'ы политики (канон fah-verify#77): merge_policy — synthesis
# (assembler синтезирует свой вердикт) или blind (без кандидатов);
# fallback_policy — консенсус кандидатов или REJECT. Расширение этих
# наборов — явная правка кода, а не тихое расширение семантики.
_HARNESS2_MERGE_POLICIES = ("synthesis", "blind")
_HARNESS2_FALLBACK_POLICIES = ("consensus_or_reject",)


def _harness2_env_bool(raw: str, *, name: str) -> bool:
    """Строгое bool-env: только ``1``/``true``/``yes`` и ``0``/``false``/``no``.

    Регистр значим («TRUE» — мусор, а не «нормализуем»): молчаливой
    подмены нет. Само значение в ошибку не попадает (канон
    ``provider_limits``: значения env не логируются).
    """
    if raw in ("1", "true", "yes"):
        return True
    if raw in ("0", "false", "no"):
        return False
    raise StreamConfigError(
        f"env {name} must be exactly '1'/'true'/'yes' (true) or "
        "'0'/'false'/'no' (false)"
    )


def _harness2_env_int(raw: str, *, name: str) -> int:
    """Строгое int-env: положительное число, без плюса/пробелов/мусора."""
    if not re.fullmatch(r"[0-9]+", raw):
        raise StreamConfigError(f"env {name} must be a positive integer")
    try:
        value = int(raw)
    except ValueError as exc:
        # int()-предел цифр (Python 3.11+): мусор, а не трейсбек.
        raise StreamConfigError(
            f"env {name}: integer has too many digits"
        ) from exc
    if value < 1:
        raise StreamConfigError(f"env {name} must be a positive integer")
    return value


def _harness2_env_stream_ids(raw: str, *, name: str) -> tuple[int, ...]:
    """CSV номеров потоков (``"2,3"``): мусор/дубли/пустые записи — ошибка.

    Само значение env в сообщение ошибки не попадает (канон
    ``provider_limits``: значения env не логируются).
    """
    parts = raw.split(",")
    if any(not part.strip() for part in parts):
        raise StreamConfigError(f"env {name}: empty entry in comma-list")
    ids: list[int] = []
    for part in parts:
        token = part.strip()
        if not re.fullmatch(r"[0-9]+", token):
            raise StreamConfigError(
                f"env {name}: entries must be positive stream numbers "
                "separated by commas"
            )
        try:
            value = int(token)
        except ValueError as exc:
            raise StreamConfigError(
                f"env {name}: stream number has too many digits"
            ) from exc
        if value < 1:
            raise StreamConfigError(f"env {name}: stream numbers are >= 1")
        if value in ids:
            raise StreamConfigError(f"env {name}: duplicate stream {value}")
        ids.append(value)
    return tuple(ids)


def _harness2_env_choice(
    raw: str, *, name: str, allowed: Sequence[str]
) -> str:
    """Строгое enum-env: значение обязано входить в канонический набор."""
    if raw not in allowed:
        raise StreamConfigError(
            f"env {name} must be one of: {', '.join(allowed)}"
        )
    return raw


def _harness2_env_overrides(source: Mapping[str, str]) -> dict[str, Any]:
    """Env-оверрайды ``REVIEW_HARNESS2_*`` поверх секции review.harness2.

    Канон ``provider_limits``: env перекрывает файл, пустое значение = env
    не задан, неизвестное имя и мусорное значение — fail-closed
    ``StreamConfigError`` (значения env в ошибку не попадают). Валидация
    выполняется ДАЖЕ при отсутствии секции: мусорный override не
    игнорируется молча.
    """
    overrides: dict[str, Any] = {}
    for raw_name in source:
        name = str(raw_name)
        if not name.startswith(_HARNESS2_ENV_PREFIX):
            continue
        field = _HARNESS2_ENV_FIELDS.get(name)
        if field is None:
            raise StreamConfigError(
                f"env {name} is not a known Harness2 override "
                f"({', '.join(sorted(_HARNESS2_ENV_FIELDS))})"
            )
        raw = str(source.get(name) or "").strip()
        if not raw:
            continue
        if field == "enabled":
            overrides[field] = _harness2_env_bool(raw, name=name)
        elif field in ("candidates", "min_candidates", "assembler_stream"):
            overrides[field] = _harness2_env_int(raw, name=name)
        elif field == "candidate_streams":
            overrides[field] = _harness2_env_stream_ids(raw, name=name)
        elif field == "merge_policy":
            overrides[field] = _harness2_env_choice(
                raw, name=name, allowed=_HARNESS2_MERGE_POLICIES
            )
        else:
            overrides[field] = _harness2_env_choice(
                raw, name=name, allowed=_HARNESS2_FALLBACK_POLICIES
            )
    return overrides


def _harness2_positive_int(value: Any, *, field: str) -> int:
    """Положительное int (bool не число): мусор — StreamConfigError."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise StreamConfigError(
            f"review.harness2: {field} must be a positive integer, "
            f"got {value!r}"
        )
    return value


def _harness2_stream_id_list(value: Any, *, field: str) -> tuple[int, ...]:
    """Непустой список номеров потоков: положительные int без дублей."""
    if isinstance(value, (str, bytes)) or not isinstance(
        value, (list, tuple)
    ):
        raise StreamConfigError(
            f"review.harness2: {field} must be a non-empty array of "
            f"stream numbers, got {value!r}"
        )
    if not value:
        raise StreamConfigError(f"review.harness2: {field} must not be empty")
    ids: list[int] = []
    for item in value:
        if isinstance(item, bool) or not isinstance(item, int) or item < 1:
            raise StreamConfigError(
                f"review.harness2: {field} entries must be positive stream "
                f"numbers, got {item!r}"
            )
        if item in ids:
            raise StreamConfigError(
                f"review.harness2: {field} has duplicate stream {item}"
            )
        ids.append(item)
    return tuple(ids)


def _harness2_string_list(value: Any, *, field: str) -> tuple[str, ...]:
    """Непустой список непустых строк (стратегии/режимы памяти/контуры)."""
    if isinstance(value, (str, bytes)) or not isinstance(
        value, (list, tuple)
    ):
        raise StreamConfigError(
            f"review.harness2: {field} must be a non-empty array of "
            f"strings, got {value!r}"
        )
    if not value:
        raise StreamConfigError(f"review.harness2: {field} must not be empty")
    items: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise StreamConfigError(
                f"review.harness2: {field} entries must be non-empty "
                f"strings, got {item!r}"
            )
        items.append(item)
    return tuple(items)


def _harness2_section_values(
    section: Any,
    *,
    config: Mapping[str, Any] | None,
    overrides: Mapping[str, Any],
) -> dict[str, Any]:
    """Ядро валидации секции: форма → типы → кросс-поля → потоки.

    Env-оверрайды уже разобраны (``overrides``): env перекрывает файл и
    может закрыть отсутствующий ключ (канон ``provider_limits``), но не
    обходит тип/диапазон/enum. Возвращается нормализованный конфиг-объект.
    """
    if not isinstance(section, Mapping):
        raise StreamConfigError(
            f"invalid review.harness2 {section!r}: expected a mapping"
        )
    unknown = sorted(
        str(key) for key in set(section) - _HARNESS2_FIELD_SET
    )
    if unknown:
        raise StreamConfigError(
            f"invalid review.harness2: unknown fields {unknown}; expected "
            f"{sorted(_HARNESS2_FIELD_SET)}"
        )
    missing = [
        field
        for field in _HARNESS2_FIELDS
        if field not in section and field not in overrides
    ]
    if missing:
        raise StreamConfigError(
            f"invalid review.harness2: missing fields {missing}; a missing "
            "key is a fail-closed error, not a silent default"
        )
    values: dict[str, Any] = {
        field: overrides[field] if field in overrides else section[field]
        for field in _HARNESS2_FIELDS
    }
    if not isinstance(values["enabled"], bool):
        raise StreamConfigError(
            f"review.harness2: enabled must be a boolean, "
            f"got {values['enabled']!r}"
        )
    for field in (
        "candidates",
        "min_candidates",
        "assembler_stream",
        "assembler_reserve_seconds",
    ):
        _harness2_positive_int(values[field], field=field)
    values["candidate_streams"] = _harness2_stream_id_list(
        values["candidate_streams"], field="candidate_streams"
    )
    values["strategies"] = _harness2_string_list(
        values["strategies"], field="strategies"
    )
    values["memory_modes"] = _harness2_string_list(
        values["memory_modes"], field="memory_modes"
    )
    values["scope"] = _harness2_string_list(values["scope"], field="scope")
    if values["merge_policy"] not in _HARNESS2_MERGE_POLICIES:
        raise StreamConfigError(
            f"review.harness2: merge_policy must be one of "
            f"{list(_HARNESS2_MERGE_POLICIES)}, got "
            f"{values['merge_policy']!r}"
        )
    if values["fallback_policy"] not in _HARNESS2_FALLBACK_POLICIES:
        raise StreamConfigError(
            f"review.harness2: fallback_policy must be one of "
            f"{list(_HARNESS2_FALLBACK_POLICIES)}, got "
            f"{values['fallback_policy']!r}"
        )
    if values["min_candidates"] > values["candidates"]:
        raise StreamConfigError(
            f"review.harness2: min_candidates "
            f"({values['min_candidates']}) must not exceed candidates "
            f"({values['candidates']})"
        )
    if config is not None:
        # Потоки-кандидаты и assembler обязаны существовать в
        # review.streams; assembler — ОТДЕЛЬНЫЙ поток, не кандидат.
        try:
            known = {s.stream_id for s in config_streams(config)}
        except StreamConfigError as exc:
            raise StreamConfigError(
                f"review.harness2: cannot verify streams against "
                f"review.streams: {exc}"
            ) from exc
        unknown_candidates = [
            sid for sid in values["candidate_streams"] if sid not in known
        ]
        if unknown_candidates:
            raise StreamConfigError(
                f"review.harness2: candidate_streams {unknown_candidates} "
                f"do not exist in review.streams (known: {sorted(known)})"
            )
        if values["assembler_stream"] not in known:
            raise StreamConfigError(
                f"review.harness2: assembler_stream "
                f"{values['assembler_stream']} does not exist in "
                f"review.streams (known: {sorted(known)})"
            )
        if values["assembler_stream"] in values["candidate_streams"]:
            raise StreamConfigError(
                f"review.harness2: assembler_stream "
                f"{values['assembler_stream']} must not be part of "
                f"candidate_streams {list(values['candidate_streams'])}"
            )
    return values


def validate_harness2(
    section: Any,
    *,
    config: Mapping[str, Any] | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Строгая валидация секции ``review.harness2`` — fail-closed.

    Каждый ключ секции обязателен (отсутствующий ключ — ошибка, а не
    молчаливый default); env ``REVIEW_HARNESS2_*`` перекрывает файл тем же
    правилом мусора: невалидное значение — ошибка, не тихий дефолт. С
    ``config`` дополнительно сверяется существование
    ``candidate_streams``/``assembler_stream`` в ``review.streams``.
    Возвращает нормализованный конфиг-объект; включение движка решает
    поле ``enabled``, а не валидатор.
    """
    source = env if env is not None else os.environ
    return _harness2_section_values(
        section, config=config, overrides=_harness2_env_overrides(source)
    )


def harness2_config(
    config: Mapping[str, Any], env: Mapping[str, str] | None = None
) -> dict[str, Any] | None:
    """Декларативная конфигурация Harness² или ``None`` (секции нет).

    Секция ``review.harness2`` целиком опциональна: отсутствует (или явно
    ``null``) — валидатор молчит, поведение по умолчанию — схема
    выключена. Есть секция — строгая валидация (``validate_harness2``):
    неполная секция, лишний ключ или мусор — fail-closed, а не молчаливый
    default. Env-мусор ``REVIEW_HARNESS2_*`` — ошибка даже без секции.
    Возвращает конфиг-объект; движок включается только по ``enabled``.
    """
    if not isinstance(config, Mapping):
        raise StreamConfigError(
            f"invalid config {config!r}: expected a mapping"
        )
    source = env if env is not None else os.environ
    overrides = _harness2_env_overrides(source)
    review = config.get("review")
    section = review.get("harness2") if isinstance(review, Mapping) else None
    if section is None:
        return None
    return _harness2_section_values(
        section, config=config, overrides=overrides
    )


# --------------------------------------------------- immune review panel
# Декларативная секция ``immune_review`` (top-level fah.config.yml):
# Harness² decision panel для PR, затрагивающих immune-пути. ``enabled: true``
# (default) снимает жёсткий path-бан в пользу обязательной панели;
# ``enabled: false`` возвращает прежний hard ban. Env
# REVIEW_IMMUNE_REVIEW_ENABLED перекрывает файл строгим bool (канон
# provider_limits: мусор — fail-closed, значение не логируется).
_IMMUNE_REVIEW_ENV = "REVIEW_IMMUNE_REVIEW_ENABLED"


def immune_review_config(
    config: Mapping[str, Any] | None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Нормализованная секция ``immune_review``: ``{"enabled": bool}``.

    Секция опциональна: отсутствует (или ``null``) — ``enabled: true`` по
    умолчанию (default из дизайна). Присутствующая секция обязана быть
    mapping с единственным ключом ``enabled`` (bool); мусор — fail-closed
    ``StreamConfigError``. Env-оверрайд разбирается всегда, даже без секции.
    """
    source = env if env is not None else os.environ
    overrides: dict[str, Any] = {}
    raw = str(source.get(_IMMUNE_REVIEW_ENV) or "").strip()
    if raw:
        overrides["enabled"] = _harness2_env_bool(raw, name=_IMMUNE_REVIEW_ENV)
    section = config.get("immune_review") if isinstance(config, Mapping) else None
    if section is None:
        values: dict[str, Any] = {"enabled": True}
    else:
        if not isinstance(section, Mapping):
            raise StreamConfigError(
                f"invalid immune_review {section!r}: expected a mapping"
            )
        unknown = sorted(str(key) for key in set(section) - {"enabled"})
        if unknown:
            raise StreamConfigError(
                f"invalid immune_review: unknown fields {unknown}; "
                "expected ['enabled']"
            )
        values = {"enabled": section.get("enabled", True)}
    values.update(overrides)
    if not isinstance(values["enabled"], bool):
        raise StreamConfigError(
            f"immune_review: enabled must be a boolean, got {values['enabled']!r}"
        )
    return {"enabled": values["enabled"]}


def immune_review_enabled(
    config: Mapping[str, Any] | None,
    env: Mapping[str, str] | None = None,
) -> bool:
    """Включён ли Harness² decision panel для immune-путей (default true)."""
    return bool(immune_review_config(config, env=env)["enabled"])


def validate_streams(
    streams: Sequence[ReviewStream],
    *,
    config: Mapping[str, Any] | None = None,
) -> tuple[ReviewStream, ...]:
    """Строгая валидация списка потоков; любое нарушение — StreamConfigError.

    Требования: список непустой; stream_id — уникальные положительные int
    (bool не считается int); у каждого потока непустой список валидных
    model id и валидный ``key_env`` (если задан). Провайдер моделей потока
    обязан быть однородным, а явный ``key_env`` — принадлежать тому же
    провайдеру (``validate_stream_key_provider``; ``config`` уточняет
    семейства ключей). Верхней границы числа потоков нет: оно декларативно
    и не должно терять потоки срезом.

    Одна модель МОЖЕТ входить в разные потоки: поток — это слот
    одновременности (lease), а модель с ключом может выдерживать несколько
    задач (SubQ 5 на ключ); ёмкость ограничивает ключ, а не имя модели.
    Повтор модели в одном потоке бессмыслен и отсекается через
    ``_MAX_MODELS_PER_STREAM``/дедуп цепочки meta_review.
    """
    if isinstance(streams, (str, bytes)) or not isinstance(streams, Sequence):
        raise StreamConfigError(
            f"invalid streams {streams!r}: expected a sequence of ReviewStream"
        )
    if not streams:
        raise StreamConfigError("streams list is empty")
    seen_ids: set[int] = set()
    for stream in streams:
        if not isinstance(stream, ReviewStream):
            raise StreamConfigError(
                f"invalid stream {stream!r}: expected ReviewStream"
            )
        sid = stream.stream_id
        if isinstance(sid, bool) or not isinstance(sid, int) or sid < 1:
            raise StreamConfigError(
                f"invalid stream id {sid!r}: expected a positive integer"
            )
        if sid in seen_ids:
            raise StreamConfigError(f"duplicate stream id {sid}")
        seen_ids.add(sid)
        if stream.key_env is not None:
            # Каноническая нумерация обязательна уже здесь (пол семейства):
            # явный SUBQ_API_KEY_1/_17 не должен дожить до лимита.
            canonical_key_name(
                stream.key_env, field=f"stream {sid} key_env"
            )
        if isinstance(stream.models, str) or not isinstance(stream.models, tuple):
            raise StreamConfigError(
                f"stream {sid}: models must be a tuple of model ids"
            )
        if not stream.models:
            raise StreamConfigError(f"stream {sid}: models list is empty")
        if len(stream.models) > _MAX_MODELS_PER_STREAM:
            raise StreamConfigError(
                f"stream {sid}: too many models ({len(stream.models)}); "
                f"maximum is {_MAX_MODELS_PER_STREAM}"
            )
        for model in stream.models:
            _validate_model_name(model, field=f"stream {sid} model")
        # Смешанный поток и чужой key_env отклоняются здесь же: до выбора
        # ключа/lease, а не в момент отправки секрета на endpoint.
        validate_stream_key_provider(stream, config=config)
    return tuple(streams)


def parse_streams(
    raw: str | None,
    *,
    config: Mapping[str, Any] | None = None,
    config_path: str | os.PathLike[str] | None = None,
) -> tuple[ReviewStream, ...]:
    """Разобрать конфиг потоков из JSON (env ``REVIEW_STREAMS``) или конфига.

    ``None``/пустая строка → декларативные потоки ``fah.config.yml``
    (``review.streams``; ``config``/``config_path`` — для явного источника).
    Заданное значение — строго JSON-массив
    ``[{"stream_id": 1, "models": ["a/b", ...], "key_env": "..."}, ...]``;
    любой мусор — StreamConfigError (fail-closed), а не молчаливый default.
    """
    if raw is None or not str(raw).strip():
        if config is None:
            config = load_config(config_path)
        return config_streams(config)
    text = str(raw)
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        # Сырое значение env не выводится: в нём может оказаться секрет
        # (докстринг: значения не логируются). Только позиция ошибки.
        raise StreamConfigError(
            f"invalid {_STREAMS_ENV}: not valid JSON: {exc}"
        ) from exc
    except (ValueError, RecursionError) as exc:
        # int()-предел на огромном числе и глубокая вложенность: мусор,
        # не трейсбек (JSONDecodeError уже пойман выше).
        raise StreamConfigError(
            f"invalid {_STREAMS_ENV}: invalid number or "
            f"nesting: {exc}"
        ) from exc
    return _streams_from_payload(
        payload, source=_STREAMS_ENV, config=config
    )


def load_streams(env: dict[str, str] | None = None) -> tuple[ReviewStream, ...]:
    """Потоки из env (``REVIEW_STREAMS``) или fah.config.yml; мусор — ошибка."""
    source = env if env is not None else os.environ
    return parse_streams(source.get(_STREAMS_ENV))


def stream_by_id(
    streams: Sequence[ReviewStream], stream_id: int
) -> ReviewStream:
    """Найти поток по номеру; неизвестный номер — StreamConfigError."""
    for stream in streams:
        if stream.stream_id == stream_id:
            return stream
    known = ", ".join(str(s.stream_id) for s in streams)
    raise StreamConfigError(
        f"unknown review stream {stream_id!r}; known streams: {known}"
    )


def parse_stream_ids(raw: str | None) -> list[int] | None:
    """Разобрать comma-list номеров потоков (``"2,3"``); None/пусто → None.

    Мусор (не-числа, отрицательные, дубликаты, пустые записи) —
    StreamConfigError; порядок сохраняется.
    """
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    parts = text.split(",")
    if any(not part.strip() for part in parts):
        raise StreamConfigError(
            f"invalid fallback streams {raw!r}: empty entry in comma-list"
        )
    ids: list[int] = []
    for part in parts:
        token = part.strip()
        if not re.fullmatch(r"[0-9]+", token):
            raise StreamConfigError(
                f"invalid fallback streams {raw!r}: "
                f"{token!r} is not a stream number"
            )
        try:
            value = int(token)
        except ValueError as exc:
            # int()-предел цифр (Python 3.11+): мусор, не StreamConfigError.
            raise StreamConfigError(
                "invalid fallback streams: stream number has too many digits"
            ) from exc
        if value < 1:
            raise StreamConfigError(
                f"invalid fallback streams {raw!r}: stream numbers are >= 1"
            )
        if value in ids:
            raise StreamConfigError(
                f"invalid fallback streams {raw!r}: duplicate stream {value}"
            )
        ids.append(value)
    return ids


def ordered_stream_ids(
    primary_stream_id: int,
    fallback_stream_ids: Iterable[int] | None = None,
    streams: Sequence[ReviewStream] | None = None,
) -> list[int]:
    """Полный упорядоченный список потоков для failover.

    Primary первым; затем fallback'и в заданном порядке (default — все
    остальные потоки по возрастанию номеров); дубликаты убираются,
    неизвестные номера — StreamConfigError.
    """
    ordered = validate_streams(
        streams if streams is not None else load_streams()
    )
    known = {s.stream_id for s in ordered}
    if isinstance(primary_stream_id, bool) or not isinstance(
        primary_stream_id, int
    ):
        raise StreamConfigError(
            f"invalid primary stream {primary_stream_id!r}: expected an integer"
        )
    if primary_stream_id not in known:
        raise StreamConfigError(
            f"unknown primary review stream {primary_stream_id}; "
            f"known streams: {', '.join(str(s) for s in sorted(known))}"
        )
    chain = [primary_stream_id]
    if fallback_stream_ids is None:
        chain.extend(
            s.stream_id
            for s in sorted(ordered, key=lambda item: item.stream_id)
            if s.stream_id != primary_stream_id
        )
    else:
        for sid in fallback_stream_ids:
            if isinstance(sid, bool) or not isinstance(sid, int):
                raise StreamConfigError(
                    f"invalid fallback stream {sid!r}: expected an integer"
                )
            if sid not in known:
                raise StreamConfigError(
                    f"unknown fallback review stream {sid}; known streams: "
                    + ", ".join(str(s) for s in sorted(known))
                )
            if sid not in chain:
                chain.append(sid)
    return chain


# ------------------------------------------------------------------ leases
def _parse_created_at(raw: object) -> float | None:
    """GitHub ISO-timestamp → epoch seconds; мусор → None."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        moment = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.timestamp()


def _lease_timestamp(run: dict[str, Any], lease_id: int) -> float:
    """Timestamp создания lease: ``created_at``, иначе live ``started_at``.

    Check-runs API может не отдавать ``created_at`` у check run (live-ответ
    содержит ``started_at``/``completed_at``); ``created_at`` поддерживается
    для старых payload'ов и фейков. Мусор вместо timestamp у активной lease
    — явная ошибка, а не тихий пропуск потока (иначе поток выглядел бы
    свободным и его занял бы второй держатель).
    """
    created_raw = run.get("created_at")
    if created_raw is not None:
        created = _parse_created_at(created_raw)
        if created is None:
            raise LeasePayloadError(
                f"lease {lease_id} has invalid created_at {created_raw!r}"
            )
        return created
    started = _parse_created_at(run.get("started_at"))
    if started is None:
        raise LeasePayloadError(
            f"lease {lease_id} has neither valid created_at nor started_at"
        )
    return started


def _active_lease(
    run: Any, *, now_ts: float, ttl_seconds: int
) -> dict[str, Any] | None:
    """Одна активная lease из check run; ``None`` = поток не держит.

    Жёсткая валидация формы активной lease (мусорный payload → явный
    ``LeasePayloadError``, без fallback и без тихого retry):

    - объект, имя ``LEASE_CHECK_NAME``, положительный int ``id``;
    - статус queued/in_progress: другой статус поток не занимает;
    - timestamp (``created_at``/``started_at``) внутри TTL; старше TTL —
      умерший прогон, поток не держит;
    - вложенный ``output.title`` точной формы
      ``stream=<N>[ key_env=<ENV>]``;
    - ``stream < 1`` не занимает поток (мусорный 0/отрицательный).

    Возвращает ``{"lease_id", "stream", "key_env", "created_at", "run_id"}``.
    """
    if not isinstance(run, dict):
        raise LeasePayloadError(f"check-run is not an object: {run!r}")
    if str(run.get("status") or "") not in _ACTIVE_LEASE_STATUSES:
        # Ответ API с другим статусом не делает поток занятым.
        return None
    if str(run.get("name") or "") != LEASE_CHECK_NAME:
        raise LeasePayloadError(
            f"check-run {run.get('id')!r} has unexpected name "
            f"{run.get('name')!r}; expected {LEASE_CHECK_NAME!r}"
        )
    lease_id = run.get("id")
    if isinstance(lease_id, bool) or not isinstance(lease_id, int) or lease_id <= 0:
        raise LeasePayloadError(f"lease check-run has invalid id {lease_id!r}")
    created = _lease_timestamp(run, lease_id)
    if (now_ts - created) > ttl_seconds:
        return None
    output = run.get("output")
    if not isinstance(output, dict):
        raise LeasePayloadError(
            f"lease {lease_id} output is not an object: {output!r}"
        )
    title = output.get("title")
    if not isinstance(title, str):
        raise LeasePayloadError(
            f"lease {lease_id} output.title is not a string: {title!r}"
        )
    match = _TITLE_STREAM_RE.fullmatch(title)
    if match is None:
        raise LeasePayloadError(
            f"lease {lease_id} output.title {title!r} is not exactly "
            "'stream=<N>[ key_env=<ENV>]'"
        )
    try:
        sid = int(match.group(1))
    except ValueError as exc:
        # int() в Python 3.11+ ограничен 4300 цифрами: мусорный title с
        # огромным числом — LeasePayloadError, а не трейсбек листинга.
        raise LeasePayloadError(
            f"lease {lease_id} output.title stream number is invalid: {exc}"
        ) from exc
    if sid < 1:
        return None
    key_env = match.group(2) or ""
    if key_env:
        try:
            key_env = _validate_key_env(key_env, field="lease key_env")
        except StreamConfigError as exc:
            raise LeasePayloadError(str(exc)) from exc
    return {
        "lease_id": lease_id,
        "stream": sid,
        "key_env": key_env,
        "created_at": created,
        "run_id": str(run.get("external_id") or ""),
    }


def parse_leases(
    check_runs: Iterable[Any],
    *,
    now_ts: float,
    ttl_seconds: int = LEASE_TTL_SECONDS,
) -> list[dict[str, Any]]:
    """Активные lease'и из списка check runs — по ФАКТИЧЕСКИ занятым потокам.

    Активная lease: check run с именем ``LEASE_CHECK_NAME``, статус
    queued/in_progress, timestamp внутри TTL (lease старше TTL — от
    умершего прогона: capacity не держит) и валидным
    ``stream=<N>[ key_env=<ENV>]`` в ``output.title`` (так заголовок отдаёт
    live API check-runs). Completed/просроченные lease'и пропускаются.

    Мусорный payload активной lease (не объект, чужое имя, битый id,
    невалидный timestamp, non-object ``output``, нестроковый/неверный
    ``title``, обрезанный или лишний мусор) НЕ маскируется: явный
    ``LeasePayloadError`` с причиной. Молчаливый пропуск сделал бы поток
    «свободным» и допустил бы второго держателя.

    Дубли одной lease (id повторяется при сдвиге границы страниц
    пагинации) считаются один раз. Если строки одного id противоречат
    друг другу по ``stream``/``key_env``, это мусорный payload: явный
    ``LeasePayloadError``, а не выбор первой строки (иначе занятый поток
    мог бы потеряться).

    Возвращает ``[{"lease_id", "stream", "key_env", "created_at",
    "run_id"}]``.
    """
    leases: list[dict[str, Any]] = []
    seen: dict[int, dict[str, Any]] = {}
    for run in check_runs:
        lease = _active_lease(run, now_ts=now_ts, ttl_seconds=ttl_seconds)
        if lease is None:
            continue
        previous = seen.get(lease["lease_id"])
        if previous is not None:
            if (previous["stream"], previous["key_env"]) != (
                lease["stream"],
                lease["key_env"],
            ):
                raise LeasePayloadError(
                    f"lease {lease['lease_id']} appears with conflicting "
                    f"stream/key_env: {previous['stream']}/"
                    f"{previous['key_env'] or '-'} vs {lease['stream']}/"
                    f"{lease['key_env'] or '-'}"
                )
            continue
        seen[lease["lease_id"]] = lease
        leases.append(lease)
    return leases


def busy_stream_ids(leases: Iterable[dict[str, Any]]) -> set[int]:
    """Множество фактически занятых потоков из активных lease'ов."""
    busy: set[int] = set()
    for lease in leases:
        sid = lease.get("stream") if isinstance(lease, dict) else None
        if isinstance(sid, int) and not isinstance(sid, bool) and sid > 0:
            busy.add(sid)
    return busy


def busy_key_counts(
    leases: Iterable[dict[str, Any]],
    streams: Sequence[ReviewStream] | None = None,
    *,
    identity: Mapping[str, str] | None = None,
) -> dict[str, int]:
    """Занятость по env-именам ключей из активных lease'ов (только имена).

    ``key_env`` lease'а берётся из заголовка; старые lease'ы без него
    относятся к ключу своего потока по декларативной схеме. Неизвестный
    поток без key_env пропускается (stream-занятость он всё равно держит
    через ``busy_stream_ids``).

    ``identity`` (см. ``key_identity_map``) схлопывает alias-имена одного
    ключа: две lease'а на одно значение под разными именами считаются как
    две задачи ОДНОГО ключа, а не двух разных.
    """
    ordered = validate_streams(
        streams if streams is not None else load_streams()
    )
    by_id = {stream.stream_id: stream for stream in ordered}
    counts: dict[str, int] = {}
    for lease in leases:
        if not isinstance(lease, dict):
            continue
        name = str(lease.get("key_env") or "")
        if not name:
            sid = lease.get("stream")
            stream = by_id.get(sid) if isinstance(sid, int) else None
            if stream is None:
                continue
            name = stream_key_env(stream)
        name = _validate_key_env(name, field="lease key_env")
        canonical = (
            str(identity.get(name) or name) if identity is not None else name
        )
        counts[canonical] = counts.get(canonical, 0) + 1
    return counts


def _busy_ids(busy_stream_ids: Iterable[int]) -> set[int]:
    busy: set[int] = set()
    for raw in busy_stream_ids:
        if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
            raise StreamConfigError(
                f"invalid busy stream id {raw!r}: expected a positive integer"
            )
        busy.add(raw)
    return busy


def _validated_key_limits(
    key_limits: Mapping[str, int] | None,
    busy_key_counts: Mapping[str, int] | None,
) -> tuple[dict[str, int] | None, dict[str, int]]:
    """Проверить декларативные лимиты и занятость ключей (только имена/числа)."""
    if key_limits is None:
        return None, {}
    if not isinstance(key_limits, Mapping):
        raise StreamConfigError(
            f"invalid key limits {key_limits!r}: expected a mapping"
        )
    limits: dict[str, int] = {}
    for raw_name, raw_limit in key_limits.items():
        name = _validate_key_env(raw_name, field="key limit")
        if isinstance(raw_limit, bool) or not isinstance(raw_limit, int) or raw_limit < 1:
            raise StreamConfigError(
                f"invalid key limit for {name}: expected a positive integer"
            )
        limits[name] = raw_limit
    counts: dict[str, int] = {}
    for raw_name, raw_count in (busy_key_counts or {}).items():
        name = _validate_key_env(raw_name, field="busy key")
        if isinstance(raw_count, bool) or not isinstance(raw_count, int) or raw_count < 0:
            raise StreamConfigError(
                f"invalid busy count for {name}: expected a non-negative integer"
            )
        counts[name] = raw_count
    return limits, counts


def _key_busy_note(
    limits: Mapping[str, int] | None, key_busy: Mapping[str, int]
) -> str:
    """Audit-хвост «keys busy/limit» для capacity-ошибок (только имена)."""
    if limits is None:
        return ""
    return "; keys busy/limit: " + ", ".join(
        f"{name} {key_busy.get(name, 0)}/{limits[name]}"
        for name in sorted(limits)
    )


def _stream_available(
    stream: ReviewStream,
    busy: set[int],
    limits: Mapping[str, int] | None,
    key_busy: Mapping[str, int],
    identity: Mapping[str, str] | None,
) -> bool:
    """Доступен ли поток: не занят lease'ом и ключ не исчерпал лимит.

    Единая проверка для lowest-free выбора и force-потока ручного теста:
    занятый поток или исчерпанный ключ делает поток недоступным, а не
    поводом подменить его другим.
    """
    if stream.stream_id in busy:
        return False
    if limits is None:
        return True
    name = stream_key_env(stream)
    canonical = str(identity.get(name) or name) if identity is not None else name
    limit = limits.get(canonical)
    if limit is None:
        raise StreamConfigError(
            f"stream {stream.stream_id}: key {canonical} has no "
            "declarative limit"
        )
    return key_busy.get(canonical, 0) < limit


def select_stream(
    busy_stream_ids: Iterable[int],
    streams: Sequence[ReviewStream] | None = None,
    *,
    key_limits: Mapping[str, int] | None = None,
    busy_key_counts: Mapping[str, int] | None = None,
    identity: Mapping[str, str] | None = None,
) -> int:
    """Свободный поток: сначала SubQ (если есть и свободен), иначе с
    наименьшим номером; исчерпание — StreamCapacityError.

    Канон UVA-12: lowest-numbered free stream; все потоки заняты — ЯВНАЯ
    ошибка (fail-closed), общего занятого потока/shared нет. SubQ-исключение
    (предложение владельца 2026-12-18): безлимитный провайдер отдельным
    ключом не делит очередь с NVIDIA, поэтому его свободный поток
    предпочтительнее; занят он — действует lowest-free как раньше.

    ``key_limits`` (декларативные лимиты задач на ключ) и
    ``busy_key_counts`` (занятость по именам ключей из lease'ов) включают
    мульти-ключевую ёмкость: поток с исчерпанным ключом пропускается, но
    ключ не подменяется чужим. ``identity`` (см. ``key_identity_map``)
    канонизирует имя ключа потока ДО обоих lookup'ов: alias-имена одного
    ключа не дают ложного «нет лимита». ``None`` (default) — прежнее
    поведение только по потокам.
    """
    ordered = validate_streams(
        streams if streams is not None else load_streams()
    )
    busy = _busy_ids(busy_stream_ids)
    limits, key_busy = _validated_key_limits(key_limits, busy_key_counts)

    def available(stream: ReviewStream) -> bool:
        return _stream_available(stream, busy, limits, key_busy, identity)

    for stream in ordered:
        if available(stream) and stream_provider(stream) == "subq":
            return stream.stream_id
    for stream in ordered:
        if available(stream):
            return stream.stream_id
    known = ", ".join(str(s.stream_id) for s in ordered)
    raise StreamCapacityError(
        "all review streams are busy "
        f"(occupied: {sorted(busy)}; known streams: {known}"
        f"{_key_busy_note(limits, key_busy)}); "
        "no free stream — выбор невозможен, нужен свободный поток"
    )


def _normalize_single_stream(value: Any, *, field: str) -> int | None:
    """Нормализовать одиночный номер потока (payload/force) без трейсбеков.

    ``None`` и пустая строка → ``None`` (значение не задано); строка —
    comma-list ровно из одного номера (общий строгий ``parse_stream_ids``);
    ``bool``/нечисловой объект/``inf``/``nan`` — ``StreamConfigError``,
    а не ``ValueError``/``OverflowError``.
    """
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if isinstance(value, str):
        parsed = parse_stream_ids(value)
        if parsed is None or len(parsed) != 1:
            raise StreamConfigError(
                f"invalid {field} {value!r}: expected a single stream number"
            )
        return parsed[0]
    if isinstance(value, bool):
        raise StreamConfigError(
            f"invalid {field} {value!r}: expected an integer"
        )
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise StreamConfigError(
            f"invalid {field} {value!r}: expected an integer"
        ) from exc


def select_review_stream(
    *,
    payload_stream: int | str | None,
    busy_stream_ids: Iterable[int],
    streams: Sequence[ReviewStream] | None = None,
    key_limits: Mapping[str, int] | None = None,
    busy_key_counts: Mapping[str, int] | None = None,
    identity: Mapping[str, str] | None = None,
    force_stream: int | str | None = None,
) -> dict[str, Any]:
    """Выбор потока по ФАКТИЧЕСКИ занятым id (lease'и) — без аппроксимаций.

    Возвращает машиночитаемый выбор с audit-метаданными::

        {"stream": 2, "stream_source": "payload", "key_env": "SUBQ_API_KEY",
         "busy_stream_ids": [1], "fallback_streams": "1,3"}

    - выбранный поток — всегда lowest free по переданному множеству
      занятых (канон UVA-12); все заняты → ``StreamCapacityError``;
    - ``key_limits``/``busy_key_counts`` учитывают ёмкость ключа (см.
      ``select_stream``), ``identity`` канонизирует alias-имена;
      ``key_env`` выбранного потока возвращается для аудита (только имя,
      без значения);
    - ``payload_stream`` (выбор dispatcher'а) — предпочтение: если он
      совпал с lowest free, ``stream_source=payload``; если dispatcher
      выбрал занятый/не-минимальный поток, ревьюер берёт lowest free
      (``stream_source=lowest_free``) — свежий список важнее payload;
    - без payload — ``stream_source=computed``;
    - ``force_stream`` (ручной workflow_dispatch с явным inputs.stream) —
      АВТОРИТЕТЕН: занимается именно он (``stream_source=forced``), если
      свободен и его ключ не исчерпан. Занят/неизвестен/ключ исчерпан →
      явная fail-closed ошибка (``StreamCapacityError``/
      ``StreamConfigError``), без тихой подмены другим потоком. ``None``
      (default) сохраняет прежнее поведение payload-предпочтения.
    """
    ordered = validate_streams(
        streams if streams is not None else load_streams()
    )
    busy = _busy_ids(busy_stream_ids)
    limits, key_busy = _validated_key_limits(key_limits, busy_key_counts)
    normalized_force = _normalize_single_stream(force_stream, field="force stream")
    if normalized_force is not None:
        forced = stream_by_id(ordered, normalized_force)
        if not _stream_available(forced, busy, limits, key_busy, identity):
            raise StreamCapacityError(
                f"forced stream {forced.stream_id} is unavailable "
                f"(occupied: {sorted(busy)}"
                f"{_key_busy_note(limits, key_busy)}); refusing to silently "
                "select another stream"
            )
        fallbacks = [
            s.stream_id for s in ordered if s.stream_id != forced.stream_id
        ]
        return {
            "stream": forced.stream_id,
            "stream_source": "forced",
            "key_env": stream_key_env(forced),
            "busy_stream_ids": sorted(busy),
            "fallback_streams": ",".join(str(s) for s in fallbacks),
        }
    chosen = select_stream(
        busy,
        ordered,
        key_limits=key_limits,
        busy_key_counts=busy_key_counts,
        identity=identity,
    )
    normalized_payload = _normalize_single_stream(
        payload_stream, field="payload stream"
    )
    if normalized_payload is not None:
        stream_by_id(ordered, normalized_payload)  # unknown — StreamConfigError
    if normalized_payload is None:
        source = "computed"
    elif normalized_payload == chosen:
        source = "payload"
    else:
        source = "lowest_free"
    fallbacks = [s.stream_id for s in ordered if s.stream_id != chosen]
    return {
        "stream": chosen,
        "stream_source": source,
        "key_env": stream_key_env(stream_by_id(ordered, chosen)),
        "busy_stream_ids": sorted(busy),
        "fallback_streams": ",".join(str(s) for s in fallbacks),
    }


def resolve_lease_race(
    *,
    my_lease_id: int,
    my_stream: int,
    leases: Iterable[dict[str, Any]],
) -> bool:
    """Детерминированный тай-брейк гонки lease: побеждает меньший id.

    Возвращает True, если моя lease — старейшая активная на моём потоке
    (гонок нет или я создан раньше всех); False — есть другая активная
    lease на том же потоке с меньшим id: проигравший завершает свою lease
    и берёт следующий свободный поток.
    """
    for lease in leases:
        if not isinstance(lease, dict):
            continue
        if lease.get("stream") != my_stream:
            continue
        other_id = lease.get("lease_id")
        if isinstance(other_id, bool) or not isinstance(other_id, int):
            continue
        if other_id != my_lease_id and other_id < my_lease_id:
            return False
    return True


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    print(
        "review_streams.py — библиотека конфигурации потоков; CLI выбора "
        "lease: scripts/stream_lease.py acquire|release",
        file=sys.stderr,
    )
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
