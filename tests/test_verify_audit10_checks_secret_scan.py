"""Регрессия checks.yml: no-client-secrets покрывает .mjs/.cjs/.mts/.cts и не ходит по symlink.

Аудит verify-audit10:
- `grep -RInE` с `--include='*.js'...'*.html'` не сканировал `.mjs`/`.cjs`/
  `.mts`/`.cts` (Vite config `vite.config.mjs`, ESM `.mjs` в приложении):
  `process.env["STRIPE_SECRET_KEY"]` / `import.meta.env.VITE_SECRET` в таком
  файле → grep rc1 → чек зелёный (fail-open).
- Заглавная `-R` разыменовывает symlink-каталоги: симлинк внутри checkout'а
  на каталог вне репозитория заставлял grep читать внешние файлы и печатать
  их содержимое в лог проверки (`./link/secret.js:1:...`). Строчная `-r`
  symlink-каталоги не обходит (как SECRETS_EXCLUDES-скан в profiles.py).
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


class NoClientSecretsExtensionsAndSymlinkTest(unittest.TestCase):
    def _run(self, target: str, root: Path, *, cwd: Path | None = None) -> subprocess.CompletedProcess:
        run = _check_run(target)
        return subprocess.run(
            ["bash", "-c", run],
            cwd=cwd or root,
            text=True,
            capture_output=True,
        )

    def test_esm_and_cjs_extensions_are_scanned(self) -> None:
        bodies = {
            "vite.config.mjs": 'const k = process.env["STRIPE_SECRET_KEY"];\n',
            "app.mjs": "export const k = import.meta.env.VITE_API_TOKEN;\n",
            "app.cjs": "const k = process.env.AUTH_TOKEN;\n",
            "vite.config.mts": 'const k = import.meta.env["VITE_SECRET"];\n',
            "app.cts": "const k = process.env?.SECRET_TOKEN;\n",
        }
        for target in ("sandbox", "console"):
            for filename, body in bodies.items():
                with self.subTest(target=target, file=filename):
                    with tempfile.TemporaryDirectory() as tmp:
                        root = Path(tmp)
                        (root / "README.md").write_text("x\n", encoding="utf-8")
                        (root / filename).write_text(body, encoding="utf-8")
                        proc = self._run(target, root)
                        self.assertEqual(
                            proc.returncode,
                            1,
                            f"{target}/{filename}: секрет не пойман: "
                            f"{proc.stdout} {proc.stderr}",
                        )
                        self.assertIn("client-side secret reference found", proc.stdout)

    def test_safe_esm_module_still_passes(self) -> None:
        for target in ("sandbox", "console"):
            with self.subTest(target=target):
                with tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    (root / "README.md").write_text("x\n", encoding="utf-8")
                    (root / "safe.mjs").write_text(
                        "export const mode = import.meta.env.MODE;\n"
                        'export const port = process.env["PORT"];\n',
                        encoding="utf-8",
                    )
                    proc = self._run(target, root)
                    self.assertEqual(
                        proc.returncode,
                        0,
                        f"{target}: чистый .mjs отражён: {proc.stdout} {proc.stderr}",
                    )

    def test_symlink_directory_to_outside_secret_is_not_scanned(self) -> None:
        for target in ("sandbox", "console"):
            with self.subTest(target=target):
                with tempfile.TemporaryDirectory() as tmp:
                    base = Path(tmp)
                    root = base / "repo"
                    root.mkdir()
                    (root / "README.md").write_text("x\n", encoding="utf-8")
                    outside = base / "outside"
                    outside.mkdir()
                    (outside / "secret.js").write_text(
                        'const k = process.env["STRIPE_SECRET_KEY"];\n',
                        encoding="utf-8",
                    )
                    link = root / "link"
                    try:
                        link.symlink_to(outside, target_is_directory=True)
                    except (OSError, NotImplementedError):
                        self.skipTest("symlinks are not supported on this platform")
                    proc = self._run(target, root)
                    self.assertEqual(
                        proc.returncode,
                        0,
                        f"{target}: внешний секрет через symlink попал в скан: "
                        f"{proc.stdout} {proc.stderr}",
                    )
                    self.assertNotIn("STRIPE_SECRET_KEY", proc.stdout + proc.stderr)


if __name__ == "__main__":
    unittest.main()
