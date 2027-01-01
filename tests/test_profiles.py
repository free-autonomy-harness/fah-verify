"""Регрессии разделения профилей verify: static-site против node-app.

Живой баг (владелец, 2026-12-08, план P4.5): один профиль `node-vite` на все
target'ы — статическому сайту (`fain`) приходилось держать npm-сборку,
хотя node-зависимостей у него нет. Профили разведены: `static-site` (структура
и ссылки, без `npm ci`) и `node-app` (полный node-vite набор). Неизвестный
профиль = ошибка, а не «всё зелёное».
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts.profiles import (  # noqa: E402
    ALIASES,
    APP,
    BOT,
    BOT_DIRS,
    BOT_ENV_RE,
    BOT_FILES,
    KNOWN_MODES,
    KNOWN_PROFILES,
    MODE_TO_PROFILE,
    NODE_APP,
    PROFILE_TO_MODE,
    PYTHON,
    SITE,
    STATIC_SITE,
    VITE_CONFIGS,
    bot_checks,
    detect_mode,
    detect_profile,
    manifest_mode,
    manifest_profiles,
    mode_checks,
    modes_from_manifest,
    node_app_checks,
    normalize_mode,
    normalize_profile,
    profile_checks,
    python_checks,
    resolve_mode,
    static_site_checks,
)
from scripts.static_site import (  # noqa: E402
    HTML_SUFFIXES,
    html_pages,
    link_problems,
    structure_problems,
)
from scripts.verify import load_checks, load_mode, load_profile  # noqa: E402


class ProfileSelectionTest(unittest.TestCase):
    def static_site_repo(self, root: Path) -> None:
        """fain-подобный сайт: package.json без зависимостей, сборка на node."""
        (root / "package.json").write_text(json.dumps({
            "name": "fain",
            "scripts": {
                "typecheck": "node --check js/main.js",
                "test": "node --test test/",
                "build": "node scripts/build.mjs",
            },
        }))
        (root / "package-lock.json").write_text("{}")
        (root / "index.html").write_text(
            "<!DOCTYPE html><html><head><title>fain</title></head>"
            "<body><script src=\"./js/main.js\"></script></body></html>"
        )

    def node_app_repo(self, root: Path) -> None:
        """sandbox-подобное приложение: vite + зависимости."""
        (root / "package.json").write_text(json.dumps({
            "scripts": {
                "typecheck": "tsc --noEmit",
                "test:coverage": "vitest run --coverage",
                "build": "vite build",
                "preview": "vite preview",
            },
            "devDependencies": {"vite": "x", "@playwright/test": "x"},
        }))
        (root / "package-lock.json").write_text("{}")
        (root / "vite.config.ts").write_text("export default {}")

    def test_fain_like_repo_detects_static_site(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.static_site_repo(root)
            self.assertEqual(detect_profile(root), STATIC_SITE)

    def test_sandbox_like_repo_detects_node_app(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.node_app_repo(root)
            self.assertEqual(detect_profile(root), NODE_APP)

    def test_repo_without_package_json_is_static_site(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(detect_profile(Path(tmp)), STATIC_SITE)

    def test_broken_package_json_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "package.json").write_text("{not json")
            with self.assertRaisesRegex(RuntimeError, "package.json"):
                detect_profile(root)

    def test_legacy_node_vite_name_is_node_app(self) -> None:
        self.assertEqual(normalize_profile("node-vite"), NODE_APP)

    def test_unknown_profile_is_error(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "unknown verification profile"):
            normalize_profile("react-app")
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(RuntimeError, "unknown verification profile"):
                profile_checks(Path(tmp), "owner/app", "react-app")


class ProfileChecksTest(unittest.TestCase):
    def node_app_repo(self, root: Path) -> None:
        (root / "package.json").write_text(json.dumps({
            "scripts": {
                "typecheck": "tsc --noEmit",
                "test:coverage": "vitest run --coverage",
                "build": "vite build",
                "preview": "vite preview",
            },
            "devDependencies": {"vite": "x", "@playwright/test": "x"},
        }))
        (root / "package-lock.json").write_text("{}")
        (root / "vite.config.ts").write_text("export default {}")

    def test_static_site_checks_do_not_require_npm_ci(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "index.html").write_text(
                "<!DOCTYPE html><html><body><a href=\"./settings.html\">s</a></body></html>"
            )
            (root / "settings.html").write_text(
                "<!DOCTYPE html><html><body><a href=\"./index.html\">h</a></body></html>"
            )
            checks = static_site_checks(root)
            names = [check["name"] for check in checks]
            self.assertEqual(names, ["static-site-structure", "static-site-links"])
            for check in checks:
                self.assertNotIn("npm ci", check["run"])
                self.assertNotIn("npm run", check["run"])

    def test_static_site_checks_are_empty_for_repo_without_html(self) -> None:
        """Репозиторий без HTML — не сайт: проверки не добавляются."""
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(static_site_checks(Path(tmp)), [])
            strict = static_site_checks(Path(tmp), strict=True)
            self.assertEqual(
                [check["name"] for check in strict],
                ["static-site-structure", "static-site-links"],
            )

    def test_node_app_checks_keep_full_node_vite_set(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.node_app_repo(root)
            checks = node_app_checks(root, "owner/harness-sandbox")
            self.assertEqual(
                [check["name"] for check in checks],
                ["node-npm-ci", "node-typecheck", "node-unit-tests",
                 "node-production-build", "node-playwright-install", "node-production-browser"],
            )

    def test_node_app_profile_on_static_repo_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(RuntimeError, "node-app"):
                node_app_checks(Path(tmp), "owner/site")

    def test_declared_static_site_on_node_app_is_conflict(self) -> None:
        """Явный static-site на Vite-проекте тихо выключил бы npm ci."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.node_app_repo(root)
            with self.assertRaisesRegex(RuntimeError, "declare profile node-app"):
                profile_checks(root, "owner/app", STATIC_SITE, strict=True)

    def test_declared_static_site_on_static_repo_is_fine(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "index.html").write_text(
                "<!DOCTYPE html><html><body>ok</body></html>"
            )
            checks = profile_checks(root, "owner/site", STATIC_SITE, strict=True)
            self.assertEqual(
                [check["name"] for check in checks],
                ["static-site-structure", "static-site-links"],
            )

    def test_checks_yml_declares_profiles(self) -> None:
        self.assertEqual(load_profile(ROOT / "checks.yml", "fain"), STATIC_SITE)
        self.assertEqual(load_profile(ROOT / "checks.yml", "sandbox"), NODE_APP)
        self.assertEqual(load_profile(ROOT / "checks.yml", "unknown-target"), "")

    def test_checks_yml_declares_modes(self) -> None:
        self.assertEqual(load_mode(ROOT / "checks.yml", "fain"), SITE)
        self.assertEqual(load_mode(ROOT / "checks.yml", "sandbox"), APP)
        self.assertEqual(load_mode(ROOT / "checks.yml", "lab"), APP)
        self.assertEqual(load_mode(ROOT / "checks.yml", "console"), APP)
        self.assertEqual(load_mode(ROOT / "checks.yml", "core"), PYTHON)
        self.assertEqual(load_mode(ROOT / "checks.yml", "unknown-target"), "")


