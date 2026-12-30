#!/usr/bin/env python3
"""Выбрать ИМЯ секрета ревьюера по декларативному конфигу.

NVIDIA Q1 (issue): base NVIDIA_API_KEY и нечётные NVIDIA_API_KEY_1/3/5…
NVIDIA Q2 (service): чётные NVIDIA_API_KEY_2/4/6…
Reviewer-цепочка (``--chain review``) декларативна: порядок и имена задаёт
владелец в ``review.key_chain`` файла fah.config.yml. Запись ``subq`` =
SUBQ_API_KEY (ключ 1), ``subq-2..16`` = SUBQ_API_KEY_2..16 (канон
allowlist'а), ``nvidia`` = service-очередь NVIDIA Q2. Explicit
REVIEW_API_KEY остаётся первым override'ом; NVIDIA-запись резолвится
последним fallback'ом. Отсутствующий ключ пропускается к следующему;
пустая цепочка/мусорные имена не подменяются чужим ключом (fail-closed).

Явный алиас из fah.config.yml имеет приоритет. Если алиас недоступен,
чётный ключ выбирается динамически из ограниченного набора NVIDIA_API_KEY_1..16:
добавление _4 не требует изменений кода/variables. Возвращается только имя,
не значение. Полный toJSON(secrets) не используется: workflow передаёт в шаг
только явные имена из allowlist (NVIDIA Q2, SubQ family, REVIEW_API_KEY).
"""
from __future__ import annotations

import argparse
import errno
import os
import re
import stat
from pathlib import Path
from typing import Mapping

import yaml

_KEY_RE = re.compile(r"NVIDIA_API_KEY_([0-9]+)$")
# Allowlist нумерованных ключей владельца: верхняя граница имени, не ёмкость.
_KEY_INDEX_MAX = 16
# Канонический старт SubQ-семейства: SUBQ_API_KEY = ключ 1, дальше _2..16;
# SUBQ_API_KEY_1 не существует и игнорируется как мусор.
_SUBQ_INDEX_START = 2
_REVIEW_KEY_ENV = "REVIEW_API_KEY"
_SUBQ_KEY_ENV = "SUBQ_API_KEY"
# Декларативная reviewer-цепочка: review.key_chain в fah.config.yml.
_CHAIN_FIELD = "key_chain"
# Потолок чтения декларативного fah.config.yml (operator-конфиг): реальный
# файл ~10 КБ; 256 КиБ выровнен с MAX_CONFIG_BYTES из scripts/review_streams.py
# и MAX_MANIFEST_BYTES манифестов. Читаем limit + 1 байт; превышение/симлинк/
# не-regular — OSError (fail-closed без unbounded read()).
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
_CHAIN_NVIDIA = "nvidia"
# subq = base (ключ 1), subq-<n> = номерной ключ семейства.
_CHAIN_SUBQ_RE = re.compile(r"subq(?:-([0-9]+))?$")


def _numbered(secrets: Mapping[str, object], queue: str) -> list[int]:
    parity = 1 if queue == "issue" else 0
    result: list[int] = []
    for name, value in secrets.items():
        match = _KEY_RE.fullmatch(name)
        if not (match and str(value or "").strip()):
            continue
        raw = match.group(1)
        # Канонический allowlist NVIDIA_API_KEY_1..16: _0, ведущие нули
        # (_02 давал бы несуществующее имя NVIDIA_API_KEY_2) и номера
        # > _KEY_INDEX_MAX (_18) — мусор, а не кандидаты.
        if len(raw) > len(str(_KEY_INDEX_MAX)) or raw.startswith("0"):
            continue
        try:
            index = int(raw)
        except (ValueError, OverflowError):
            # Мусорное имя с гигантским номером не должно ронять выбор ключа.
            continue
        if not 1 <= index <= _KEY_INDEX_MAX or index % 2 != parity:
            continue
        result.append(index)
    return sorted(result)


def select_secret_name(
    config: Mapping[str, object], secrets: Mapping[str, object], queue: str, discriminator: int = 0
) -> str:
    if queue not in ("issue", "service"):
        raise ValueError("queue must be issue or service")
    if discriminator < 0:
        raise ValueError("discriminator must be >= 0")
    providers = config.get("providers") if isinstance(config, Mapping) else None
    nvidia = (providers or {}).get("nvidia") if isinstance(providers, Mapping) else None
    if isinstance(nvidia, Mapping):
        configured_queue = str(nvidia.get("queue") or "").strip()
        if configured_queue and configured_queue != queue:
            raise ValueError(f"config queue {configured_queue!r} does not match requested {queue!r}")
    alias = str((nvidia or {}).get("secret") or "").strip() if isinstance(nvidia, Mapping) else ""
    if alias and str(secrets.get(alias) or "").strip():
        return alias
    candidates = _numbered(secrets, queue)
    if candidates:
        return f"NVIDIA_API_KEY_{candidates[discriminator % len(candidates)]}"
    if queue == "issue" and str(secrets.get("NVIDIA_API_KEY") or "").strip():
        return "NVIDIA_API_KEY"
    expected = "even (Q2)" if queue == "service" else "odd/base (Q1)"
    raise ValueError(f"no available NVIDIA secret for queue {queue}; expected {expected}")


