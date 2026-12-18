#!/usr/bin/env python3
"""Выбрать ИМЯ NVIDIA-секрета по декларативному конфигу и очереди.

Q1 (issue): base NVIDIA_API_KEY и нечётные NVIDIA_API_KEY_1/3/5…
Q2 (service): чётные NVIDIA_API_KEY_2/4/6…

Явный алиас из fah.config.yml имеет приоритет. Если алиас недоступен,
чётный ключ выбирается динамически из ограниченного набора NVIDIA_API_KEY_1..16:
добавление _4 не требует изменений кода/variables. Возвращается только имя,
не значение. Полный toJSON(secrets) не используется: workflow передаёт в шаг
только NVIDIA-переменные и явный repo-алиас.
"""
from __future__ import annotations

import argparse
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


def bounded_secret_values(env: Mapping[str, str]) -> dict[str, str]:
    """Только разрешённые NVIDIA-переменные, не весь секретный JSON."""
    allowed = {"NVIDIA_API_KEY", "VERIFY_NVIDIA_API_KEY"}
    allowed.update(f"NVIDIA_API_KEY_{index}" for index in range(1, 17))
    return {name: env[name] for name in allowed if str(env.get(name) or "").strip()}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default="fah.config.yml")
    parser.add_argument("--queue", choices=("issue", "service"), required=True)
    parser.add_argument("--discriminator", type=int, default=0)
    args = parser.parse_args()
    secrets = bounded_secret_values(os.environ)
    config = yaml.safe_load(Path(args.config).read_text(encoding="utf-8")) or {}
    print(select_secret_name(config, secrets, args.queue, args.discriminator))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
