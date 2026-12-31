#!/usr/bin/env python3
"""Набор проверок Node/Vite-приложения (профиль `node-app`).

Модуль исторический: профиль назывался `node-vite`. Словарь профилей и
auto-detect живут в `scripts/profiles.py`, здесь — сами команды приложения.
"""
from __future__ import annotations

import errno
import json
import os
import shlex
import stat
from pathlib import Path
from typing import Any

REQUIRED_SCRIPTS = ("typecheck", "build")
# Потолок чтения package.json из недоверенного checkout'а: 4 MiB выровнен с
# MAX_RESPONSE_BYTES из scripts/stream_lease.py. Читаем limit + 1 байт;
# превышение/симлинк/не-regular — OSError (существующий путь
# "package.json is not valid JSON: ..."), не unbounded read().
MAX_PACKAGE_JSON_BYTES = 4 * 1024 * 1024
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)


def _read_package_json(path: Path, limit: int) -> str:
    """Прочитать обычный package.json без следования симлинку, <= limit байт."""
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


def _dependencies(package: dict[str, Any]) -> dict[str, Any]:
    """dependencies/devDependencies как отображение (или пустое)."""
    merged: dict[str, Any] = {}
    for field in ("dependencies", "devDependencies"):
        block = package.get(field)
        if block is None:
            continue
        if not isinstance(block, dict):
            raise RuntimeError(f"package.json {field} must be an object")
        merged.update(block)
    return merged


def package_metadata(workdir: Path) -> dict[str, Any] | None:
    path = workdir / "package.json"
    if not path.exists():
        return None
    try:
        data = json.loads(_read_package_json(path, MAX_PACKAGE_JSON_BYTES))
    except (OSError, ValueError, RecursionError) as exc:
        # ValueError покрывает JSONDecodeError и int-лимит (огромное число),
        # RecursionError — глубокую вложенность: доменная ошибка, не
        # трейсбек при определении режима.
        raise RuntimeError(
            f"package.json is not valid JSON: {type(exc).__name__}"
        ) from exc
    if not isinstance(data, dict):
        raise RuntimeError("package.json must be an object")
    deps = _dependencies(data)
    is_vite = "vite" in deps or any(
        (workdir / name).exists()
        for name in ("vite.config.ts", "vite.config.js", "vite.config.mts", "vite.config.mjs")
    )
    return data if is_vite else None


def live_browser_check(workdir: Path, target_repo: str, live_url: str) -> dict[str, Any]:
    """Тот же trusted browser против уже опубликованного deployment."""
    if not live_url.startswith(("https://", "http://")):
        raise RuntimeError("live URL must use http(s)")
    repo_name = target_repo.rstrip("/").rsplit("/", 1)[-1]
    smoke = Path(__file__).with_name("node_vite_smoke.cjs")
    command = (
        f"node {shlex.quote(str(smoke))} --workdir {shlex.quote(str(workdir))} "
        f"--base-path /{shlex.quote(repo_name)}/ --live-url {shlex.quote(live_url)}"
    )
    return {"name": "node-live-browser", "run": command, "timeout_seconds": 600}


def discover_checks(workdir: Path, target_repo: str) -> list[dict[str, Any]]:
    """Один профиль для всех Vite targets; никаких per-repo shell команд."""
    package = package_metadata(workdir)
    if package is None:
        return []
    if not (workdir / "package-lock.json").exists():
        raise RuntimeError("node-app profile requires package-lock.json for npm ci")
    scripts = package.get("scripts") or {}
    if not isinstance(scripts, dict):
        raise RuntimeError("package.json scripts must be an object")
    missing = [name for name in REQUIRED_SCRIPTS if not str(scripts.get(name) or "").strip()]
    if missing:
        raise RuntimeError("node-app profile requires npm scripts: " + ", ".join(missing))
    test_script = (
        "test:coverage"
        if str(scripts.get("test:coverage") or "").strip()
        else "test"
    )
    if not str(scripts.get(test_script) or "").strip():
        raise RuntimeError("node-app profile requires npm script test:coverage or test")
    dependencies = _dependencies(package)
    if "@playwright/test" not in dependencies:
        raise RuntimeError("node-app profile requires @playwright/test for independent browser smoke")

    repo_name = target_repo.rstrip("/").rsplit("/", 1)[-1]
    smoke = Path(__file__).with_name("node_vite_smoke.cjs")
    command = (
        f"node {shlex.quote(str(smoke))} --workdir {shlex.quote(str(workdir))} "
        f"--base-path /{shlex.quote(repo_name)}/"
    )
    return [
        {"name": "node-npm-ci", "run": "npm ci", "timeout_seconds": 900},
        {"name": "node-typecheck", "run": "npm run typecheck", "timeout_seconds": 600},
        {"name": "node-unit-tests", "run": f"npm run {test_script}", "timeout_seconds": 900},
        {"name": "node-production-build", "run": "npm run build", "timeout_seconds": 600},
        {
            "name": "node-playwright-install",
            "run": "./node_modules/.bin/playwright install --with-deps chromium",
            "timeout_seconds": 600,
        },
        {"name": "node-production-browser", "run": command, "timeout_seconds": 600},
    ]