def _provider_entry(config: Mapping[str, object], provider: str) -> Mapping[str, object]:
    """Декларативный блок ``providers.<provider>`` (или пустой mapping)."""
    providers = config.get("providers") if isinstance(config, Mapping) else None
    entry = (providers or {}).get(provider) if isinstance(providers, Mapping) else None
    return entry if isinstance(entry, Mapping) else {}


def _live(secrets: Mapping[str, object], name: str) -> bool:
    """Имя задано живым значением; само значение наружу не возвращается."""
    return bool(str(secrets.get(name) or "").strip())


def numbered_family_names(
    secrets: Mapping[str, object],
    base: str,
    start_index: int = _SUBQ_INDEX_START,
) -> list[str]:
    """Живые имена семейства ``base`` + ``base_<start>..16`` в каноне.

    Опрашиваются только канонические имена allowlist'а (ASCII-цифры, без
    leading zero, в диапазоне): мусорные имена вроде ``_0``/``_02``/``_18``
    игнорируются. Ключ 1 (``base``) идёт первым. Одно и то же ЗНАЧЕНИЕ под
    разными именами (alias) считается одним ключом; значения не
    возвращаются и не логируются.
    """
    if isinstance(start_index, bool) or not isinstance(start_index, int):
        raise ValueError("key index start must be an integer")
    first = max(start_index, _SUBQ_INDEX_START)
    if first > _KEY_INDEX_MAX:
        raise ValueError(
            f"key index start {first} is outside the allowlist "
            f"{_SUBQ_INDEX_START}..{_KEY_INDEX_MAX}"
        )
    seen_values: list[str] = []
    names: list[str] = []
    for name in [base] + [
        f"{base}_{index}" for index in range(first, _KEY_INDEX_MAX + 1)
    ]:
        value = str(secrets.get(name) or "").strip()
        if not value or value in seen_values:
            continue
        seen_values.append(value)
        names.append(name)
    return names


def _canonical_subq_index(raw: str, start: int) -> str | None:
    """Канонический номер семейства SubQ (allowlist #41) или None.

    Принимаются только ASCII-цифры без leading zero в диапазоне
    ``start..16``: ``_1`` не существует (base = ключ 1), ``_0``/``_02``/
    ``_17``/суффиксы не становятся кандидатами.
    """
    if not isinstance(raw, str) or not raw.isascii() or not raw.isdigit():
        return None
    # Ограничиваем длину до int(): гигантская строка цифр иначе падает
    # ValueError (лимит int_max_str_digits) или ест память — это мусор.
    if len(raw) > len(str(_KEY_INDEX_MAX)):
        return None
    try:
        index = int(raw)
    except (ValueError, OverflowError):
        return None
    if str(index) != raw:
        return None
    if not (start <= index <= _KEY_INDEX_MAX):
        return None
    return raw


def review_key_chain(config: Mapping[str, object]) -> list[str]:
    """Канонический порядок reviewer-ключа из ``review.key_chain``.

    Возвращает только ИМЕНА секретов в порядке владельца; ``nvidia`` всегда
    резолвится последним fallback'ом (даже если записан раньше). Мусорные
    записи игнорируются, дубликаты схлопываются. Отсутствие/пустота цепочки
    или отсутствие валидных имён — fail-closed с явной причиной; значения
    секретов сюда не попадают и наружу не возвращаются.
    """
    review = config.get("review") if isinstance(config, Mapping) else None
    chain = review.get(_CHAIN_FIELD) if isinstance(review, Mapping) else None
    if chain is None:
        raise ValueError(
            "no available reviewer key: review.key_chain is not configured "
            "in fah.config.yml"
        )
    if not isinstance(chain, list):
        raise ValueError(
            "no available reviewer key: review.key_chain must be a list of "
            "key names (subq, subq-2..16, nvidia)"
        )
    if not chain:
        raise ValueError(
            "no available reviewer key: review.key_chain is empty in fah.config.yml"
        )
    subq = _provider_entry(config, "subq")
    base = str(subq.get("secret") or subq.get("key_family") or _SUBQ_KEY_ENV).strip()
    if base != _SUBQ_KEY_ENV:
        raise ValueError(
            "no available reviewer key: providers.subq.secret must be "
            f"{_SUBQ_KEY_ENV} (canonical family)"
        )
    start = subq.get("key_index_start", _SUBQ_INDEX_START)
    if isinstance(start, bool) or not isinstance(start, int) or not (
        _SUBQ_INDEX_START <= start <= _KEY_INDEX_MAX
    ):
        raise ValueError(
            "no available reviewer key: providers.subq.key_index_start is "
            f"outside the canonical allowlist {_SUBQ_INDEX_START}..{_KEY_INDEX_MAX}"
        )
    names: list[str] = []
    nvidia = False
    for entry in chain:
        if not isinstance(entry, str):
            continue
        token = entry.strip()
        if token == _CHAIN_NVIDIA:
            nvidia = True
            continue
        match = _CHAIN_SUBQ_RE.fullmatch(token)
        if not match:
            continue
        raw = match.group(1)
        if raw is None:
            name = base
        else:
            index = _canonical_subq_index(raw, start)
            if index is None:
                continue
            name = f"{base}_{index}"
        if name not in names:
            names.append(name)
    if nvidia:
        names.append(_CHAIN_NVIDIA)
    if not names:
        raise ValueError(
            "no available reviewer key: review.key_chain has no valid entries "
            "(expected subq, subq-2..16 or nvidia)"
        )
    return names


