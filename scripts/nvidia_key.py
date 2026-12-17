#!/usr/bin/env python3
"""Выбрать ИМЯ NVIDIA-секрета по декларативному конфигу и очереди.

Q1 (issue): base NVIDIA_API_KEY и нечётные NVIDIA_API_KEY_1/3/5…
Q2 (service): чётные NVIDIA_API_KEY_2/4/6…

Явный алиас из harness.config.yml имеет приоритет. Если алиас недоступен,
чётный ключ выбирается динамически из toJSON(secrets): добавление _4 не
требует изменений кода/variables. Возвращается только имя, не значение.
"""
from __future__ import annotations

import argparse
import json
import os
import re
from pathlib import Path
from typing import Mapping

import yaml

_KEY_RE = re.compile(r"NVIDIA_API_KEY_(\d+)$")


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


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default="harness.config.yml")
    parser.add_argument("--queue", choices=("issue", "service"), required=True)
    parser.add_argument("--discriminator", type=int, default=0)
    args = parser.parse_args()
    raw = os.environ.get("ALL_SECRETS_JSON", "{}")
    secrets = json.loads(raw)
    if not isinstance(secrets, dict):
        raise ValueError("ALL_SECRETS_JSON must be a JSON object")
    config = yaml.safe_load(Path(args.config).read_text(encoding="utf-8")) or {}
    print(select_secret_name(config, secrets, args.queue, args.discriminator))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
