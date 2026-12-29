"""Регрессия checks.yml: no-client-secrets ловит скобочную/optional формы.

Аудит verify-audit6 P3: regex `(import\\.meta\\.env|process\\.env)\\.[A-Z_]*
(KEY|TOKEN|SECRET)` не ловил `process.env["STRIPE_SECRET_KEY"]` и
`process.env?.AUTH_TOKEN` → grep rc1 → чек проходил (fail-open). Тест
выполняет реальный shell-блок проверки из checks.yml на временном файле.
"""
from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
CHECKS = ROOT / "checks.yml"


def _check_run(target: str, name: str = "no-client-secrets") -> str:
    doc = yaml.safe_load(CHECKS.read_text(encoding="utf-8")) or {}
    for check in (doc.get("targets") or {}).get(target) or []:
        if check.get("name") == name:
            return str(check.get("run") or "")
    raise AssertionError(f"checks.yml: target {target!r} has no {name!r}")


class NoClientSecretsCheckTest(unittest.TestCase):
    def _run(self, target: str, files: dict[str, str]) -> subprocess.CompletedProcess:
        run = _check_run(target)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "README.md").write_text("x\n", encoding="utf-8")
            for name, content in files.items():
                (root / name).write_text(content, encoding="utf-8")
            return subprocess.run(
                ["bash", "-c", run],
                cwd=root,
                text=True,
                capture_output=True,
            )

    def test_targets_declare_the_check(self) -> None:
        for target in ("sandbox", "console"):
            with self.subTest(target=target):
                self.assertTrue(_check_run(target).strip())

    def test_bracket_and_optional_chaining_forms_are_caught(self) -> None:
        bodies = {
            "bracket-double.js": 'const k = process.env["STRIPE_SECRET_KEY"];\n',
            "bracket-single.ts": "const k = process.env['STRIPE_SECRET_KEY'];\n",
            "optional.ts": "const k = process.env?.AUTH_TOKEN;\n",
            "optional-bracket.ts": 'const k = process.env?.["AUTH_TOKEN"];\n',
            "dot.ts": "const k = process.env.AUTH_TOKEN;\n",
            "vite-dot.js": "const k = import.meta.env.VITE_SECRET;\n",
            "vite-bracket.js": 'const k = import.meta.env["VITE_API_TOKEN"];\n',
            "import-meta-bracket.js": 'const k = import.meta.env["API_KEY"];\n',
        }
        for target in ("sandbox", "console"):
            for filename, body in bodies.items():
                with self.subTest(target=target, file=filename):
                    proc = self._run(target, {filename: body})
                    self.assertEqual(
                        proc.returncode,
                        1,
                        f"{target}/{filename}: секрет не пойман: "
                        f"{proc.stdout} {proc.stderr}",
                    )
                    self.assertIn("client-side secret reference found", proc.stdout)

    def test_safe_code_still_passes(self) -> None:
        clean = (
            "const mode = process.env.NODE_ENV;\n"
            'const port = process.env["PORT"];\n'
            "const base = process.env?.HOME;\n"
            "const url = import.meta.env.BASE_URL;\n"
            "const viteMode = import.meta.env.MODE;\n"
        )
        for target in ("sandbox", "console"):
            with self.subTest(target=target):
                proc = self._run(target, {"safe.js": clean})
                self.assertEqual(
                    proc.returncode,
                    0,
                    f"{target}: чистый код отражён: {proc.stdout} {proc.stderr}",
                )


if __name__ == "__main__":
    unittest.main()
