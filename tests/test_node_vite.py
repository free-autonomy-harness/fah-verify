from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts.node_vite import discover_checks, live_browser_check  # noqa: E402


class NodeViteProfileTest(unittest.TestCase):
    def package(self, root: Path) -> None:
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

    def test_auto_detects_reusable_profile(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.package(root)
            checks = discover_checks(root, "owner/harness-sandbox")
            names = [check["name"] for check in checks]
            self.assertEqual(names, [
                "node-npm-ci", "node-typecheck", "node-unit-tests",
                "node-production-build", "node-playwright-install", "node-production-browser",
            ])
            self.assertIn("/harness-sandbox/", checks[-1]["run"])
            self.assertIn("node_vite_smoke.cjs", checks[-1]["run"])

    def test_non_vite_package_is_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "package.json").write_text(json.dumps({"scripts": {"build": "tsc"}}))
            self.assertEqual(discover_checks(root, "owner/library"), [])

    def test_incomplete_profile_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.package(root)
            (root / "package-lock.json").unlink()
            with self.assertRaisesRegex(RuntimeError, "package-lock"):
                discover_checks(root, "owner/app")

    def test_blank_test_script_fails_closed(self) -> None:
        # Строка из пробелов проходила truthy-проверку и давала `npm run test`
        # → sh -c "   " с exit 0. Проверка как у typecheck/build: strip().
        cases = (
            # test:coverage из пробелов, test отсутствует.
            {"test:coverage": "   "},
            # test:coverage отсутствует, test из пробелов.
            {"test:coverage": None, "test": "   "},
            # оба из пробелов.
            {"test:coverage": "  ", "test": "   "},
        )
        for scripts_patch in cases:
            with self.subTest(patch=scripts_patch), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                self.package(root)
                data = json.loads((root / "package.json").read_text())
                for key, value in scripts_patch.items():
                    if value is None:
                        data["scripts"].pop(key, None)
                    else:
                        data["scripts"][key] = value
                (root / "package.json").write_text(json.dumps(data))
                with self.assertRaisesRegex(RuntimeError, "test:coverage or test"):
                    discover_checks(root, "owner/app")

    def test_non_blank_test_script_is_selected(self) -> None:
        # test:coverage из пробелов не выбирается; берётся непустой test.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.package(root)
            data = json.loads((root / "package.json").read_text())
            data["scripts"]["test:coverage"] = "   "
            data["scripts"]["test"] = "node --test"
            (root / "package.json").write_text(json.dumps(data))
            checks = discover_checks(root, "owner/app")
            unit = next(c for c in checks if c["name"] == "node-unit-tests")
            self.assertEqual(unit["run"], "npm run test")

    def test_playwright_is_required(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.package(root)
            data = json.loads((root / "package.json").read_text())
            del data["devDependencies"]["@playwright/test"]
            (root / "package.json").write_text(json.dumps(data))
            with self.assertRaisesRegex(RuntimeError, "@playwright/test"):
                discover_checks(root, "owner/app")

    def test_live_browser_check_uses_explicit_url(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            check = live_browser_check(Path(tmp), "owner/app", "https://owner.github.io/app/")
            self.assertEqual(check["name"], "node-live-browser")
            self.assertIn("--live-url https://owner.github.io/app/", check["run"])
            with self.assertRaises(RuntimeError):
                live_browser_check(Path(tmp), "owner/app", "file:///etc/passwd")

    def test_static_html_fixture_rejects_source_only(self) -> None:
        script = ROOT / "scripts" / "node_vite_smoke.cjs"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            broken = root / "broken.html"
            broken.write_text('<div id="root">Loading AI Chat…</div><script src="/src/main.tsx"></script>')
            proc = subprocess.run(
                ["node", str(script), "--html-file", str(broken)],
                text=True, capture_output=True,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("source-only", proc.stderr)

            valid = root / "valid.html"
            valid.write_text('<script type="module" src="/harness-sandbox/assets/index.js"></script>')
            proc = subprocess.run(
                ["node", str(script), "--html-file", str(valid)],
                text=True, capture_output=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)


if __name__ == "__main__":
    unittest.main()