class ModeContractTest(unittest.TestCase):
    """Новый контракт `mode: site|app|python|bot` (как в core/verify)."""

    def bot_repo(self, root: Path) -> None:
        (root / "bot.py").write_text("print('bot')\n")
        (root / "tests").mkdir()
        (root / "tests" / "test_bot.py").write_text("import unittest\n")

    def python_repo(self, root: Path) -> None:
        (root / "pyproject.toml").write_text("[project]\nname = 'x'\n")
        (root / "app.py").write_text("print('x')\n")
        (root / "tests").mkdir()
        (root / "tests" / "test_app.py").write_text("import unittest\n")

    def vite_repo(self, root: Path) -> None:
        (root / "package.json").write_text(json.dumps({
            "scripts": {
                "typecheck": "tsc --noEmit",
                "test:coverage": "vitest run --coverage",
                "build": "vite build",
            },
            "devDependencies": {"vite": "x", "@playwright/test": "x"},
        }))
        (root / "package-lock.json").write_text("{}")
        (root / "vite.config.ts").write_text("export default {}")

    def test_mode_names_and_profile_aliases(self) -> None:
        for name in (SITE, APP, PYTHON, BOT):
            self.assertEqual(normalize_mode(name), name)
        self.assertEqual(normalize_mode("static-site"), SITE)
        self.assertEqual(normalize_mode("node-app"), APP)
        self.assertEqual(normalize_mode("node-vite"), APP)

    def test_unknown_mode_fails_closed(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "unknown verification mode"):
            normalize_mode("react-app")
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(RuntimeError, "unknown verification mode"):
                mode_checks(Path(tmp), "owner/app", "react-app")

    def test_detect_mode_by_content(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "index.html").write_text("<!DOCTYPE html><html><body>ok</body></html>")
            self.assertEqual(detect_mode(root), SITE)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.vite_repo(root)
            self.assertEqual(detect_mode(root), APP)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.python_repo(root)
            self.assertEqual(detect_mode(root), PYTHON)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.bot_repo(root)
            self.assertEqual(detect_mode(root), BOT)

    def test_detect_mode_bot_beats_python(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.bot_repo(root)
            (root / "pyproject.toml").write_text("[project]\n")
            self.assertEqual(detect_mode(root), BOT)

    def test_resolve_mode_priority(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.vite_repo(root)
            # mode приоритетнее profile/автодетекта.
            self.assertEqual(resolve_mode(SITE, "node-app", root), SITE)
            # profile — алиас режима, когда mode не объявлен.
            self.assertEqual(resolve_mode("", "node-vite", root), APP)
            # ничего не объявлено — автодетект.
            self.assertEqual(resolve_mode("", "", root), APP)
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "index.html").write_text("<!DOCTYPE html><html><body>ok</body></html>")
            self.assertEqual(resolve_mode("", "", Path(tmp)), SITE)

    def test_modes_from_manifest_prefers_mode(self) -> None:
        self.assertEqual(modes_from_manifest({"mode": PYTHON}), [PYTHON])
        self.assertEqual(
            modes_from_manifest({
                "mode": "python",
                "profile": "static-site",
                "profiles": ["node-app"],
            }),
            [PYTHON],
        )
        self.assertEqual(modes_from_manifest({"profile": "static-site"}), [SITE])
        self.assertEqual(
            modes_from_manifest({"profiles": ["node-vite", "node-app"]}),
            [APP],
        )
        self.assertEqual(modes_from_manifest({}), [])
        self.assertEqual(manifest_mode({"mode": " bot "}), "bot")
        self.assertEqual(manifest_profiles({"profile": "node-app", "profiles": ["node-vite"]}),
                         ["node-app", "node-vite"])
        with self.assertRaisesRegex(RuntimeError, "unknown verification mode"):
            modes_from_manifest({"mode": "react"})

    def test_python_checks_compile_tests_artefacts_and_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.python_repo(root)
            checks = python_checks(root)
            self.assertEqual(
                [check["name"] for check in checks],
                ["python-compile", "python-tests", "python-artefacts", "python-secrets"],
            )
            by_name = {check["name"]: check for check in checks}
            self.assertIn("py_compile", by_name["python-compile"]["run"])
            self.assertIn("unittest discover -s tests", by_name["python-tests"]["run"])
            self.assertIn("find .", by_name["python-artefacts"]["run"])
            self.assertIn("__pycache__", by_name["python-artefacts"]["run"])
            self.assertIn("grep -rInE", by_name["python-secrets"]["run"])

    def test_python_checks_fail_closed_without_sources_or_tests(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            checks = python_checks(Path(tmp))
            by_name = {check["name"]: check for check in checks}
            self.assertTrue(by_name["python-compile"].get("fail_guard"))
            self.assertTrue(by_name["python-tests"].get("fail_guard"))

    def test_bot_checks_use_bot_names_and_secret_pattern(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.bot_repo(root)
            checks = bot_checks(root)
            self.assertEqual(
                [check["name"] for check in checks],
                ["bot-compile", "bot-tests", "bot-artefacts", "bot-secrets"],
            )
            secrets = next(check for check in checks if check["name"] == "bot-secrets")
            self.assertIn("TELEGRAM_BOT_TOKEN", secrets["run"])

    def test_mode_checks_dispatch_and_conflict(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.python_repo(root)
            self.assertEqual(
                [check["name"] for check in mode_checks(root, "owner/py", PYTHON)],
                ["python-compile", "python-tests", "python-artefacts", "python-secrets"],
            )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.vite_repo(root)
            with self.assertRaisesRegex(RuntimeError, "declare profile node-app"):
                mode_checks(root, "owner/app", SITE, strict=True)
            self.assertEqual(
                [check["name"] for check in mode_checks(root, "owner/app", APP)],
                ["node-npm-ci", "node-typecheck", "node-unit-tests",
                 "node-production-build", "node-playwright-install", "node-production-browser"],
            )
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(RuntimeError, "mode app"):
                mode_checks(Path(tmp), "owner/site", APP)


class StaticSiteChecksTest(unittest.TestCase):
    def site(self, root: Path) -> None:
        (root / "index.html").write_text(
            "<!DOCTYPE html><html><head><link href=\"./css/styles.css\" rel=\"stylesheet\">"
            "</head><body><a href=\"./settings.html\">settings</a>"
            "<script src=\"./js/main.js\"></script></body></html>"
        )
        (root / "settings.html").write_text(
            "<!DOCTYPE html><html><body><a href=\"./index.html\">home</a></body></html>"
        )
        (root / "css").mkdir()
        (root / "css" / "styles.css").write_text("body{}")
        (root / "js").mkdir()
        (root / "js" / "main.js").write_text("console.log(1)")

    def test_structure_and_links_pass_for_valid_site(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.site(root)
            self.assertEqual(structure_problems(root), [])
            self.assertEqual(link_problems(root), [])

    def test_broken_local_link_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.site(root)
            (root / "js" / "main.js").unlink()
            problems = link_problems(root)
            self.assertTrue(any("./js/main.js" in problem for problem in problems))

    def test_external_and_absolute_links_are_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "index.html").write_text(
                "<!DOCTYPE html><html><body>"
                "<a href=\"https://example.com/x\">x</a>"
                "<a href=\"mailto:a@b.c\">mail</a>"
                "<a href=\"/fain/assets/app.js\">app</a>"
                "<a href=\"#top\">top</a>"
                "</body></html>"
            )
            self.assertEqual(link_problems(root), [])

    def test_missing_entry_page_only_fails_when_profile_is_explicit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertEqual(structure_problems(root), [])
            self.assertTrue(structure_problems(root, strict=True))

    def test_empty_page_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "index.html").write_text("   \n")
            problems = structure_problems(root, strict=True)
            self.assertTrue(any("empty file" in problem for problem in problems))


class ModeSequenceRegressionTest(unittest.TestCase):
    """Регрессии режима #87: checks выполняются в ОДНОМ workdir подряд.

    Как в verify.py: bash -lc с минимальным env. compile/tests не должны
    оставлять артефактов, которые валит python:artefacts, а secrets — падать
    на собственном кавычении паттерна.
    """

    def run_checks(self, root: Path, checks: list[dict]) -> list[dict]:
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": os.environ.get("HOME", "/tmp"),
            "LANG": os.environ.get("LANG", "C.UTF-8"),
            "CI": "1",
        }
        results = []
        for check in checks:
            proc = subprocess.run(
                ["bash", "-lc", str(check["run"])],
                cwd=str(root), env=env, text=True, capture_output=True,
            )
            results.append({"name": check["name"], "ok": proc.returncode == 0,
                            "code": proc.returncode, "stderr": proc.stderr[-500:]})
        return results

    def python_repo(self, root: Path) -> None:
        (root / "pyproject.toml").write_text("[project]\nname = 'x'\n")
        (root / "app.py").write_text("VALUE = 1\n")
        (root / "tests").mkdir()
        (root / "tests" / "test_app.py").write_text(
            "import unittest\n"
            "class T(unittest.TestCase):\n"
            "    def test_x(self):\n"
            "        self.assertEqual(1, 1)\n"
        )

    def bot_repo(self, root: Path) -> None:
        (root / "bot.py").write_text("print('bot')\n")
        (root / "tests").mkdir()
        (root / "tests" / "test_bot.py").write_text(
            "import unittest\n"
            "class T(unittest.TestCase):\n"
            "    def test_x(self):\n"
            "        self.assertEqual(1, 1)\n"
        )

    def test_python_sequence_green_in_one_workdir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.python_repo(root)
            results = self.run_checks(root, python_checks(root))
            for item in results:
                self.assertTrue(item["ok"], f"{item['name']}: {item['stderr']}")

    def test_bot_sequence_green_in_one_workdir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.bot_repo(root)
            results = self.run_checks(root, bot_checks(root))
            for item in results:
                self.assertTrue(item["ok"], f"{item['name']}: {item['stderr']}")

    def test_secrets_dummy_token_in_tests_is_not_a_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.python_repo(root)
            (root / "tests" / "test_fixtures.py").write_text(
                'TOKEN = "1234567890:AAEdummy-token-for-tests-0000"\n'
            )
            results = self.run_checks(root, python_checks(root))
            secrets = next(item for item in results if item["name"] == "python-secrets")
            self.assertTrue(secrets["ok"], secrets["stderr"])

    def test_secrets_value_with_dot_is_caught(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.python_repo(root)
            (root / "config.py").write_text(
                'NVIDIA_API_KEY = "sk-proj.abcd1234abcd1234.abcd1234"\n'
            )
            results = self.run_checks(root, python_checks(root))
            secrets = next(item for item in results if item["name"] == "python-secrets")
            self.assertFalse(secrets["ok"], "hardcoded secret with dots must fail")

    def test_artefacts_git_based_ignores_run_generated_caches(self) -> None:
        """Кэши, созданные проверками в workdir, не валидят artefacts;
        закоммиченные/застейдженные — валидят (независимо от порядка)."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.python_repo(root)
            git = ["git", "-c", "user.email=t@t", "-c", "user.name=t"]
            subprocess.run(["git", "init", "-q"], cwd=root, check=True)
            subprocess.run([*git, "add", "-A"], cwd=root, check=True)
            subprocess.run([*git, "commit", "-qm", "init"], cwd=root, check=True)
            results = self.run_checks(root, python_checks(root))
            for item in results:
                self.assertTrue(item["ok"], f"{item['name']}: {item['stderr']}")
            (root / "tests" / "__pycache__").mkdir()
            (root / "tests" / "__pycache__" / "junk.pyc").write_text("junk")
            subprocess.run([*git, "add", "-A"], cwd=root, check=True)
            results = self.run_checks(root, python_checks(root))
            artefacts = next(i for i in results if i["name"] == "python-artefacts")
            self.assertFalse(artefacts["ok"], "committed __pycache__ must fail")

    def test_autodetect_readme_mentions_do_not_make_bot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.python_repo(root)
            (root / "README.md").write_text(
                "# x\nSet TELEGRAM_BOT_TOKEN in secrets.\n"
            )
            self.assertEqual(detect_mode(root), PYTHON)

    def test_checks_yml_targets_cover_console(self) -> None:
        checks = load_checks(ROOT / "checks.yml", "console")
        names = [check["name"] for check in checks]
        self.assertIn("readme-exists", names)
        self.assertTrue(all(check.get("run") for check in checks))


class StaticSiteWalkTest(unittest.TestCase):
    """L1/L2: детект сайта и обход HTML согласованы; проверяются ВСЕ страницы."""

    def nested_site(self, root: Path) -> None:
        (root / "docs").mkdir()
        (root / "docs" / "index.html").write_text(
            "<!DOCTYPE html><html><body>"
            "<a href=\"./missing.html\">broken</a></body></html>"
        )

    def test_nested_html_is_detected_and_checked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.nested_site(root)
            # Детект режима: вложенный HTML делает репозиторий сайтом.
            self.assertEqual(detect_mode(root), SITE)
            # И site-проверки реально добавляются (раньше: detect SITE, но
            # entry_pages(root) пуст → ноль проверок).
            names = [check["name"] for check in static_site_checks(root)]
            self.assertIn("static-site-structure", names)
            self.assertIn("static-site-links", names)

    def test_nested_broken_link_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.nested_site(root)
            problems = link_problems(root)
            self.assertTrue(
                any("docs/index.html" in p and "./missing.html" in p for p in problems),
                problems,
            )

    def test_nested_empty_page_is_reported_by_structure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "sub").mkdir()
            (root / "sub" / "empty.html").write_text("   \n")
            self.assertTrue(
                any("sub/empty.html" in p for p in structure_problems(root)),
            )

    def test_service_dirs_are_not_scanned(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "node_modules").mkdir()
            (root / "node_modules" / "index.html").write_text("broken")
            self.assertEqual(link_problems(root), [])


class CheckCommandFailClosedTest(unittest.TestCase):
    """L3/M10: ошибки grep/git и «Ran 0 tests» не превращаются в успех."""

    def run_check(self, root: Path, check: dict) -> subprocess.CompletedProcess:
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": os.environ.get("HOME", "/tmp"),
            "LANG": os.environ.get("LANG", "C.UTF-8"),
            "CI": "1",
        }
        return subprocess.run(
            ["bash", "-lc", str(check["run"])],
            cwd=str(root), env=env, text=True, capture_output=True,
        )

    def test_grep_error_is_not_no_violations(self) -> None:
        # Невалидная ERE: grep выходит с 2 (ошибка), а не 1 (нет совпадений).
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "app.py").write_text("VALUE = 1\n")
            proc = self.run_check(
                root,
                {"name": "secrets", "run": profiles_secrets_run("(")},
            )
            self.assertNotEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("secret scan failed", proc.stderr)

    def test_grep_match_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "app.py").write_text('NVIDIA_API_KEY = "sk-abcdefabcdefabcdef"\n')
            proc = self.run_check(
                root,
                {"name": "secrets", "run": profiles_secrets_run("NVIDIA_API_KEY")},
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("hardcoded secret found", proc.stdout + proc.stderr)

    def test_ran_zero_tests_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "tests").mkdir()
            (root / "tests" / "__init__.py").write_text("")
            checks = python_checks(root)
            tests = next(c for c in checks if c["name"] == "python-tests")
            proc = self.run_check(root, tests)
            self.assertNotEqual(proc.returncode, 0, "Ran 0 tests должен быть failure")
            self.assertIn("Ran 0 tests", proc.stdout + proc.stderr)

    def test_git_error_in_artefacts_check_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # .git существует (каталог), но это не git-репозиторий:
            # git ls-files падает, и это не «артефактов нет».
            (root / ".git").mkdir()
            checks = python_checks(root)
            artefacts = next(c for c in checks if c["name"] == "python-artefacts")
            proc = self.run_check(root, artefacts)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("git ls-files failed", proc.stderr)


def profiles_secrets_run(ere: str) -> str:
    from scripts.profiles import _secrets_run

    return _secrets_run(ere)


class SecretsIndexAndIdentityP1Test(unittest.TestCase):
    """P1: секрет-скан по индексу git, а не по изменяемому worktree."""

    def run_secrets(self, root: Path, mode_checks_list: list[dict]) -> dict:
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(root / "home"),
            "LANG": "C.UTF-8",
            "CI": "1",
        }
        (root / "home").mkdir(exist_ok=True)
        secrets = next(c for c in mode_checks_list if c["name"].endswith("-secrets"))
        proc = subprocess.run(
            ["bash", "--noprofile", "--norc", "-c", str(secrets["run"])],
            cwd=str(root), env=env, text=True, capture_output=True,
        )
        return {"ok": proc.returncode == 0, "out": proc.stdout + proc.stderr}

    def make_git_repo(self, root: Path, line: str) -> None:
        (root / "pyproject.toml").write_text("[project]\nname = 'x'\n")
        (root / "app.py").write_text(f"{line}\n")
        (root / "tests").mkdir()
        (root / "tests" / "test_app.py").write_text(
            "import unittest\n"
            "class T(unittest.TestCase):\n"
            "    def test_x(self):\n"
            "        self.assertEqual(1, 1)\n"
        )
        git = ["git", "-c", "user.email=t@t", "-c", "user.name=t"]
        subprocess.run(["git", "init", "-q"], cwd=root, check=True)
        subprocess.run([*git, "add", "-A"], cwd=root, check=True)
        subprocess.run([*git, "commit", "-qm", "init"], cwd=root, check=True)

    def test_secret_reenabled_in_worktree_still_caught_via_index(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.make_git_repo(root, 'VALUE = 1')
            # Патч добавил секрет в индекс.
            (root / "app.py").write_text('NVIDIA_API_KEY="nvapi-abcdef1234567890"\n')
            subprocess.run(["git", "add", "app.py"], cwd=root, check=True)
            checks = python_checks(root)
            # Тест переписал app.py в worktree, но секрет остался в индексе.
            (root / "app.py").write_text("VALUE = 1\n")
            result = self.run_secrets(root, checks)
            self.assertFalse(result["ok"], "скан worktree обманут переписанным app.py")
            self.assertIn("hardcoded secret found", result["out"])

    def test_secret_in_index_and_clean_worktree_caught(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.make_git_repo(root, 'NVIDIA_API_KEY="nvapi-abcdef1234567890"')
            (root / "app.py").write_text("VALUE = 1\n")
            result = self.run_secrets(root, python_checks(root))
            self.assertFalse(result["ok"])
            self.assertIn("hardcoded secret found", result["out"])

    def test_clean_git_repo_passes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.make_git_repo(root, "VALUE = 1")
            result = self.run_secrets(root, python_checks(root))
            self.assertTrue(result["ok"], result["out"])


class SecretsScanUnquotedAssignmentTest(unittest.TestCase):
    """F6: кавычка вокруг значения секрета опциональна.

    Прежний паттерн требовал `[\"']` с обеих сторон, и присваивание
    `NVIDIA_API_KEY=nvapi-...` (типичный .env-стиль) ускользало от скана.
    Некавыченное значение той же длины ≥16 должно ловиться, кавыченное —
    по-прежнему ловится, короткие/посторонние строки — по-прежнему мимо.
    """

    def make_repo(self, root: Path, line: str) -> list[dict]:
        (root / "pyproject.toml").write_text("[project]\nname = 'x'\n")
        (root / "app.py").write_text(f"{line}\n")
        (root / "tests").mkdir()
        (root / "tests" / "test_app.py").write_text(
            "import unittest\n"
            "class T(unittest.TestCase):\n"
            "    def test_x(self):\n"
            "        self.assertEqual(1, 1)\n"
        )
        return python_checks(root)

    def run_secrets(self, line: str) -> dict:
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": os.environ.get("HOME", "/tmp"),
            "LANG": os.environ.get("LANG", "C.UTF-8"),
            "CI": "1",
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            checks = self.make_repo(root, line)
            secrets = next(c for c in checks if c["name"] == "python-secrets")
            proc = subprocess.run(
                ["bash", "-lc", str(secrets["run"])],
                cwd=str(root), env=env, text=True, capture_output=True,
            )
            return {"ok": proc.returncode == 0, "out": proc.stdout + proc.stderr}

    def test_unquoted_assignment_is_caught(self) -> None:
        for line in (
            "NVIDIA_API_KEY=nvapi-abcdefabcdef123456",
            "NVIDIA_API_KEY = nvapi-abcdefabcdef123456",
            "OPENAI_API_KEY=sk-unquoted-abcdef123456",
        ):
            with self.subTest(line=line):
                result = self.run_secrets(line)
                self.assertFalse(result["ok"], "unquoted secret must fail scan")

    def test_quoted_assignment_is_still_caught(self) -> None:
        for line in (
            'NVIDIA_API_KEY = "sk-proj.abcd1234abcd1234.abcd1234"',
            "NVIDIA_API_KEY = 'nvapi-abcdefabcdef123456'",
            'TELEGRAM_BOT_TOKEN = "1234567890:AAEdummy-token-0000"',
        ):
            with self.subTest(line=line):
                result = self.run_secrets(line)
                self.assertFalse(result["ok"], "quoted secret must fail scan")

    def test_clean_lines_are_not_flagged(self) -> None:
        for line in (
            "NVIDIA_API_KEY=os.environ.get('NVIDIA_API_KEY')",
            "VALUE = 1",
            "API_KEY_SIZE = 123456789012345678",
        ):
            with self.subTest(line=line):
                result = self.run_secrets(line)
                self.assertTrue(result["ok"], f"false positive: {result['out']}")


class BotSecretsEreTest(unittest.TestCase):
    """BOT_SECRETS_ERE: полные имена бот-токенов ловятся сами по себе.

    Прежний паттерн требовал обязательный суффикс `_[A-Z_]*(KEY|TOKEN|SECRET)`
    после альтернации, поэтому `TELEGRAM_BOT_TOKEN = '...'` (BOT-режим)
    ускользал от скана (false negative). Проверяем реальный `bot-secrets`
    check, т.е. grep -E по фикстуре.
    """

    def make_bot_repo(self, root: Path, line: str) -> list[dict]:
        (root / "bot.py").write_text("print('bot')\n")
        (root / "config.py").write_text(f"{line}\n")
        (root / "tests").mkdir()
        (root / "tests" / "test_bot.py").write_text(
            "import unittest\n"
            "class T(unittest.TestCase):\n"
            "    def test_x(self):\n"
            "        self.assertEqual(1, 1)\n"
        )
        return bot_checks(root)

    def run_bot_secrets(self, line: str) -> dict:
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": os.environ.get("HOME", "/tmp"),
            "LANG": os.environ.get("LANG", "C.UTF-8"),
            "CI": "1",
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            checks = self.make_bot_repo(root, line)
            secrets = next(c for c in checks if c["name"] == "bot-secrets")
            proc = subprocess.run(
                ["bash", "-lc", str(secrets["run"])],
                cwd=str(root), env=env, text=True, capture_output=True,
            )
            return {"ok": proc.returncode == 0, "out": proc.stdout + proc.stderr}

    def test_full_bot_names_are_caught(self) -> None:
        for line in (
            "TELEGRAM_BOT_TOKEN = '123456789:AAEdummy-token-0000'",
            'TELEGRAM_BOT_TOKEN = "1234567890:AAEdummy-token-0000"',
            "TELEGRAM_BOT_TOKEN=123456789:AAEdummy-token-0000",
            "BOT_TOKEN = '123456789:AAEdummy-token-0000'",
            "BOT_TOKEN=123456789:AAEdummy-token-0000",
            "DISCORD_TOKEN = 'MTIzNDU2Nzg5MDEyMzQ1Njc4OTA'",
        ):
            with self.subTest(line=line):
                result = self.run_bot_secrets(line)
                self.assertFalse(result["ok"], "full bot secret must fail scan")

    def test_bot_prefix_variants_are_caught(self) -> None:
        for line in (
            "TELEGRAM_BOT_TOKEN_KEY = '123456789:AAEdummy-token-0000'",
            "BOT_TOKEN_SECRET=abcdefghijklmnop1234",
            "DISCORD_TOKEN_KEY = abcd1234abcd1234abcd",
            "TELEGRAM_BOT_TOKEN_KEY=nvapi-abcdefabcdef123456",
        ):
            with self.subTest(line=line):
                result = self.run_bot_secrets(line)
                self.assertFalse(result["ok"], "prefixed bot secret must fail scan")

    def test_provider_names_still_need_suffix(self) -> None:
        for line in (
            "NVIDIA_API_KEY=nvapi-abcdefabcdef123456",
            'OPENAI_API_KEY = "sk-proj.abcd1234abcd1234.abcd1234"',
            "ANTHROPIC_API_KEY=sk-ant-abcdefabcdef123456",
            "OPENAI_TOKEN=sk-unquoted-abcdef123456",
        ):
            with self.subTest(line=line):
                result = self.run_bot_secrets(line)
                self.assertFalse(result["ok"], "provider secret must fail scan")

    def test_clean_bot_lines_are_not_flagged(self) -> None:
        for line in (
            "TELEGRAM_BOT_TOKEN = 'short'",
            "BOT_TOKEN = 'short'",
            "TELEGRAM_BOT_TOKEN = os.environ.get('TELEGRAM_BOT_TOKEN')",
            "NVIDIA_API_KEY=os.environ.get('NVIDIA_API_KEY')",
            "MY_BOT_TOKEN_FOO = 1234567890123456789",
            "VALUE = 1",
            "API_KEY_SIZE = 123456789012345678",
            "OPENAI_API_KEY='sk-short'",
        ):
            with self.subTest(line=line):
                result = self.run_bot_secrets(line)
                self.assertTrue(result["ok"], f"false positive: {result['out']}")


class ProfilesVocabularyParityTest(unittest.TestCase):
    """T90: словарь профилей `scripts/profiles.py` зафиксирован фикстурой.

    Словарь общий с core-слоем (`verify/profiles.py`), но копии живут
    раздельно («логика портирована копированием»). Фикстура
    `tests/fixtures/profiles_vocabulary.json` фиксирует канонический словарь
    verify; при заданном `HARNESS_CORE_CHECKOUT` (read-only путь к core)
    тот же словарь читается из core-чекаута и сравнивается — drift виден
    сразу. Без переменной обязательна fixture-сверка; core-сверка
    опциональна. Поведение verify не меняется: тесты только читают уже
    существующие константы.
    """

    FIXTURE = ROOT / "tests" / "fixtures" / "profiles_vocabulary.json"

    CORE_PROBE = r"""
import json
import sys
from pathlib import Path

import verify.profiles as profiles

payload = json.loads(sys.argv[1])
print(json.dumps({
    "aliases": dict(profiles.ALIASES),
    "bot_dirs": sorted(profiles.BOT_DIRS),
    "bot_env_pattern": profiles.BOT_ENV_RE.pattern,
    "bot_files": sorted(profiles.BOT_FILES),
    "detect_mode": [profiles.detect_mode(Path(path)) for path in payload],
    "mode_to_profile": dict(profiles.MODE_TO_PROFILE),
    "modes": sorted(profiles.KNOWN_MODES),
    "profile_to_mode": dict(profiles.PROFILE_TO_MODE),
    "profiles": sorted(profiles.KNOWN_PROFILES),
    "vite_configs": sorted(profiles.VITE_CONFIGS),
}, sort_keys=True))
"""

    def fixture(self) -> dict:
        with self.FIXTURE.open(encoding="utf-8") as handle:
            return json.load(handle)

    def auto_detect(self) -> dict:
        return self.fixture()["auto_detect"]

    def fixture_vocabulary(self) -> dict:
        """Константная часть фикстуры в форме `vocabulary()`."""
        data = self.fixture()
        auto = data["auto_detect"]
        return {
            "aliases": data["aliases"],
            "modes": data["modes"],
            "profiles": data["profiles"],
            "profile_to_mode": data["profile_to_mode"],
            "mode_to_profile": data["mode_to_profile"],
            "bot_dirs": auto["bot_dirs"],
            "bot_env_pattern": auto["bot_env_pattern"],
            "bot_files": auto["bot_files"],
            "vite_configs": auto["vite_configs"],
        }

    def vocabulary(self) -> dict:
        """Живой словарь verify в форме фикстуры."""
        return {
            "aliases": dict(ALIASES),
            "modes": sorted(KNOWN_MODES),
            "profiles": sorted(KNOWN_PROFILES),
            "profile_to_mode": dict(PROFILE_TO_MODE),
            "mode_to_profile": dict(MODE_TO_PROFILE),
            "bot_dirs": sorted(BOT_DIRS),
            "bot_env_pattern": BOT_ENV_RE.pattern,
            "bot_files": sorted(BOT_FILES),
            "vite_configs": sorted(VITE_CONFIGS),
        }

    def test_fixture_is_canonical_sorted_json(self) -> None:
        raw = self.FIXTURE.read_text(encoding="utf-8")
        data = json.loads(raw)
        self.assertEqual(
            raw,
            json.dumps(data, indent=2, sort_keys=True) + "\n",
            "fixture must be canonical: json.dumps(data, indent=2, sort_keys=True) + newline",
        )
        self.assertEqual(
            sorted(data),
            [
                "aliases",
                "auto_detect",
                "mode_to_profile",
                "modes",
                "profile_to_mode",
                "profiles",
                "version",
            ],
        )
        self.assertIs(type(data["version"]), int)
        self.assertGreaterEqual(data["version"], 1)
        for key in ("profiles", "modes"):
            self.assertEqual(data[key], sorted(data[key]), f"{key} must be sorted")
        auto = data["auto_detect"]
        for key in ("bot_dirs", "bot_files", "python_markers", "vite_configs"):
            self.assertEqual(auto[key], sorted(auto[key]), f"auto_detect.{key} must be sorted")
        # priority порядко-зависим: это не множество, а последовательность.
        self.assertEqual(len(auto["priority"]), 4)
        self.assertEqual(set(auto["priority"]), set(data["modes"]))

    def test_vocabulary_matches_fixture(self) -> None:
        self.assertEqual(self.vocabulary(), self.fixture_vocabulary())

    def test_alias_and_mode_invariants(self) -> None:
        for alias, canonical in ALIASES.items():
            self.assertIn(canonical, KNOWN_PROFILES, f"alias {alias!r} -> unknown profile")
            self.assertNotIn(alias, KNOWN_PROFILES, f"alias {alias!r} must not be canonical")
            self.assertEqual(normalize_profile(alias), canonical)
            self.assertEqual(normalize_mode(alias), PROFILE_TO_MODE[canonical])
        for profile in KNOWN_PROFILES:
            self.assertIn(PROFILE_TO_MODE[profile], KNOWN_MODES, profile)
        for mode, profile in MODE_TO_PROFILE.items():
            self.assertIn(mode, KNOWN_MODES)
            self.assertEqual(PROFILE_TO_MODE[profile], mode)
        for name in (*KNOWN_PROFILES, *ALIASES):
            self.assertEqual(normalize_profile(name), ALIASES.get(name, name))
        for name in (*KNOWN_PROFILES, *ALIASES, *KNOWN_MODES):
            self.assertEqual(normalize_mode(name), PROFILE_TO_MODE.get(name, name))
        self.assertEqual(normalize_profile(" node-app "), NODE_APP)

    def test_unknown_names_fail_closed_and_are_not_in_fixture(self) -> None:
        data = self.fixture()
        known = set(data["profiles"]) | set(data["aliases"]) | set(data["modes"])
        unknown = "react-app"
        self.assertNotIn(unknown, known)
        with self.assertRaisesRegex(RuntimeError, "unknown verification profile"):
            normalize_profile(unknown)
        with self.assertRaisesRegex(RuntimeError, "unknown verification mode"):
            normalize_mode(unknown)
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(RuntimeError, "unknown verification profile"):
                profile_checks(Path(tmp), "owner/app", unknown)
            with self.assertRaisesRegex(RuntimeError, "unknown verification mode"):
                mode_checks(Path(tmp), "owner/app", unknown)

    def test_public_vocabulary_is_exported(self) -> None:
        from scripts import profiles as profiles_module

        for name in (
            "ALIASES",
            "KNOWN_MODES",
            "KNOWN_PROFILES",
            "MODE_TO_PROFILE",
            "PROFILE_TO_MODE",
        ):
            self.assertIn(name, profiles_module.__all__)

    def priority_repo(self, root: Path) -> None:
        """Checkout со всеми слоями auto-detect сразу."""
        (root / "bot.py").write_text("print('bot')\n")
        (root / "pyproject.toml").write_text("[project]\nname = 'x'\n")
        (root / "package.json").write_text(json.dumps({"devDependencies": {"vite": "x"}}))
        (root / "vite.config.ts").write_text("export default {}\n")
        (root / "index.html").write_text("<!DOCTYPE html><html><body>ok</body></html>")

    def strip_priority_layer(self, root: Path, layer: str) -> None:
        if layer == BOT:
            (root / "bot.py").unlink()
        elif layer == PYTHON:
            (root / "pyproject.toml").unlink()
        elif layer == APP:
            (root / "vite.config.ts").unlink()
            (root / "package.json").write_text("{}")
        elif layer == SITE:
            (root / "index.html").unlink()
        else:
            self.fail(f"fixture priority names unknown layer {layer!r}")

    def test_auto_detect_priority_matches_fixture(self) -> None:
        auto = self.auto_detect()
        expected = [*auto["priority"], auto["site_fallback"]]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.priority_repo(root)
            observed = [detect_mode(root)]
            for layer in auto["priority"]:
                self.strip_priority_layer(root, layer)
                observed.append(detect_mode(root))
        self.assertEqual(observed, expected)

    def test_python_markers_from_fixture_detect_python(self) -> None:
        for marker in self.auto_detect()["python_markers"]:
            with self.subTest(marker=marker), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root / marker).write_text("x\n")
                self.assertEqual(detect_mode(root), PYTHON)

    def test_plain_package_json_stays_site_and_vite_goes_app(self) -> None:
        """fain-подобный сайт с package.json ради сборки остаётся сайтом."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "package.json").write_text(json.dumps({
                "name": "fain",
                "scripts": {"build": "node scripts/build.mjs"},
            }))
            (root / "index.html").write_text("<!DOCTYPE html><html><body>ok</body></html>")
            self.assertEqual(detect_profile(root), STATIC_SITE)
            self.assertEqual(detect_mode(root), SITE)
            (root / "package.json").write_text(
                json.dumps({"devDependencies": {self.auto_detect()["vite_dependency"]: "x"}})
            )
            self.assertEqual(detect_profile(root), NODE_APP)
            self.assertEqual(detect_mode(root), APP)

    def test_vite_config_alone_detects_node_app(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "package.json").write_text(json.dumps({"name": "x"}))
            (root / self.auto_detect()["vite_configs"][-1]).write_text("export default {}\n")
            self.assertEqual(detect_profile(root), NODE_APP)
            self.assertEqual(detect_mode(root), APP)

    def test_html_suffix_from_fixture_is_detected(self) -> None:
        """html_suffix из фикстуры реально распознаётся обходом HTML.

        `detect_mode` для сайта совпадает с fallback (`site`), поэтому один
        режим ничего не доказывает: проверяем фактический обход страниц и
        членство суффикса в живом списке.
        """
        suffix = self.auto_detect()["html_suffix"]
        self.assertIn(suffix, HTML_SUFFIXES)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            page = root / f"index{suffix}"
            page.write_text("<!DOCTYPE html><html><body>ok</body></html>")
            self.assertEqual(html_pages(root), [page])
            self.assertEqual(detect_mode(root), SITE)

    # --- опциональная сверка с core-копией словаря -------------------------

    def core_checkout(self) -> Path | None:
        value = os.environ.get("HARNESS_CORE_CHECKOUT", "").strip()
        return Path(value).expanduser() if value else None

    def probe_core(self, checkout: Path, paths: list[str]) -> dict:
        """Импортировать core/verify/profiles.py в отдельном процессе.

        Отдельный процесс: `scripts`/`verify` уже импортированы из
        fah-verify, и подмена их в sys.modules исказила бы сверку. `-B` и
        PYTHONDONTWRITEBYTECODE: core-чекаут read-only, без __pycache__.
        """
        env = dict(os.environ)
        env["PYTHONPATH"] = str(checkout)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        proc = subprocess.run(
            [sys.executable, "-B", "-c", self.CORE_PROBE, json.dumps(paths)],
            cwd=str(checkout),
            env=env,
            text=True,
            capture_output=True,
            timeout=120,
        )
        self.assertEqual(proc.returncode, 0, f"core probe failed: {proc.stderr[-2000:]}")
        return json.loads(proc.stdout)

    def test_core_checkout_vocabulary_matches_fixture_when_configured(self) -> None:
        checkout = self.core_checkout()
        if checkout is None:
            self.skipTest(
                "HARNESS_CORE_CHECKOUT is not set: core parity is optional, "
                "fixture parity is mandatory and runs without it"
            )
        self.assertTrue(
            (checkout / "verify" / "profiles.py").is_file(),
            f"HARNESS_CORE_CHECKOUT={checkout} has no verify/profiles.py",
        )
        auto = self.auto_detect()
        with tempfile.TemporaryDirectory() as tmp:
            # Каждый слой снимается в отдельной копии: core-процесс читает
            # все пути после завершения цикла, а не в момент снятия снимка.
            root = Path(tmp) / "stage0"
            root.mkdir()
            self.priority_repo(root)
            paths = [str(root)]
            for index, layer in enumerate(auto["priority"], start=1):
                root = Path(tmp) / f"stage{index}"
                shutil.copytree(paths[-1], root)
                self.strip_priority_layer(root, layer)
                paths.append(str(root))
            core = self.probe_core(checkout, paths)
        expected = self.vocabulary()
        expected["detect_mode"] = [*auto["priority"], auto["site_fallback"]]
        drift = {
            key: {"fah-verify": expected[key], "fah-core": core.get(key)}
            for key in expected
            if core.get(key) != expected[key]
        }
        self.assertEqual(drift, {}, f"profile vocabulary drift core vs verify: {drift}")


