#!/usr/bin/env python3
"""Выбрать ИМЯ секрета ревьюера по декларативному конфигу.

NVIDIA Q1 (issue): base NVIDIA_API_KEY и нечётные NVIDIA_API_KEY_1/3/5…
NVIDIA Q2 (service): чётные NVIDIA_API_KEY_2/4/6…
Reviewer-цепочка (``--chain review``): explicit REVIEW_API_KEY ->
SUBQ_API_KEY -> SUBQ_API_KEY_2..16 (service-очередь SubQ) -> NVIDIA Q2.

Явный алиас из fah.config.yml имеет приоритет. Если алиас недоступен,
чётный ключ выбирается динамически из ограниченного набора NVIDIA_API_KEY_1..16:
добавление _4 не требует изменений кода/variables. Возвращается только имя,
не значение. Полный toJSON(secrets) не используется: workflow передаёт в шаг
только явные имена из allowlist (NVIDIA Q2, SubQ family, REVIEW_API_KEY).
"""
from __future__ import annotations

import argparse
import os
import re
from pathlib import Path
from typing import Mapping

import yaml

_KEY_RE = re.compile(r"NVIDIA_API_KEY_(\d+)$")
# Allowlist нумерованных ключей владельца: верхняя граница имени, не ёмкость.
_KEY_INDEX_MAX = 16
# Канонический старт SubQ-семейства: SUBQ_API_KEY = ключ 1, дальше _2..16;
# SUBQ_API_KEY_1 не существует и игнорируется как мусор.
_SUBQ_INDEX_START = 2
_REVIEW_KEY_ENV = "REVIEW_API_KEY"
_SUBQ_KEY_ENV = "SUBQ_API_KEY"


def _numbered(secrets: Mapping[str, object], queue: str) -> list[int]:
    parity = 1 if queue == "issue" else 0
    result: list[int] = []
    for name, value in secrets.items():
        match = _KEY_RE.fullmatch(name)
        if match and str(value or "").strip() and int(match.group(1)) % 2 == parity:
            result.append(int(match.group(1)))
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


def select_review_key_name(
    config: Mapping[str, object],
    secrets: Mapping[str, object],
    discriminator: int = 0,
) -> str:
    """Имя reviewer-ключа по декларативной цепочке (только имя).

    Приоритет: explicit ``REVIEW_API_KEY`` -> SubQ family
    (``SUBQ_API_KEY``, затем ``SUBQ_API_KEY_2..16``) -> NVIDIA Q2
    (repo-алиас/чётный динамический ключ). Пустая цепочка — явная
    fail-closed ошибка с причиной, без подстановки чужого ключа.
    """
    if discriminator < 0:
        raise ValueError("discriminator must be >= 0")
    if _live(secrets, _REVIEW_KEY_ENV):
        return _REVIEW_KEY_ENV
    subq = _provider_entry(config, "subq")
    base = str(subq.get("secret") or subq.get("key_family") or _SUBQ_KEY_ENV).strip()
    start = subq.get("key_index_start", _SUBQ_INDEX_START)
    family = numbered_family_names(secrets, base, start)
    if family:
        return family[0]
    try:
        return select_secret_name(config, secrets, "service", discriminator)
    except ValueError as exc:
        raise ValueError(
            "no available reviewer key: REVIEW_API_KEY, SubQ family "
            f"({base}..{_KEY_INDEX_MAX}) and NVIDIA Q2 are all empty"
        ) from exc


def bounded_secret_values(env: Mapping[str, str]) -> dict[str, str]:
    """Только разрешённые переменные ревьюера, не весь секретный JSON."""
    allowed = {_REVIEW_KEY_ENV, "NVIDIA_API_KEY", "VERIFY_NVIDIA_API_KEY", _SUBQ_KEY_ENV}
    allowed.update(f"NVIDIA_API_KEY_{index}" for index in range(1, _KEY_INDEX_MAX + 1))
    allowed.update(
        f"{_SUBQ_KEY_ENV}_{index}" for index in range(_SUBQ_INDEX_START, _KEY_INDEX_MAX + 1)
    )
    return {name: env[name] for name in allowed if str(env.get(name) or "").strip()}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default="fah.config.yml")
    parser.add_argument("--queue", choices=("issue", "service"))
    parser.add_argument(
        "--chain",
        choices=("review",),
        help="review: explicit REVIEW_API_KEY -> SubQ family -> NVIDIA Q2",
    )
    parser.add_argument("--discriminator", type=int, default=0)
    args = parser.parse_args()
    if (args.queue is None) == (args.chain is None):
        parser.error("exactly one of --queue or --chain is required")
    secrets = bounded_secret_values(os.environ)
    config = yaml.safe_load(Path(args.config).read_text(encoding="utf-8")) or {}
    if args.chain == "review":
        print(select_review_key_name(config, secrets, args.discriminator))
    else:
        print(select_secret_name(config, secrets, args.queue, args.discriminator))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
