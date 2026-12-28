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
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "node_vite_smoke.cjs"


class PlaywrightProbeError(RuntimeError):
    """Установка Playwright сломана: это ошибка, а не повод пропустить smoke."""


def playwright_workdir() -> Path | None:
    """Каталог с node_modules/@playwright/test или None (тест пропускается).

    Явно заданный HARNESS_PLAYWRIGHT_DIR без пакета — ошибка настройки, а не
    повод пропустить smoke: иначе CI с опечаткой в пути останется зелёным.
    """
    candidates = []
    env = os.environ.get("HARNESS_PLAYWRIGHT_DIR")
    if env:
        candidates.append(Path(env))
    candidates.extend([ROOT, ROOT.parent / "work"])
    for candidate in candidates:
        if (candidate / "node_modules" / "@playwright" / "test" / "package.json").exists():
            return candidate
    if env:
        raise PlaywrightProbeError(
            f"HARNESS_PLAYWRIGHT_DIR={env}: @playwright/test не найден "
            "(ожидался <dir>/node_modules/@playwright/test/package.json)"
        )
    return None


def ci_environment() -> bool:
    """True в CI: GitHub Actions и большинство CI выставляют CI=true."""
    return os.environ.get("CI", "").strip().lower() not in ("", "0", "false")


def chromium_executable(workdir: Path) -> Path | None:
    """Chromium, которым запустится smoke, или None если браузер не установлен.

    Одного пакета @playwright/test мало: без скачанного браузера
    chromium.launch() падает. Спрашиваем у Playwright его собственный путь
    (учитывает PLAYWRIGHT_BROWSERS_PATH) и проверяем, что бинарь существует.

    None возвращается только когда бинаря действительно нет. Сломанная
    установка (пакет не импортируется, executablePath() падает, node завис
    или отсутствует) не маскируется под пропуск: PlaywrightProbeError с
    явной причиной, чтобы smoke падал, а не тихо skip'ался.
    """
    package = workdir / "node_modules" / "@playwright" / "test"
    code = (
        "const fs = require('fs');"
        f"const {{ chromium }} = require({json.dumps(str(package))});"
        "const executable = chromium.executablePath();"
        "if (!executable) throw new Error('chromium.executablePath() вернул пустое значение');"
        "process.stdout.write(JSON.stringify({ executable, exists: fs.existsSync(executable) }));"
    )
    try:
        proc = subprocess.run(
            ["node", "-e", code],
            cwd=str(workdir),
            text=True,
            capture_output=True,
            timeout=60,
        )
    except subprocess.TimeoutExpired as err:
        raise PlaywrightProbeError(
            "проверка Playwright не уложилась в 60 секунд: chromium.executablePath() завис"
        ) from err
    except OSError as err:
        raise PlaywrightProbeError(
            f"не удалось запустить node для проверки Playwright: {err}"
        ) from err
    if proc.returncode != 0:
        lines = [
            line.strip() for line in (proc.stderr or proc.stdout).splitlines() if line.strip()
        ]
        detail = next(
            (line for line in lines if "Error" in line and not line.startswith("at ")),
            lines[-1] if lines else f"node завершился с кодом {proc.returncode}",
        )
        raise PlaywrightProbeError(f"Playwright установлен, но сломан: {detail}")
    try:
        probe = json.loads(proc.stdout)
        return Path(probe["executable"]) if probe["exists"] else None
    except (json.JSONDecodeError, KeyError, TypeError) as err:
        raise PlaywrightProbeError(
            f"неожиданный вывод проверки Playwright: {proc.stdout!r}"
        ) from err


