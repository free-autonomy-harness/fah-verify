#!/usr/bin/env python3
"""Отредактировать секреты FreeLLMAPI-роутера в stdin (для логов).

Единый источник редакции для шагов Start/Stop meta-review: значения
``*_API_KEY(_N)``, ``ENCRYPTION_KEY``, admin-пароля, ключей из config.json
роутера и env-файла заменяются на ``[REDACTED]`` (длинные первыми).
Значения никогда не печатаются: на stdout уходит только отредактированный
поток, на stderr -- ничего секретного.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys


def _read(path: str) -> str:
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except OSError:
        # Каталог роутера принадлежит uid 1000 и закрыт 700: читаем sudo.
        proc = subprocess.run(
            ["sudo", "-n", "cat", path], capture_output=True, text=True
        )
        return proc.stdout if proc.returncode == 0 else ""


def secret_values(base: str, env_file: str) -> set[str]:
    """Значения секретов из env, config.json и env-файла (никогда не печатаются)."""
    values: set[str] = set()
    for name, value in os.environ.items():
        if not value:
            continue
        if re.fullmatch(r"[A-Z0-9_]+_API_KEY(_[0-9]+)?", name) or name in (
            "ENCRYPTION_KEY",
            "FREELLMAPI_ADMIN_PASSWORD",
            "FREELLMAPI_KEY",
            "UNIFIED_KEY",
        ):
            values.add(value)
    try:
        config = json.loads(_read(os.path.join(base, "config.json")) or "{}")
    except ValueError:
        config = {}
    admin = (config.get("admin") or {}).get("password")
    if admin:
        values.add(str(admin))
    for item in config.get("keys") or []:
        if isinstance(item, dict) and item.get("key"):
            values.add(str(item["key"]))
    for line in _read(env_file).splitlines():
        if line.startswith("ENCRYPTION_KEY="):
            values.add(line.split("=", 1)[1])
    return values


def redact(data: bytes, values: set[str]) -> bytes:
    """Заменить значения секретов на ``[REDACTED]`` (длинные первыми)."""
    for secret in sorted(values, key=len, reverse=True):
        if secret:
            data = data.replace(secret.encode(), b"[REDACTED]")
    return data


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 2:
        print(
            "usage: freellmapi_redact.py <router-dir> <env-file>",
            file=sys.stderr,
        )
        return 2
    base, env_file = args
    values = secret_values(base, env_file)
    sys.stdout.buffer.write(redact(sys.stdin.buffer.read(), values))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