class ProfilesP3AuditTest(unittest.TestCase):
    """P3-аудит fah-verify (main 24cc1eb): DISCORD/Telegram-секреты, workdir
    под build/tests/docs, symlink-чтение вне репозитория."""

    ENV = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", "/tmp"),
        "LANG": os.environ.get("LANG", "C.UTF-8"),
        "CI": "1",
    }

    def python_repo(self, root: Path) -> None:
        (root / "pyproject.toml").write_text("[project]\nname = 'x'\n")
        (root / "app.py").write_text("VALUE = 1\n")
        (root / "tests").mkdir()
        (root / "tests" / "test_app.py").write_text(
            "import unittest\n"
            "class T(unittest.TestCase):\n"
            "    def test_x(self):\n"
            "        self.assertEqual(1, 1)\n"
        )

    def bot_repo(self, root: Path) -> None:
        (root / "bot.py").write_text("print('bot')\n")
        (root / "tests").mkdir()
        (root / "tests" / "test_bot.py").write_text(
            "import unittest\n"
            "class T(unittest.TestCase):\n"
            "    def test_x(self):\n"
            "        self.assertEqual(1, 1)\n"
        )

    def run_check(self, root: Path, check: dict) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["bash", "-lc", str(check["run"])],
            cwd=str(root), env=self.ENV, text=True, capture_output=True,
        )

    def run_secrets(self, root: Path, checks: list[dict], name: str) -> subprocess.CompletedProcess:
        check = next(c for c in checks if c["name"] == name)
        return self.run_check(root, check)

    # --- P3-a: DISCORD/Telegram секреты и bot-маркер -----------------------

    def test_discord_token_caught_in_python_mode(self) -> None:
        for line in (
            "DISCORD_TOKEN = 'MTIzNDU2Nzg5MDEyMzQ1Njc4OTA'",
            'DISCORD_TOKEN="MTIzNDU2Nzg5MDEyMzQ1Njc4OTA"',
            "DISCORD_BOT_TOKEN=MTIzNDU2Nzg5MDEyMzQ1Njc4OTA",
        ):
            with self.subTest(line=line), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                self.python_repo(root)
                (root / "settings.py").write_text(f"{line}\n")
                proc = self.run_secrets(root, python_checks(root), "python-secrets")
                self.assertNotEqual(proc.returncode, 0, f"DISCORD secret must fail: {line}")
                self.assertIn("hardcoded secret found", proc.stdout + proc.stderr)

    def test_discord_token_is_bot_marker(self) -> None:
        for line in (
            # Одинокое упоминание DISCORD_TOKEN (без второго в os.environ):
            # старый BOT_ENV_RE требовал `.*_` и такой маркер пропускал.
            "DISCORD_TOKEN = load_secret()\n",
            "TOKEN = os.getenv('DISCORD_TOKEN')\n",
            "DISCORD_BOT_TOKEN = load_secret()\n",
        ):
            with self.subTest(line=line), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                self.python_repo(root)
                (root / "settings.py").write_text(line)
                self.assertEqual(detect_mode(root), BOT)

    def test_telegram_api_key_caught_in_bot_mode(self) -> None:
        for line in (
            "TELEGRAM_API_KEY = '123456789:AAEdummy-token-0000'",
            'TELEGRAM_API_KEY="123456789:AAEdummy-token-0000"',
            "TELEGRAM_API_KEY=123456789:AAEdummy-token-0000",
            "DISCORD_BOT_TOKEN = 'MTIzNDU2Nzg5MDEyMzQ1Njc4OTA'",
            "TELEGRAM_BOT_TOKEN = '123456789:AAEdummy-token-0000'",
        ):
            with self.subTest(line=line), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                self.bot_repo(root)
                (root / "config.py").write_text(f"{line}\n")
                proc = self.run_secrets(root, bot_checks(root), "bot-secrets")
                self.assertNotEqual(proc.returncode, 0, f"bot secret must fail: {line}")
                self.assertIn("hardcoded secret found", proc.stdout + proc.stderr)

    def test_telegram_api_key_env_lookup_not_flagged(self) -> None:
        for line in (
            "TELEGRAM_API_KEY = os.environ.get('TELEGRAM_API_KEY')",
            "TELEGRAM_API_KEY = 'short'",
            "DISCORD_TOKEN = os.environ.get('DISCORD_TOKEN')",
            "VALUE = 1",
        ):
            with self.subTest(line=line), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                self.bot_repo(root)
                (root / "config.py").write_text(f"{line}\n")
                proc = self.run_secrets(root, bot_checks(root), "bot-secrets")
                self.assertTrue(proc.returncode == 0, f"false positive: {line}: {proc.stdout}{proc.stderr}")

    # --- P3-b: workdir под build/tests/docs --------------------------------

    def test_bot_markers_relative_to_workdir_under_build(self) -> None:
        for parent in ("build", "tests", "docs"):
            with self.subTest(parent=parent), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp) / parent / "repo"
                root.mkdir(parents=True)
                (root / "pyproject.toml").write_text("[project]\nname = 'x'\n")
                (root / "settings.py").write_text(
                    "TELEGRAM_BOT_TOKEN = os.environ.get('TELEGRAM_BOT_TOKEN')\n"
                )
                self.assertEqual(detect_mode(root), BOT)

    def test_bot_markers_still_skip_docs_and_tests_inside_repo(self) -> None:
        for sub in ("docs", "tests", "examples"):
            with self.subTest(sub=sub), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp) / "build" / "repo"
                subdir = root / sub
                subdir.mkdir(parents=True)
                (root / "pyproject.toml").write_text("[project]\nname = 'x'\n")
                (root / "app.py").write_text("VALUE = 1\n")
                (subdir / "note.py").write_text(
                    "TELEGRAM_BOT_TOKEN = os.environ.get('TELEGRAM_BOT_TOKEN')\n"
                )
                self.assertEqual(detect_mode(root), PYTHON)

    # --- P3-c: symlink-файлы не читаются --------------------------------

    def test_py_sources_and_checks_skip_symlink_outside_repo(self) -> None:
        from scripts.profiles import _py_sources

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            self.python_repo(root)
            outside = Path(tmp) / "outside_secret.txt"
            outside.write_text(
                "NVIDIA_API_KEY = 'sk-proj.outside1234567890abcd'\n"
                "this is not valid python !!!\n"
            )
            (root / "linked.py").symlink_to(outside)
            self.assertNotIn(root / "linked.py", _py_sources(root))
            self.assertNotIn(outside, _py_sources(root))

            checks = python_checks(root)
            compile_proc = self.run_check(root, next(c for c in checks if c["name"] == "python-compile"))
            self.assertEqual(compile_proc.returncode, 0, compile_proc.stderr)
            secrets_proc = self.run_secrets(root, checks, "python-secrets")
            self.assertEqual(secrets_proc.returncode, 0, secrets_proc.stdout + secrets_proc.stderr)
            self.assertNotIn("outside_secret", compile_proc.stdout + compile_proc.stderr)
            self.assertNotIn("SECRET OUTSIDE", secrets_proc.stdout + secrets_proc.stderr)

    def test_symlink_to_external_secret_not_read_by_grep(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            self.python_repo(root)
            outside = Path(tmp) / "outside.txt"
            outside.write_text("NVIDIA_API_KEY = 'sk-proj.outside1234567890abcd'\n")
            (root / "leak.py").symlink_to(outside)
            proc = self.run_secrets(root, python_checks(root), "python-secrets")
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertNotIn("outside.txt", proc.stdout + proc.stderr)


class ProfilesBoundedReadTest(unittest.TestCase):
    """Bounded чтение checkout-файлов profiles: oversize/симлинк — fail-closed."""

    def test_package_oversized_is_invalid_package_json(self) -> None:
        from unittest import mock as _mock
        from scripts import profiles as profiles_module

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            raw = json.dumps({"dependencies": {"vite": "x"}})
            (root / "package.json").write_text(raw, encoding="utf-8")
            with _mock.patch.object(
                profiles_module, "MAX_PACKAGE_JSON_BYTES", len(raw) - 1
            ):
                with self.assertRaisesRegex(
                    RuntimeError, "cannot detect verification mode"
                ):
                    detect_profile(root)

    def test_package_symlink_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            real = root / "real.json"
            real.write_text('{"dependencies": {"vite": "x"}}', encoding="utf-8")
            try:
                (root / "package.json").symlink_to(real)
            except (OSError, NotImplementedError):
                self.skipTest("symlinks are not supported on this platform")
            with self.assertRaisesRegex(
                RuntimeError, "cannot detect verification mode"
            ):
                detect_profile(root)

    def test_package_broken_symlink_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            try:
                (root / "package.json").symlink_to(root / "missing.json")
            except (OSError, NotImplementedError):
                self.skipTest("symlinks are not supported on this platform")
            with self.assertRaisesRegex(
                RuntimeError, "cannot detect verification mode"
            ):
                detect_profile(root)

    def test_package_fifo_is_rejected(self) -> None:
        import os as _os

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fifo = root / "package.json"
            if not hasattr(_os, "mkfifo"):
                self.skipTest("mkfifo is not supported on this platform")
            try:
                _os.mkfifo(fifo)
            except (OSError, NotImplementedError):
                self.skipTest("mkfifo is not supported in this environment")
            with self.assertRaisesRegex(
                RuntimeError, "cannot detect verification mode"
            ):
                detect_profile(root)

    def test_bot_scan_skips_oversized_and_symlink_files(self) -> None:
        from unittest import mock as _mock
        from scripts import profiles as profiles_module

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            (root / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
            (root / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
            (root / "huge.py").write_text(
                "TELEGRAM_BOT_TOKEN = 'x'\n" + "x" * 100, encoding="utf-8"
            )
            outside_dir = Path(tmp) / "outside"
            outside_dir.mkdir()
            outside = outside_dir / "outside.py"
            outside.write_text("TELEGRAM_BOT_TOKEN = 'x'\n", encoding="utf-8")
            try:
                (root / "linked.py").symlink_to(outside)
            except (OSError, NotImplementedError):
                self.skipTest("symlinks are not supported on this platform")
            with _mock.patch.object(
                profiles_module, "MAX_BOT_SCAN_FILE_BYTES", 50
            ):
                self.assertFalse(profiles_module._has_bot_markers(root))

if __name__ == "__main__":
    unittest.main()