def select_review_key_name(
    config: Mapping[str, object],
    secrets: Mapping[str, object],
    discriminator: int = 0,
) -> str:
    """Имя reviewer-ключа по декларативной цепочке (только имя).

    Приоритет: explicit ``REVIEW_API_KEY`` -> ``review.key_chain`` из
    fah.config.yml (порядок задаёт владелец; ``nvidia`` — последний
    fallback). Отсутствующий ключ пропускается к следующему; пустая цепочка
    — явная fail-closed ошибка с причиной, без подстановки чужого ключа.
    """
    if discriminator < 0:
        raise ValueError("discriminator must be >= 0")
    if _live(secrets, _REVIEW_KEY_ENV):
        return _REVIEW_KEY_ENV
    chain = review_key_chain(config)
    nvidia = _CHAIN_NVIDIA in chain
    for name in chain:
        if name == _CHAIN_NVIDIA:
            continue
        if _live(secrets, name):
            return name
    if nvidia:
        try:
            name = select_secret_name(config, secrets, "service", discriminator)
        except ValueError as exc:
            raise ValueError(
                "no available reviewer key: chain "
                f"[{', '.join(chain)}] exhausted; NVIDIA Q2 is unavailable"
            ) from exc
        if name == _SUBQ_KEY_ENV or name.startswith(f"{_SUBQ_KEY_ENV}_"):
            # Конфиг не может подменить NVIDIA-ключ SubQ-ключом: чужой
            # секрет не уходит на другой endpoint. Наружу только имя.
            raise ValueError(
                "no available reviewer key: nvidia entry resolved to a SubQ "
                f"key name {name}; cross-provider substitution is forbidden"
            )
        return name
    raise ValueError(
        "no available reviewer key: chain "
        f"[{', '.join(chain)}] exhausted; no nvidia fallback declared"
    )


def bounded_secret_values(
    env: Mapping[str, str],
    config: Mapping[str, object] | None = None,
    queue: str | None = None,
) -> dict[str, str]:
    """Только разрешённые переменные ревьюера, не весь секретный JSON."""
    allowed = {_REVIEW_KEY_ENV, "NVIDIA_API_KEY", "VERIFY_NVIDIA_API_KEY", _SUBQ_KEY_ENV}
    allowed.update(f"NVIDIA_API_KEY_{index}" for index in range(1, _KEY_INDEX_MAX + 1))
    allowed.update(
        f"{_SUBQ_KEY_ENV}_{index}" for index in range(_SUBQ_INDEX_START, _KEY_INDEX_MAX + 1)
    )
    providers = config.get("providers") if isinstance(config, Mapping) else None
    if isinstance(providers, Mapping):
        for provider_name, entry in providers.items():
            if not isinstance(entry, Mapping):
                continue
            secret_name = str(entry.get("secret") or "").strip()
            if not secret_name:
                continue
            if provider_name == "nvidia" and queue is not None:
                configured_queue = str(entry.get("queue") or "").strip()
                if configured_queue and configured_queue != queue:
                    allowed.discard(secret_name)
                    continue
            allowed.add(secret_name)
    return {name: env[name] for name in allowed if str(env.get(name) or "").strip()}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default="fah.config.yml")
    parser.add_argument("--queue", choices=("issue", "service"))
    parser.add_argument(
        "--chain",
        choices=("review",),
        help="review: explicit REVIEW_API_KEY -> review.key_chain from fah.config.yml",
    )
    parser.add_argument("--discriminator", type=int, default=0)
    args = parser.parse_args()
    if (args.queue is None) == (args.chain is None):
        parser.error("exactly one of --queue or --chain is required")
    config = yaml.safe_load(_read_config_text(Path(args.config))) or {}
    target_queue = "service" if args.chain == "review" else args.queue
    secrets = bounded_secret_values(os.environ, config, queue=target_queue)
    if args.chain == "review":
        print(select_review_key_name(config, secrets, args.discriminator))
    else:
        print(select_secret_name(config, secrets, args.queue, args.discriminator))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