def browser_smoke_skip_reason(workdir: Path | None, *, ci: bool | None = None) -> str | None:
    """Причина явного пропуска browser smoke или None, если он может идти.

    Бросает PlaywrightProbeError, если Playwright установлен, но сломан.
    ``ci`` переопределяет определение CI из окружения (нужно тестам).

    В CI «Playwright есть, а браузера нет» — не пропуск, а поломка установки:
    иначе упавшая загрузка Chromium оставила бы гейт зелёным. Локально
    отсутствие остаётся явным skip'ом с причиной. Полное отсутствие
    Playwright в CI, который его не ставит, тоже skip: красным должен быть
    сломанный инструмент, а не каждая машина без браузера.
    """
    if ci is None:
        ci = ci_environment()
    if workdir is None:
        return (
            "Playwright не найден: задайте HARNESS_PLAYWRIGHT_DIR или "
            "установите @playwright/test в verify/node_modules"
        )
    if chromium_executable(workdir) is None:
        reason = (
            "Playwright браузер не установлен: выполните "
            "`npx playwright install chromium` в каталоге Playwright "
            f"({workdir}) или задайте PLAYWRIGHT_BROWSERS_PATH"
        )
        if ci:
            raise PlaywrightProbeError(f"в CI browser smoke не пропускается: {reason}")
        return reason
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

    def test_crashed_preview_stderr_is_sanitized(self) -> None:
        # stderr preview'а попадает в терминальный вывод только чистым:
        # URL-токен из текста target-процесса не должен доехать до лога CI.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.workdir(root)
            vite = root / "node_modules" / ".bin" / "vite"
            vite.parent.mkdir(parents=True)
            vite.write_text(
                "#!/bin/sh\n"
                "echo 'config loaded https://internal.example/cfg?token=SECRET' >&2\n"
                "exit 1\n"
            )
            vite.chmod(0o755)
            proc, elapsed = self.smoke(root)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("preview exited:", proc.stderr)
            self.assertNotIn("SECRET", proc.stderr)
            self.assertIn("https://internal.example/cfg", proc.stderr)
            self.assertLess(elapsed, 10, "упавший preview не должен ждать HTTP-таймаут")


class SanitizeTextTest(unittest.TestCase):
    """URL внутри свободного текста чистится, остальной текст не искажается."""

    def sanitize(self, text: str) -> str:
        code = (
            f"const {{ sanitizeText }} = require({json.dumps(str(SCRIPT))});"
            f"console.log(JSON.stringify(sanitizeText({json.dumps(text)})));"
        )
        proc = subprocess.run(["node", "-e", code], text=True, capture_output=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)

    def test_token_url_inside_text_is_stripped(self) -> None:
        got = self.sanitize("boom at https://api.example.com/x?token=secret#frag while loading")
        self.assertEqual(got, "boom at https://api.example.com/x while loading")

    def test_userinfo_is_stripped(self) -> None:
        self.assertEqual(
            self.sanitize("see https://user:pass@example.com/p?q=1"),
            "see https://example.com/p",
        )

    def test_plain_text_is_unchanged(self) -> None:
        text = "TypeError: cannot read properties of undefined (reading 'x')"
        self.assertEqual(self.sanitize(text), text)

    def test_relative_path_query_token_is_stripped(self) -> None:
        # P4 аудит: failed GET /repo/app.js?token=SECRET не должен сохранять
        # токен в errors.console.text / pageerror тексте.
        text = "failed GET /repo/app.js?token=SECRET"
        self.assertEqual(self.sanitize(text), "failed GET /repo/app.js")
        self.assertNotIn("SECRET", self.sanitize(text))

    def test_relative_path_with_fragment_and_hash_is_stripped(self) -> None:
        self.assertEqual(
            self.sanitize("GET /repo/app.js?token=secret#frag failed"),
            "GET /repo/app.js failed",
        )
        self.assertEqual(
            self.sanitize("GET ./assets/app.js?token=secret and ../x.css?key=1"),
            "GET ./assets/app.js and ../x.css",
        )

    def test_word_slash_is_untouched(self) -> None:
        text = "config and/or? maybe not"
        self.assertEqual(self.sanitize(text), text)

    def test_multiple_urls_and_trailing_punctuation(self) -> None:
        self.assertEqual(
            self.sanitize("(https://a.example/x?t=1) and https://b.example/y#z."),
            "(https://a.example/x) and https://b.example/y.",
        )


