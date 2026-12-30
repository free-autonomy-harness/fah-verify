#!/usr/bin/env python3
"""Отредактировать секреты FreeLLMAPI-роутера в stdin (для логов).

Единый источник редакции для шагов Start/Stop meta-review: значения
``*_API_KEY(_N)``, ``ENCRYPTION_KEY``, admin-пароля, ключей из config.json
роутера и env-файла заменяются на ``[REDACTED]`` (длинные первыми).
Значения никогда не печатаются: на stdout уходит только отредактированный
поток, на stderr -- ничего секретного.

Режим ``--scan <artifact> <router-dir> <env-file>`` -- пост-скан уже
отредактированного артефакта (N9) по ТЕМ ЖЕ источникам секретов плюс
формат unified key. Несмаскированный секрет: файлы артефакта
перезаписываются редакцией, печатаются только имена источников (никогда
не значения), отчёт -- ``<dir>/freellmapi-scan.json``, exit 1
(fail-closed); чисто -- exit 0. Вместо файла можно передать каталог:
сканируются все файлы каталога (один уровень).

Нечитаемый СУЩЕСТВУЮЩИЙ источник секретов (config.json/env-файл есть, но
нет прав и ``sudo -n cat`` не сработал или завис) -- fail-closed: exit 2,
в redact-режиме сырьё не выпускается на stdout, в --scan отчёт не
пишется как «clean». Отсутствие файла (шаг без аренды роутера) --
штатный пустой источник, как и раньше.
"""
from __future__ import annotations

import errno
import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path

SECRET_NAMES = (
    "ENCRYPTION_KEY",
    "FREELLMAPI_ADMIN_PASSWORD",
    "FREELLMAPI_KEY",
    "UNIFIED_KEY",
)

UNIFIED_KEY_RE = re.compile(rb"freellmapi-[0-9a-f]{48}")

SUDO_TIMEOUT = 10
# Потолки чтения файлов, которые приходят из артефактов/источников секретов:
# выровнены с MAX_RESPONSE_BYTES из scripts/stream_lease.py (4 MiB на
# JSON-ответ) и границами #102 (static_site/post_verify_status): читаем
# максимум limit + 1 байт, превышение — fail-closed, а не unbounded read().
MAX_SOURCE_BYTES = 4 * 1024 * 1024
MAX_ARTIFACT_BYTES = 4 * 1024 * 1024
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)


class SourceUnavailable(RuntimeError):
    """Существующий источник секретов не читается: fail-closed."""


def _read_regular_bounded(path: Path, limit: int) -> bytes:
    """Прочитать обычный файл без следования симлинку и не больше limit байт.

    O_NOFOLLOW + fstat(S_ISREG) закрывают симлинк/каталог/FIFO; превышение
    размера — OSError(errno.EFBIG) до чтения целиком (повторное чтение
    limit + 1 ловит гонку роста после fstat).
    """
    fd = os.open(path, os.O_RDONLY | _NOFOLLOW | getattr(os, "O_NONBLOCK", 0))
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(
                errno.EINVAL, f"{path.name} is not a regular file"
            )
        if st.st_size > limit:
            raise OSError(
                errno.EFBIG,
                f"{path.name} exceeds {limit} bytes ({st.st_size} > {limit})",
            )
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
        raise OSError(
            errno.EFBIG, f"{path.name} exceeds {limit} bytes"
        )
    return raw


