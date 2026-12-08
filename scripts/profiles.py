#!/usr/bin/env python3
"""Профили внешней проверки: `static-site` и `node-app`.

Словарь профилей общий с core (`core/verify/profiles.py`): внешний verifier
выбирает набор проверок по профилю target'а, core — тот же профиль до PR.

- `static-site` — статический сайт: структура HTML, локальные ссылки и
  (после деплоя) HTTP-проверка опубликованной страницы. `npm ci` не нужен:
  node-зависимостей у такого сайта нет.
- `node-app` — Node-приложение: полный node-vite набор (`npm ci`, typecheck,
  unit-тесты, production build, trusted browser smoke).

Fail-closed: неизвестное имя профиля — ошибка, а не «всё зелёное».
"""
from __future__ import annotations

import json
import shlex
from pathlib import Path
from typing import Any

from scripts.node_vite import discover_checks, live_browser_check, package_metadata
from scripts.static_site import entry_pages

STATIC_SITE = "static-site"
NODE_APP = "node-app"
# Историческое имя профиля: остаётся валидным синонимом `node-app`.
NODE_VITE = "node-vite"
ALIASES: dict[str, str] = {NODE_VITE: NODE_APP}
KNOWN_PROFILES: tuple[str, ...] = (STATIC_SITE, NODE_APP)
VITE_CONFIGS = (
    "vite.config.ts",
    "vite.config.js",
    "vite.config.mts",
    "vite.config.mjs",
)


def normalize_profile(name: str) -> str:
    """Каноническое имя профиля; неизвестное имя — ошибка (fail-closed)."""
    key = str(name or "").strip()
    key = ALIASES.get(key, key)
    if key not in KNOWN_PROFILES:
        raise RuntimeError(
            f"unknown verification profile {name!r}; known: {list(KNOWN_PROFILES)}"
        )
    return key


def _package(workdir: Path) -> dict[str, Any]:
    """package.json как объект; битый JSON — ошибка (fail-closed)."""
    path = workdir / "package.json"
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"cannot detect verification profile: invalid package.json: {exc}") from exc
    if not isinstance(data, dict):
        raise RuntimeError("cannot detect verification profile: package.json must be an object")
    return data


def detect_profile(workdir: Path) -> str:
    """Auto-detect профиля по содержимому checkout'а.

    Node-приложение — проект с vite (зависимость `vite` или `vite.config.*`):
    именно такие target'ы гоняют полный node-vite набор. Статический сайт может
    держать `package.json` ради сборки на чистом node (как `harness-fain`:
    скрипты `node --check`/`node --test`, без deps) — такой репозиторий
    остаётся `static-site`.
    """
    package = _package(workdir)
    if not package:
        return STATIC_SITE
    dependencies = {
        **(package.get("dependencies") or {}),
        **(package.get("devDependencies") or {}),
    }
    has_vite_config = any((workdir / name).exists() for name in VITE_CONFIGS)
    if "vite" in dependencies or has_vite_config:
        return NODE_APP
    return STATIC_SITE


def profile_conflict(workdir: Path, profile: str) -> str:
    """Конфликт явного профиля и содержимого checkout'а ('' — конфликта нет).

    Явный `static-site` на Node/Vite-проекте тихо выключил бы `npm ci`,
    typecheck и unit-тесты — это fail-closed ошибка, а не «уточнение».
    """
    if normalize_profile(profile) != STATIC_SITE:
        return ""
    if detect_profile(workdir) == NODE_APP:
        return (
            "profile static-site is declared, but the checkout looks like a Node/Vite app "
            "(vite in dependencies/devDependencies or vite.config.*) — declare profile node-app"
        )
    return ""


def _helper() -> Path:
    return Path(__file__).with_name("static_site.py")


def static_site_checks(workdir: Path, *, strict: bool = False) -> list[dict[str, Any]]:
    """Проверки статического сайта: структура и локальные ссылки.

    `npm ci` здесь нет и не нужен: профиль `static-site` проверяет сайт без
    node-зависимостей. В авто-режиме репозиторий без HTML — не сайт, проверки
    не добавляются; при явном профиле отсутствие входной страницы — ошибка.
    """
    if not strict and not entry_pages(Path(workdir)):
        # Репозиторий без HTML — не сайт: набор проверок пустой.
        return []
    helper = shlex.quote(str(_helper()))
    root = shlex.quote(str(workdir))
    strict_flag = " --strict" if strict else ""
    return [
        {
            "name": "static-site-structure",
            "run": f"python3 {helper} --workdir {root} --check structure{strict_flag}",
            "timeout_seconds": 120,
        },
        {
            "name": "static-site-links",
            "run": f"python3 {helper} --workdir {root} --check links",
            "timeout_seconds": 120,
        },
    ]


def node_app_checks(workdir: Path, target_repo: str) -> list[dict[str, Any]]:
    """Полный node-vite набор для Node-приложения.

    Профиль объявлен явно, а репозиторий не похож на Node-приложение, —
    ошибка: молча пропустить проверки нельзя (fail-closed).
    """
    if package_metadata(workdir) is None:
        raise RuntimeError(
            "profile node-app requires a Node application: package.json with "
            "'vite' in dependencies/devDependencies or a vite.config.* file in repo root"
        )
    return discover_checks(workdir, target_repo)


def static_live_check(live_url: str) -> dict[str, Any]:
    """Проверка опубликованной статической страницы (HTTP, без браузера)."""
    helper = shlex.quote(str(_helper()))
    return {
        "name": "static-site-live",
        "run": f"python3 {helper} --live-url {shlex.quote(live_url)}",
        "timeout_seconds": 300,
    }


def profile_checks(
    workdir: Path,
    target_repo: str,
    profile: str,
    *,
    strict: bool = False,
) -> list[dict[str, Any]]:
    """Проверки профиля; неизвестный профиль — RuntimeError (fail-closed)."""
    name = normalize_profile(profile)
    if name == STATIC_SITE:
        conflict = profile_conflict(Path(workdir), name)
        if conflict:
            raise RuntimeError(conflict)
        return static_site_checks(workdir, strict=strict)
    return node_app_checks(workdir, target_repo)


__all__ = [
    "ALIASES",
    "KNOWN_PROFILES",
    "NODE_APP",
    "NODE_VITE",
    "STATIC_SITE",
    "detect_profile",
    "live_browser_check",
    "node_app_checks",
    "normalize_profile",
    "profile_checks",
    "profile_conflict",
    "static_live_check",
    "static_site_checks",
]