class FetchTimeoutTest(unittest.TestCase):
    """P4 аудит: HTTP-запросы smoke не должны висеть без таймаута/AbortSignal."""

    def run_node(self, body: str, timeout: int = 20) -> dict:
        code = (
            f"const mod = require({json.dumps(str(SCRIPT))});\n"
            "global.fetch = (url, init) => new Promise((resolve, reject) => {\n"
            "  const signal = init && init.signal;\n"
            "  if (!signal) return; // без AbortSignal мок висит вечно\n"
            "  if (signal.aborted) reject(signal.reason || new Error('aborted'));\n"
            "  signal.addEventListener('abort', () => "
            "reject(signal.reason || new Error('aborted')), { once: true });\n"
            "});\n"
            f"{body}\n"
        )
        proc = subprocess.run(
            ["node", "-e", code], text=True, capture_output=True, timeout=timeout
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)

    def test_fetch_with_timeout_aborts_hanging_request(self) -> None:
        result = self.run_node(
            "(async () => {\n"
            "  const started = Date.now();\n"
            "  try {\n"
            "    await mod.fetchWithTimeout('http://127.0.0.1:1/x', { timeoutMs: 100 });\n"
            "    console.log(JSON.stringify({ ok: true }));\n"
            "  } catch (e) {\n"
            "    console.log(JSON.stringify({\n"
            "      ok: false, msg: String(e), elapsed: Date.now() - started,\n"
            "    }));\n"
            "  }\n"
            "})();"
        )
        self.assertFalse(result["ok"])
        self.assertIn("timed out", result["msg"])
        self.assertLess(result["elapsed"], 5000)

    def test_wait_http_passes_timeout_and_abort_signal(self) -> None:
        result = self.run_node(
            "(async () => {\n"
            "  const controller = new AbortController();\n"
            "  setTimeout(() => controller.abort(new Error('preview stopped')), 100);\n"
            "  const started = Date.now();\n"
            "  try {\n"
            "    await mod.waitHttp('http://127.0.0.1:1/x', 30000, controller.signal);\n"
            "    console.log(JSON.stringify({ ok: true }));\n"
            "  } catch (e) {\n"
            "    console.log(JSON.stringify({\n"
            "      ok: false, msg: String(e), elapsed: Date.now() - started,\n"
            "    }));\n"
            "  }\n"
            "})();"
        )
        self.assertFalse(result["ok"])
        self.assertIn("preview stopped before HTTP readiness", result["msg"])
        self.assertLess(result["elapsed"], 5000)

    def test_check_html_assets_times_out_on_hanging_fetch(self) -> None:
        result = self.run_node(
            "(async () => {\n"
            "  const started = Date.now();\n"
            "  try {\n"
            "    await mod.checkHtmlAssets('http://127.0.0.1:1/repo/', { timeoutMs: 100 });\n"
            "    console.log(JSON.stringify({ ok: true }));\n"
            "  } catch (e) {\n"
            "    console.log(JSON.stringify({\n"
            "      ok: false, msg: String(e), elapsed: Date.now() - started,\n"
            "    }));\n"
            "  }\n"
            "})();"
        )
        self.assertFalse(result["ok"])
        self.assertIn("timed out", result["msg"])
        self.assertLess(result["elapsed"], 5000)