def _read(path: str) -> str:
    """Прочитать файл; отсутствие файла -- пустая строка.

    Файл (или каталог) существует, но открыть его нельзя: пробуем
    ``sudo -n cat`` с ограничением времени (каталог роутера принадлежит
    uid 1000 и закрыт 700). Любой сбой sudo/таймаут -- SourceUnavailable,
    чтобы вызывающий не продолжил с неполным набором секретов.
    """
    try:
        with open(path, "rb") as fh:
            raw = fh.read(MAX_SOURCE_BYTES + 1)
        if len(raw) > MAX_SOURCE_BYTES:
            raise SourceUnavailable(
                "cannot read %s (exceeds %d bytes)"
                % (os.path.basename(path), MAX_SOURCE_BYTES)
            )
        return raw.decode("utf-8", errors="replace")
    except (FileNotFoundError, NotADirectoryError):
        return ""
    except OSError:
        try:
            proc = subprocess.run(
                ["sudo", "-n", "cat", path],
                capture_output=True,
                timeout=SUDO_TIMEOUT,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise SourceUnavailable(
                "cannot read %s (%s)" % (os.path.basename(path), type(exc).__name__)
            ) from exc
        if proc.returncode != 0:
            raise SourceUnavailable(
                "cannot read %s (sudo -n exit %d)"
                % (os.path.basename(path), proc.returncode)
            )
        stdout = proc.stdout or b""
        if len(stdout) > MAX_SOURCE_BYTES:
            raise SourceUnavailable(
                "cannot read %s (exceeds %d bytes)"
                % (os.path.basename(path), MAX_SOURCE_BYTES)
            )
        return stdout.decode("utf-8", errors="replace")


def named_secrets(base: str, env_file: str) -> dict[str, str]:
    """Источники секретов: имя источника -> значение.

    Единый источник истины для redact- и scan-режимов: env
    (``*_API_KEY(_N)`` и фиксированные имена), config.json роутера
    (admin-пароль, ключи) и env-файл (ENCRYPTION_KEY). Значения никогда
    не печатаются; имена источников не секретны.
    """
    named: dict[str, str] = {}
    for name, value in os.environ.items():
        if value and (
            re.fullmatch(r"[A-Z0-9_]+_API_KEY(_[0-9]+)?", name)
            or name in SECRET_NAMES
        ):
            named[name] = value
    raw_config = _read(os.path.join(base, "config.json"))
    if raw_config:
        try:
            config = json.loads(raw_config)
        except (ValueError, RecursionError) as exc:
            raise SourceUnavailable("config.json is not valid JSON") from exc
        if not isinstance(config, dict):
            raise SourceUnavailable("config.json is not a JSON object")
    else:
        config = {}
    # Форма секций config.json — часть контракта источников секретов:
    # неожиданный тип (строка/число вместо объекта admin или вместо списка
    # keys) молча терял бы пароль/ключи и пропускал сырьё в артефакт
    # (--scan назвал бы его clean). Fail-closed, а не AttributeError/тихий
    # пропуск.
    # Отсутствие ключа (None) — пустая секция; любой другой falsy-тип
    # (admin=[], admin="", keys={}, keys="") — невалидная форма, не тихий
    # пропуск.
    raw_admin = config.get("admin")
    admin_block = {} if raw_admin is None else raw_admin
    if not isinstance(admin_block, dict):
        raise SourceUnavailable("config.json admin is not a JSON object")
    admin = admin_block.get("password")
    if admin:
        named["admin_password"] = str(admin)
    raw_keys = config.get("keys")
    keys_block = [] if raw_keys is None else raw_keys
    if not isinstance(keys_block, list):
        raise SourceUnavailable("config.json keys is not a JSON list")
    for i, item in enumerate(keys_block):
        if isinstance(item, dict) and item.get("key"):
            named["config_key_%d" % i] = str(item["key"])
    for line in _read(env_file).splitlines():
        if line.startswith("ENCRYPTION_KEY="):
            named["env_encryption_key"] = line.split("=", 1)[1]
    return named


def secret_values(base: str, env_file: str) -> set[str]:
    """Значения секретов из named_secrets (никогда не печатаются)."""
    return {value for value in named_secrets(base, env_file).values() if value}


def redact(data: bytes, values: set[str]) -> bytes:
    """Заменить значения секретов на ``[REDACTED]`` (длинные первыми)."""
    for secret in sorted(values, key=len, reverse=True):
        if secret:
            data = data.replace(secret.encode(), b"[REDACTED]")
    return data


def scan(artifact: Path, base: str, env_file: str) -> tuple[list[str], bytes]:
    """Найти несмаскированные секреты в файле артефакта (N9).

    Возвращает (имена источников с попаданиями, перезаписанную редакцией
    версию данных). Значения секретов никогда не попадают в возврат или
    печать -- только имена источников.
    """
    named = named_secrets(base, env_file)
    try:
        data = _read_regular_bounded(artifact, MAX_ARTIFACT_BYTES)
    except OSError as exc:
        # Симлинк/не-regular/превышение размера — fail-closed, не «clean» и
        # не трактовка как отсутствие артефакта.
        raise SourceUnavailable(
            "cannot read artifact %s (%s)" % (artifact.name, exc)
        ) from exc
    hits = sorted(
        name for name, secret in named.items() if secret and secret.encode() in data
    )
    if re.search(rb"freellmapi-[0-9a-f]{48}", data):
        hits.append("unified_key_pattern")
    cleaned = redact(data, set(named.values()))
    cleaned = UNIFIED_KEY_RE.sub(b"[REDACTED]", cleaned)
    if hits:
        artifact.write_bytes(cleaned)
    return hits, cleaned


def scan_path(path: Path, base: str, env_file: str) -> list[str]:
    """Просканировать файл или каталог артефакта, написать общий отчёт.

    Каталог (например ``out/`` из workflow) обходится одним уровнем:
    файлы по одному, вложенные каталоги пропускаются. Отчёт с суммарными
    попаданиями пишется один раз в ``<path>/freellmapi-scan.json`` (для
    файла -- рядом с ним). Отсутствующий путь -- не находка (шаг Stop
    идёт и без артефакта), возвращается пустой список.
    """
    if not path.exists():
        return []
    if path.is_dir():
        targets = sorted(p for p in path.iterdir() if p.is_file())
        report = path / "freellmapi-scan.json"
    else:
        targets = [path]
        report = path.parent / "freellmapi-scan.json"
    hits: list[str] = []
    for target in targets:
        # Прошлый отчёт не секретен и не является артефактом лога.
        if target.name == "freellmapi-scan.json":
            continue
        hits.extend(scan(target, base, env_file)[0])
    with open(report, "w", encoding="utf-8") as fh:
        json.dump({"hits": hits}, fh)
    return hits


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    scan_mode = bool(args) and args[0] == "--scan"
    if scan_mode:
        args = args[1:]
    if len(args) != (3 if scan_mode else 2):
        print(
            "usage: freellmapi_redact.py [--scan] <artifact-or-dir> <router-dir>"
            " <env-file> | freellmapi_redact.py <router-dir> <env-file>",
            file=sys.stderr,
        )
        return 2
    try:
        if scan_mode:
            artifact, base, env_file = args
            hits = scan_path(Path(artifact), base, env_file)
            if hits:
                print(
                    "::error::FreeLLMAPI artifact leaked secrets (%s); re-redacted"
                    % ", ".join(sorted(set(hits)))
                )
                return 1
            print("FreeLLMAPI artifact scan: clean")
            return 0
        base, env_file = args
        values = secret_values(base, env_file)
    except SourceUnavailable as exc:
        # Fail-closed: нечитаемый источник секретов -- не "clean" и не
        # повод пропустить сырьё лога. Значения не печатаем.
        print(
            "::error::FreeLLMAPI secrets source unavailable: %s (fail-closed)" % exc,
            file=sys.stderr,
        )
        return 2
    sys.stdout.buffer.write(redact(sys.stdin.buffer.read(), values))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
