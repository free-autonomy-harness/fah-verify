"""Регрессии разделения профилей verify: static-site против node-app.

Живой баг (владелец, 2026-12-08, план P4.5): один профиль `node-vite` на все
target'ы — статическому сайту (`harness-fain`) приходилось держать npm-сборку,
хотя node-зависимостей у него нет. Профили разведены: `static-site` (структура
и ссылки, без `npm ci`) и `node-app` (полный node-vite набор). Неизвестный
профиль = ошибка, а не «всё зелёное».
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts.profiles import (  # noqa: E402
    NODE_APP,
    STATIC_SITE,
    detect_profile,
    node_app_checks,
    normalize_profile,
    profile_checks,
    static_site_checks,
)
from scripts.static_site import link_problems, structure_problems  # noqa: E402
from scripts.verify import load_profile  # noqa: E402


class ProfileSelectionTest(unittest.TestCase):
    def static_site_repo(self, root: Path) -> None:
        """fain-подобный сайт: package.json без зависимостей, сборка на node."""
        (root / "package.json").write_text(json.dumps({
            "name": "harness-fain",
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
                "<a href=\"/harness-fain/assets/app.js\">app</a>"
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


if __name__ == "__main__":
    unittest.main()