class DiagnosticsReportTest(unittest.TestCase):
    """Классификация диагностики: фатальны только same-origin ошибки и pageerror.

    Сторонние origin (api.github.com, raw.githubusercontent.com) в fah-console#44
    давали 403 (исчерпан guest-лимит на IP runner'а) и 404 (шины ещё нет), что
    валило гейт без дефекта страницы. Ожидаемые 404 data-файлов шины на
    same-origin допускаются явным allowlist'ом.
    """

    BASE = "http://127.0.0.1:4173/repo/"

    def report(self, **raw: object) -> dict:
        payload = {"console": [], "pageerror": [], "requestFailed": [], "http": []}
        payload.update(raw)
        code = (
            f"const {{ buildReport }} = require({json.dumps(str(SCRIPT))});"
            f"const raw = {json.dumps(payload)};"
            f"console.log(JSON.stringify(buildReport(raw, {json.dumps(self.BASE)})));"
        )
        proc = subprocess.run(["node", "-e", code], text=True, capture_output=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)

    def test_same_origin_http_500_is_fatal(self) -> None:
        report = self.report(http=[{"status": 500, "url": self.BASE + "boom"}])
        self.assertEqual([item["status"] for item in report["errors"]["http"]], [500])
        self.assertEqual(report["warnings"]["http"], [])

    def test_cross_origin_403_and_404_are_warnings(self) -> None:
        report = self.report(
            http=[
                {"status": 403, "url": "https://api.github.com/repos/o/r/contents/targets"},
                {"status": 404, "url": "https://raw.githubusercontent.com/o/r/main/data/events.jsonl"},
            ]
        )
        self.assertEqual(report["errors"]["http"], [])
        self.assertEqual([item["status"] for item in report["warnings"]["http"]], [403, 404])
        self.assertTrue(
            all(item["origin"] == "cross-origin" for item in report["warnings"]["http"])
        )

    def test_pageerror_is_always_fatal(self) -> None:
        report = self.report(pageerror=["TypeError: boom"])
        self.assertEqual([item["text"] for item in report["errors"]["pageerror"]], ["TypeError: boom"])

    def test_duplicate_console_errors_are_deduplicated(self) -> None:
        report = self.report(console=[{"text": "same", "url": self.BASE + "app.js"}] * 3)
        self.assertEqual(len(report["errors"]["console"]), 1)
        self.assertEqual(report["errors"]["console"][0]["count"], 3)

    def test_browser_network_console_noise_is_not_double_counted(self) -> None:
        report = self.report(
            console=[
                {
                    "text": "Failed to load resource: the server responded with a status of 403 ()",
                    "url": "https://api.github.com/x",
                }
            ],
            http=[{"status": 403, "url": "https://api.github.com/x"}],
        )
        self.assertEqual(report["errors"]["console"], [])
        self.assertEqual(report["summary"]["suppressedConsoleErrors"], 1)
        self.assertEqual(len(report["warnings"]["http"]), 1)

    def test_same_origin_bus_404_is_expected_empty_warning(self) -> None:
        report = self.report(http=[{"status": 404, "url": self.BASE + "fah-core/data/events.jsonl"}])
        self.assertEqual(report["errors"]["http"], [])
        warning = report["warnings"]["http"][0]
        self.assertTrue(warning["expectedEmpty"])
        self.assertIn("fah-core #299", warning["reason"])

    def test_same_origin_non_bus_404_stays_fatal(self) -> None:
        report = self.report(http=[{"status": 404, "url": self.BASE + "api/issues.json"}])
        self.assertEqual(len(report["errors"]["http"]), 1)

    def test_same_origin_request_failed_is_fatal(self) -> None:
        report = self.report(
            requestFailed=[{"method": "GET", "url": self.BASE + "api", "error": "net::ERR_FAILED"}]
        )
        self.assertEqual(len(report["errors"]["requestFailed"]), 1)

    def test_cross_origin_request_failed_is_warning(self) -> None:
        report = self.report(
            requestFailed=[
                {"method": "GET", "url": "https://api.github.com/x", "error": "net::ERR_FAILED"}
            ]
        )
        self.assertEqual(report["errors"]["requestFailed"], [])
        self.assertEqual(len(report["warnings"]["requestFailed"]), 1)

    def test_console_error_without_url_fails_closed(self) -> None:
        report = self.report(console=[{"text": "mystery", "url": ""}])
        self.assertEqual(report["errors"]["console"][0]["origin"], "unknown")

    def test_query_strings_are_stripped_from_artifact(self) -> None:
        report = self.report(
            http=[{"status": 403, "url": "https://api.github.com/x?access_token=secret"}]
        )
        self.assertEqual(report["warnings"]["http"][0]["url"], "https://api.github.com/x")
        self.assertNotIn("secret", json.dumps(report))

    def test_console_text_url_token_is_stripped(self) -> None:
        report = self.report(
            console=[
                {
                    "text": "fetch failed https://api.github.com/x?access_token=secret",
                    "url": self.BASE + "app.js",
                }
            ]
        )
        text = report["errors"]["console"][0]["text"]
        self.assertEqual(text, "fetch failed https://api.github.com/x")
        self.assertNotIn("secret", json.dumps(report))

    def test_pageerror_text_url_token_is_stripped(self) -> None:
        report = self.report(pageerror=["Error: boom at https://x.example/y?token=secret"])
        text = report["errors"]["pageerror"][0]["text"]
        self.assertEqual(text, "Error: boom at https://x.example/y")
        self.assertNotIn("secret", json.dumps(report))


