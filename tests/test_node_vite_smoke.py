"""Регрессии trusted browser smoke: «отрисовалось» != «есть input/button».

Живой баг lab issue-16 (external / verify run 47420911533): smoke требовал
видимый textarea/input/button и непустой #root — наследие чат-приложения
sandbox. Минимальное Vite-приложение без контролов падало по таймауту,
хотя страница корректно отрисована. Теперь универсальный критерий —
любой воспринимаемый контент (текст, медиа, canvas, интерактив), а
«Loading…»-заглушка и пустая страница по-прежнему ошибка.
"""
from __future__ import annotations

import http.server
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "node_vite_smoke.cjs"


def playwright_workdir() -> Path | None:
    """Каталог с node_modules/@playwright/test или None (тест пропускается)."""
    candidates = []
    env = os.environ.get("HARNESS_PLAYWRIGHT_DIR")
    if env:
        candidates.append(Path(env))
    candidates.extend([ROOT, ROOT.parent / "work"])
    for candidate in candidates:
        if (candidate / "node_modules" / "@playwright" / "test" / "package.json").exists():
            return candidate
    return None


class LoadingPlaceholderTest(unittest.TestCase):
    def test_predicate(self) -> None:
        cases = [
            ["Loading AI Chat…", True],
            ["loading ai chat", True],
            ["Loading…", True],
            ["Загрузка…", True],
            ["  loading.  ", True],
            ["Harness Lab", False],
            ["Loading data from API", False],
            ["", False],
        ]
        code = (
            f"const {{ isLoadingPlaceholder }} = require({json.dumps(str(SCRIPT))});"
            f"const cases = {json.dumps(cases)};"
            "console.log(JSON.stringify(cases.map(([text, want]) => "
            "[text, isLoadingPlaceholder(text), want])));"
        )
        proc = subprocess.run(["node", "-e", code], text=True, capture_output=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        results = json.loads(proc.stdout)
        for text, got, want in results:
            self.assertEqual(got, want, f"isLoadingPlaceholder({text!r}) = {got}, want {want}")


class PreviewLaunchTest(unittest.TestCase):
    """#172: отсутствие preview script не должно превращаться в `fetch failed`.

    preview берётся из `npm run preview`, иначе из локального vite binary.
    Если запускать нечего — мгновенная внятная ошибка; если preview умер —
    его stderr сразу попадает в отказ, без 30-секундного ожидания HTTP.
    """

    def workdir(self, root: Path, preview: str | None = None) -> None:
        scripts = {"build": "vite build"}
        if preview is not None:
            scripts["preview"] = preview
        (root / "package.json").write_text(json.dumps({"scripts": scripts}))

    def resolve(self, root: Path) -> dict:
        code = (
            f"const {{ previewCommand }} = require({json.dumps(str(SCRIPT))});"
            f"console.log(JSON.stringify(previewCommand({json.dumps(str(root))})));"
        )
        proc = subprocess.run(["node", "-e", code], text=True, capture_output=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)

    def test_package_preview_script_takes_priority(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.workdir(root, preview="vite preview")
            spec = self.resolve(root)
            self.assertEqual(spec["command"], "npm")
            self.assertEqual(spec["args"][:2], ["run", "preview"])
            self.assertIn("4173", spec["args"])

    def test_falls_back_to_local_vite_binary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.workdir(root)
            vite = root / "node_modules" / ".bin" / "vite"
            vite.parent.mkdir(parents=True)
            vite.write_text("")
            spec = self.resolve(root)
            self.assertEqual(Path(spec["command"]), vite)
            self.assertEqual(spec["args"][:1], ["preview"])

    def smoke(self, root: Path) -> tuple[subprocess.CompletedProcess[str], float]:
        env = dict(os.environ)
        env["RUNNER_TEMP"] = str(root / "runner")
        started = time.monotonic()
        proc = subprocess.run(
            [
                "node", str(SCRIPT),
                "--workdir", str(root),
                "--base-path", "/repo/",
                "--render-timeout", "2000",
            ],
            text=True, capture_output=True, env=env, timeout=60,
        )
        return proc, time.monotonic() - started

    def test_no_preview_and_no_vite_fails_fast(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.workdir(root)
            proc, elapsed = self.smoke(root)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("preview unavailable", proc.stderr)
            self.assertLess(elapsed, 10, "отсутствие preview не должно ждать HTTP-таймаут")

    def test_crashed_preview_reports_stderr_immediately(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.workdir(root)
            vite = root / "node_modules" / ".bin" / "vite"
            vite.parent.mkdir(parents=True)
            vite.write_text(
                "#!/bin/sh\n"
                "echo 'npm error Missing script: \"preview\"' >&2\n"
                "echo 'vite preview failed' >&2\n"
                "exit 1\n"
            )
            vite.chmod(0o755)
            proc, elapsed = self.smoke(root)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("preview exited:", proc.stderr)
            self.assertIn('Missing script: "preview"', proc.stderr)
            self.assertLess(elapsed, 10, "упавший preview не должен ждать HTTP-таймаут")


class BrowserSmokeFixtureTest(unittest.TestCase):
    """Настоящий Chromium против статических фикстур через http.server."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.workdir = playwright_workdir()
        if cls.workdir is None:
            raise unittest.SkipTest(
                "Playwright не найден: задайте HARNESS_PLAYWRIGHT_DIR или "
                "установите @playwright/test в verify/node_modules"
            )
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tmp.name) / "site"
        cls.root.mkdir()
        assets = cls.root / "app.js"
        assets.write_text("/* fixture */\n")

        def page(name: str, body: str) -> None:
            directory = cls.root / name
            directory.mkdir()
            (directory / "index.html").write_text(
                "<!doctype html><html><head><title>fixture</title></head>"
                f'<body>{body}<script type="module" src="/app.js"></script></body></html>'
            )

        page("text-only", '<div id="root"><h1>Harness Lab</h1><p>Static page, no controls</p></div>')
        page("blank", '<div id="root"></div>')
        page("loading", '<div id="root">Loading AI Chat…</div>')
        page("canvas", '<canvas width="320" height="200"></canvas>')

        handler = lambda *args, **kwargs: http.server.SimpleHTTPRequestHandler(  # noqa: E731
            *args, directory=str(cls.root), **kwargs
        )
        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"

    @classmethod
    def tearDownClass(cls) -> None:
        if getattr(cls, "workdir", None) is None:
            return
        cls.server.shutdown()
        cls.server.server_close()
        cls.tmp.cleanup()

    def smoke(self, fixture: str) -> subprocess.CompletedProcess[str]:
        env = dict(os.environ)
        env["RUNNER_TEMP"] = str(Path(self.tmp.name) / "runner")
        return subprocess.run(
            [
                "node", str(SCRIPT),
                "--workdir", str(self.workdir),
                "--live-url", f"{self.base}/{fixture}/",
                "--render-timeout", "2000",
            ],
            text=True, capture_output=True, env=env, timeout=120,
        )

    def test_text_without_controls_passes(self) -> None:
        proc = self.smoke("text-only")
        self.assertEqual(proc.returncode, 0, proc.stderr[-2000:])
        self.assertIn("production browser smoke passed", proc.stdout)

    def test_canvas_without_text_or_controls_passes(self) -> None:
        proc = self.smoke("canvas")
        self.assertEqual(proc.returncode, 0, proc.stderr[-2000:])

    def test_blank_page_fails(self) -> None:
        proc = self.smoke("blank")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("no perceivable content", proc.stderr)

    def test_stuck_loading_placeholder_fails(self) -> None:
        proc = self.smoke("loading")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("Loading placeholder remained", proc.stderr)


if __name__ == "__main__":
    unittest.main()
