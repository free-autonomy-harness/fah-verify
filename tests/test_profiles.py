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
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts.profiles import (  # noqa: E402
    APP,
    BOT,
    NODE_APP,
    PYTHON,
    SITE,
    STATIC_SITE,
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
from scripts.static_site import link_problems, structure_problems  # noqa: E402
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
            self.assertIn("grep -RInE", by_name["python-secrets"]["run"])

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


if __name__ == "__main__":
    unittest.main()