class _FixtureHandler(http.server.SimpleHTTPRequestHandler):
    """Статичные фикстуры; /boom.png отвечает 500 (same-origin ошибка)."""

    def do_GET(self) -> None:  # noqa: N802
        if self.path.startswith("/boom.png"):
            self.send_error(500, "fixture boom")
            return
        super().do_GET()

    def log_message(self, *args: object) -> None:
        pass


class _RemoteHandler(http.server.BaseHTTPRequestHandler):
    """«Чужой origin»: /forbidden = 403, всё остальное = 404; CORS открыт."""

    def do_GET(self) -> None:  # noqa: N802
        status = 403 if self.path.startswith("/forbidden") else 404
        body = b"{}"
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: object) -> None:
        pass


class BrowserSmokeSkipReasonTest(unittest.TestCase):
    """Пропуск browser smoke обязан быть явным и объяснять причину."""

    def fake_playwright_source(self, root: Path, source: str) -> None:
        package = root / "node_modules" / "@playwright" / "test"
        package.mkdir(parents=True)
        (package / "package.json").write_text(
            json.dumps({"name": "@playwright/test", "main": "index.js"})
        )
        (package / "index.js").write_text(source)

    def fake_playwright(self, root: Path, executable: Path) -> None:
        self.fake_playwright_source(
            root,
            "module.exports = { chromium: { executablePath: () => "
            + json.dumps(str(executable))
            + " } };\n",
        )

    def test_missing_playwright_explains_how_to_provide_it(self) -> None:
        reason = browser_smoke_skip_reason(None, ci=False)
        self.assertIsNotNone(reason)
        self.assertIn("HARNESS_PLAYWRIGHT_DIR", reason or "")

    def test_missing_browser_explains_install_command(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.fake_playwright(root, root / "missing" / "chrome")
            reason = browser_smoke_skip_reason(root, ci=False)
        self.assertIsNotNone(reason)
        self.assertIn("браузер не установлен", reason or "")
        self.assertIn("playwright install chromium", reason or "")

    def test_no_reason_when_browser_executable_exists(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            executable = root / "chromium" / "chrome"
            executable.parent.mkdir()
            executable.write_text("")
            self.fake_playwright(root, executable)
            self.assertIsNone(browser_smoke_skip_reason(root, ci=True))

    def test_ci_fails_when_playwright_has_no_browser(self) -> None:
        """CI с поломанной установкой Chromium не должен оставаться зелёным."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.fake_playwright(root, root / "missing" / "chrome")
            with self.assertRaisesRegex(
                PlaywrightProbeError, "в CI browser smoke не пропускается"
            ) as caught:
                browser_smoke_skip_reason(root, ci=True)
        self.assertIn("playwright install chromium", str(caught.exception))

    def test_ci_without_playwright_toolchain_still_skips(self) -> None:
        """Python-only CI не ставит Playwright: это явный skip, а не поломка."""
        reason = browser_smoke_skip_reason(None, ci=True)
        self.assertIsNotNone(reason)
        self.assertIn("HARNESS_PLAYWRIGHT_DIR", reason or "")

    def test_ci_environment_detection(self) -> None:
        cases = [("true", True), ("1", True), ("TRUE", True),
                 ("", False), ("0", False), ("false", False)]
        for value, expected in cases:
            env = dict(os.environ)
            env.pop("CI", None)
            if value:
                env["CI"] = value
            with self.subTest(ci=value), mock.patch.dict(os.environ, env, clear=True):
                self.assertIs(ci_environment(), expected)

    def test_explicit_playwright_dir_without_package_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = {"HARNESS_PLAYWRIGHT_DIR": str(Path(tmp) / "nope")}
            with mock.patch.dict(os.environ, env):
                with self.assertRaisesRegex(PlaywrightProbeError, "HARNESS_PLAYWRIGHT_DIR"):
                    playwright_workdir()

    def test_unimportable_playwright_fails_instead_of_skipping(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.fake_playwright_source(root, "throw new Error('cannot load playwright');\n")
            with self.assertRaisesRegex(PlaywrightProbeError, "cannot load playwright"):
                browser_smoke_skip_reason(root)

    def test_executable_path_error_fails_instead_of_skipping(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.fake_playwright_source(
                root,
                "module.exports = { chromium: { executablePath: () => {"
                " throw new Error('no browsers registered'); } } };\n",
            )
            with self.assertRaisesRegex(PlaywrightProbeError, "no browsers registered"):
                browser_smoke_skip_reason(root)


class ChromiumProbeFailureTest(unittest.TestCase):
    """Сбой самой проверки Playwright не маскируется под «браузера нет»."""

    def test_timeout_fails_instead_of_skipping(self) -> None:
        timeout = subprocess.TimeoutExpired(cmd=["node", "-e", "probe"], timeout=60)
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(subprocess, "run", side_effect=timeout):
                with self.assertRaisesRegex(PlaywrightProbeError, "60 секунд"):
                    chromium_executable(Path(tmp))

    def test_missing_node_fails_instead_of_skipping(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(subprocess, "run", side_effect=FileNotFoundError("node")):
                with self.assertRaisesRegex(PlaywrightProbeError, "не удалось запустить node"):
                    chromium_executable(Path(tmp))

    def test_unparsable_probe_output_fails_instead_of_skipping(self) -> None:
        outputs = [
            "not json",  # JSONDecodeError
            json.dumps({"executable": "/x"}),  # KeyError: нет exists
        ]
        for stdout in outputs:
            completed = subprocess.CompletedProcess(
                args=[], returncode=0, stdout=stdout, stderr=""
            )
            with self.subTest(stdout=stdout), tempfile.TemporaryDirectory() as tmp:
                with mock.patch.object(subprocess, "run", return_value=completed):
                    with self.assertRaisesRegex(PlaywrightProbeError, "неожиданный вывод"):
                        chromium_executable(Path(tmp))


class BrowserSmokeFixtureTest(unittest.TestCase):
    """Настоящий Chromium против статических фикстур через http.server."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.workdir = playwright_workdir()
        reason = browser_smoke_skip_reason(cls.workdir)
        if reason is not None:
            raise unittest.SkipTest(reason)
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tmp.name) / "site"
        cls.root.mkdir()
        assets = cls.root / "app.js"
        assets.write_text("/* fixture */\n")

        fixture_handler = lambda *args, **kwargs: _FixtureHandler(  # noqa: E731
            *args, directory=str(cls.root), **kwargs
        )
        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), fixture_handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"

        remote_handler = lambda *args, **kwargs: _RemoteHandler(*args, **kwargs)  # noqa: E731
        cls.remote = http.server.ThreadingHTTPServer(("127.0.0.1", 0), remote_handler)
        cls.remote_thread = threading.Thread(target=cls.remote.serve_forever, daemon=True)
        cls.remote_thread.start()
        cls.remote_base = f"http://127.0.0.1:{cls.remote.server_address[1]}"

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
        page("same-origin-500", '<h1>fixture</h1><img src="/boom.png" alt="boom">')
        page(
            "cross-origin-4xx",
            "<h1>fixture</h1>"
            "<script>"
            f"fetch('{cls.remote_base}/forbidden').catch(() => {{}});"
            f"fetch('{cls.remote_base}/missing').catch(() => {{}});"
            "</script>",
        )
        page(
            "pageerror",
            "<h1>fixture</h1>"
            "<script>setTimeout(() => { throw new Error('fixture pageerror'); }, 0);</script>",
        )
        page(
            "token-in-text",
            "<h1>fixture</h1>"
            "<script>"
            "console.error('console fixture https://api.example.com/x?token=SECRET');"
            "setTimeout(() => { throw new Error("
            "'pageerror fixture https://api.example.com/y?token=SECRET'); }, 0);"
            "</script>",
        )
        page(
            "duplicate-console",
            "<h1>fixture</h1>"
            "<script>console.error('duplicate fixture'); console.error('duplicate fixture');</script>",
        )
        page(
            "bus-404",
            "<h1>fixture</h1><script>fetch('/fah-core/data/events.jsonl').catch(() => {});</script>",
        )
        page(
            "late-404",
            "<h1>fixture</h1>"
            "<script>setTimeout(() => fetch('/late-missing.json').catch(() => {}), 200);</script>",
        )

    @classmethod
    def tearDownClass(cls) -> None:
        if getattr(cls, "workdir", None) is None:
            return
        for server in (cls.server, cls.remote):
            server.shutdown()
            server.server_close()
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
                "--settle-timeout", "3000",
            ],
            text=True, capture_output=True, env=env, timeout=120,
        )

    def artifact(self) -> dict:
        path = Path(self.tmp.name) / "runner" / "verify-artifacts" / "live-smoke.json"
        return json.loads(path.read_text())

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

    def test_same_origin_http_500_fails(self) -> None:
        proc = self.smoke("same-origin-500")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("same-origin errors", proc.stderr)
        self.assertEqual([item["status"] for item in self.artifact()["errors"]["http"]], [500])

    def test_cross_origin_403_and_404_only_warn(self) -> None:
        proc = self.smoke("cross-origin-4xx")
        self.assertEqual(proc.returncode, 0, proc.stderr[-2000:])
        artifact = self.artifact()
        self.assertEqual(artifact["errors"]["http"], [])
        self.assertEqual(
            sorted(item["status"] for item in artifact["warnings"]["http"]), [403, 404]
        )
        self.assertTrue(
            all(item["origin"] == "cross-origin" for item in artifact["warnings"]["http"])
        )

    def test_pageerror_fails(self) -> None:
        proc = self.smoke("pageerror")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("page error", proc.stderr)

    def test_url_tokens_in_console_and_pageerror_text_are_stripped(self) -> None:
        proc = self.smoke("token-in-text")
        self.assertNotEqual(proc.returncode, 0)
        artifact = self.artifact()
        self.assertNotIn("SECRET", json.dumps(artifact))
        console_text = artifact["errors"]["console"][0]["text"]
        self.assertIn("console fixture https://api.example.com/x", console_text)
        pageerror_text = artifact["errors"]["pageerror"][0]["text"]
        self.assertIn("pageerror fixture https://api.example.com/y", pageerror_text)

    def test_duplicate_console_errors_are_collapsed(self) -> None:
        proc = self.smoke("duplicate-console")
        self.assertNotEqual(proc.returncode, 0)
        entries = self.artifact()["errors"]["console"]
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["count"], 2)

    def test_bus_404_on_same_origin_is_expected_empty(self) -> None:
        proc = self.smoke("bus-404")
        self.assertEqual(proc.returncode, 0, proc.stderr[-2000:])
        warnings = self.artifact()["warnings"]["http"]
        self.assertEqual(len(warnings), 1)
        self.assertTrue(warnings[0]["expectedEmpty"])

    def test_late_request_after_render_is_captured(self) -> None:
        proc = self.smoke("late-404")
        self.assertNotEqual(proc.returncode, 0)
        urls = [item["url"] for item in self.artifact()["errors"]["http"]]
        self.assertTrue(any(url.endswith("/late-missing.json") for url in urls), urls)


if __name__ == "__main__":
    unittest.main()
