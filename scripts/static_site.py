#!/usr/bin/env python3
"""Проверки статического сайта: структура HTML, локальные ссылки, live-URL.

Только стандартная библиотека: у статического сайта нет node-зависимостей,
проверка не должна требовать `npm ci` (в отличие от профиля `node-app`).

Модуль самодостаточен: внешний verifier не импортирует код core/work.
"""
from __future__ import annotations

import argparse
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path

HTML_SUFFIXES = (".html", ".htm")
# Служебные каталоги не содержат исходников сайта: сканировать их нельзя
# (node_modules/dist многократно дублируют HTML и ломают обход ссылок).
SKIP_DIRS = frozenset({
    ".git",
    "__pycache__",
    ".pytest_cache",
    "node_modules",
    "dist",
    "build",
    "coverage",
    ".next",
    ".turbo",
})
# Внешние ссылки (http:, mailto:, data:, //host) и ссылки на якоря проверить
# локально нельзя — они не указывают на файл репозитория.
_EXTERNAL_RE = re.compile(r"^(?:[a-z][a-z0-9+.\-]*:|//)", re.IGNORECASE)
_REF_RE = re.compile(r"""(?:href|src)\s*=\s*["']([^"']+)["']""", re.IGNORECASE)
# Живой ответ должен быть HTML-страницей, а не заглушкой/редиректом.
_HTML_MARK_RE = re.compile(r"<\s*html\b", re.IGNORECASE)
# Сентинел «ссылка выходит за корень репозитория»: сравниваем по identity,
# а не по строке (никаких реальных файлов с NUL в имени не бывает).
_OUTSIDE_REPOSITORY = Path("/\0outside-repository")


def html_pages(root: Path) -> list[Path]:
    """Все HTML-страницы checkout'а (рекурсивно, без служебных каталогов)."""
    root = Path(root)
    if not root.is_dir():
        return []
    pages: list[Path] = []
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.is_symlink():
            continue
        if path.suffix.lower() not in HTML_SUFFIXES:
            continue
        try:
            relative = path.relative_to(root)
        except ValueError:
            continue
        if any(part in SKIP_DIRS for part in relative.parts):
            continue
        pages.append(path)
    return pages


def entry_pages(root: Path) -> list[Path]:
    """HTML-страницы в корне репозитория (входные страницы сайта)."""
    if not root.is_dir():
        return []
    return sorted(
        path
        for path in root.iterdir()
        if path.is_file()
        and not path.is_symlink()
        and path.suffix.lower() in HTML_SUFFIXES
    )


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace")


def structure_problems(root: Path, *, strict: bool = False) -> list[str]:
    """Проблемы структуры: нет HTML / пустая страница / нет <html>/<body>.

    Обходятся ВСЕ HTML-файлы checkout'а (как и ссылки): пустой файл — ошибка
    везде. Теги ``<html>``/``<body>`` обязательны только для входных страниц
    корня: вложенные файлы часто фрагменты/шаблоны.

    ``strict`` — профиль объявлен явно: тогда полное отсутствие HTML ошибка.
    В авто-режиме репозиторий без HTML просто не сайт (проверки не добавляются).
    """
    pages = html_pages(root)
    if not pages:
        if strict:
            return ["no HTML entry page in repo root (expected index.html)"]
        return []
    problems: list[str] = []
    entries = set(entry_pages(root))
    for page in pages:
        name = str(page.relative_to(root))
        text = _read(page)
        if not text.strip():
            problems.append(f"{name}: empty file")
            continue
        if page in entries:
            lowered = text.lower()
            if "<html" not in lowered:
                problems.append(f"{name}: no <html> tag")
            if "<body" not in lowered:
                problems.append(f"{name}: no <body> tag")
    return problems


def _local_target(page: Path, ref: str, root: Path) -> Path | None:
    """Локальный путь, на который указывает ссылка; None — проверять нечего."""
    target = ref.split("#", 1)[0].split("?", 1)[0].strip()
    if not target or target.startswith("#"):
        return None
    if _EXTERNAL_RE.match(target):
        return None
    if target.startswith("/"):
        # Абсолютный путь зависит от base path Pages (/<repo>/) — в репозитории
        # такого файла может не быть, проверять нечего.
        return None
    candidate = (page.parent / target).resolve()
    try:
        candidate.relative_to(root.resolve())
    except ValueError:
        return _OUTSIDE_REPOSITORY
    if candidate.is_dir():
        candidate = candidate / "index.html"
    return candidate


def link_problems(root: Path) -> list[str]:
    """Битые локальные ссылки (href/src) на всех HTML-страницах checkout'а."""
    root = root.resolve()
    problems: list[str] = []
    for page in html_pages(root):
        try:
            name = str(page.relative_to(root))
        except ValueError:
            name = str(page)
        for ref in _REF_RE.findall(_read(page)):
            target = _local_target(page, ref, root)
            if target is None:
                continue
            if target == _OUTSIDE_REPOSITORY:
                problems.append(f"{name}: link leaves the repository: {ref}")
                continue
            if not target.exists():
                problems.append(f"{name}: broken local link {ref}")
    return problems


def live_problems(url: str) -> list[str]:
    """Проверка опубликованной страницы: HTTP 200 и непустой HTML."""
    if not url.startswith(("https://", "http://")):
        return ["live URL must use http(s)"]
    request = urllib.request.Request(
        url,
        headers={"User-Agent": "fah-verify", "Accept": "text/html,*/*"},
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            status = getattr(response, "status", 200)
            body = response.read(200_000).decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        return [f"live URL {url} returned HTTP {exc.code}"]
    except (urllib.error.URLError, OSError) as exc:
        return [f"live URL {url} is not reachable: {exc}"]
    problems: list[str] = []
    if status != 200:
        problems.append(f"live URL {url} returned HTTP {status}")
    if not body.strip():
        problems.append(f"live URL {url} returned an empty body")
    elif not _HTML_MARK_RE.search(body):
        problems.append(f"live URL {url} did not return an HTML page")
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workdir", default="", help="корень checkout'а target'а")
    parser.add_argument(
        "--check",
        choices=("structure", "links"),
        default="structure",
        help="какая проверка статического сайта выполняется",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="профиль объявлен явно: отсутствие HTML — ошибка",
    )
    parser.add_argument("--live-url", default="", help="проверить опубликованную страницу")
    args = parser.parse_args(argv)

    if args.live_url:
        problems = live_problems(args.live_url)
    else:
        if not args.workdir:
            parser.error("--workdir is required without --live-url")
        root = Path(args.workdir).resolve()
        if args.check == "structure":
            problems = structure_problems(root, strict=args.strict)
        else:
            problems = link_problems(root)

    for problem in problems:
        print(f"static-site: {problem}", file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
