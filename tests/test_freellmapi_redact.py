"""Редакция логов FreeLLMAPI: значения секретов не переживают редакцию."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "freellmapi_redact.py"


class FreeLLMAPIRedactTest(unittest.TestCase):
    SECRETS = (
        "admin-password-value",
        "provider-key-value",
        "router-upstream-value",
        "encryption-key-value",
    )

    def _run(self, base: Path, env_file: Path, payload: bytes, env: dict) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(SCRIPT), str(base), str(env_file)],
            input=payload,
            env=env,
            capture_output=True,
        )

    def test_redacts_env_config_and_env_file_values(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "router"
            base.mkdir()
            (base / "config.json").write_text(
                json.dumps(
                    {
                        "admin": {"password": "admin-password-value"},
                        "keys": [{"key": "router-upstream-value"}],
                    }
                ),
                encoding="utf-8",
            )
            env_file = Path(tmp) / "router.env"
            env_file.write_text(
                "ENCRYPTION_KEY=encryption-key-value\n", encoding="utf-8"
            )
            env = {**os.environ, "SOME_API_KEY_1": "provider-key-value"}
            payload = (
                b"admin-password-value provider-key-value "
                b"router-upstream-value encryption-key-value keep-me"
            )
            proc = self._run(base, env_file, payload, env)

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stderr, b"")
        self.assertIn(b"keep-me", proc.stdout)
        self.assertIn(b"[REDACTED]", proc.stdout)
        for secret in self.SECRETS:
            self.assertNotIn(secret.encode(), proc.stdout)

    def test_missing_files_pass_input_through(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc = self._run(
                Path(tmp) / "absent",
                Path(tmp) / "absent.env",
                b"payload",
                {**os.environ},
            )
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, b"payload")


class FreeLLMAPIRedactScanTest(unittest.TestCase):
    """Пост-скан артефакта (--scan): fail-closed, значения не печатаются."""

    SECRET = "provider-key-value"
    UNIFIED = "freellmapi-%s" % ("a" * 48)

    def _scan(
        self,
        artifact: Path,
        base: Path,
        env_file: Path,
        env: dict,
    ) -> subprocess.CompletedProcess:
        return subprocess.run(
            [
                sys.executable,
                str(SCRIPT),
                "--scan",
                str(artifact),
                str(base),
                str(env_file),
            ],
            env=env,
            capture_output=True,
        )

    def _fixture(self, tmp: Path) -> tuple[Path, Path, dict]:
        base = tmp / "router"
        base.mkdir()
        (base / "config.json").write_text(
            json.dumps(
                {
                    "admin": {"password": "admin-password-value"},
                    "keys": [{"key": "router-upstream-value"}],
                }
            ),
            encoding="utf-8",
        )
        env_file = tmp / "router.env"
        env_file.write_text(
            "ENCRYPTION_KEY=encryption-key-value\n", encoding="utf-8"
        )
        env = {**os.environ, "SOME_API_KEY_1": self.SECRET}
        return base, env_file, env

    def test_clean_artifact_exits_zero(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base, env_file, env = self._fixture(Path(tmp))
            out_dir = Path(tmp) / "out"
            out_dir.mkdir()
            log = out_dir / "freellmapi.log"
            log.write_text("router log: [REDACTED] keep-me", encoding="utf-8")
            proc = self._scan(out_dir, base, env_file, env)

            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn(b"keep-me", log.read_bytes())
            report = json.loads(
                (out_dir / "freellmapi-scan.json").read_text(encoding="utf-8")
            )
            self.assertEqual(report["hits"], [])
            # Значения секретов не печатаются ни в stdout, ни в stderr.
            for value in (self.SECRET, "admin-password-value",
                          "router-upstream-value", "encryption-key-value"):
                self.assertNotIn(
                    value.encode(), proc.stdout + proc.stderr
                )

    def test_leaked_secret_exits_one_without_printing_value(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base, env_file, env = self._fixture(Path(tmp))
            out_dir = Path(tmp) / "out"
            out_dir.mkdir()
            log = out_dir / "freellmapi.log"
            log.write_text("leak: %s keep-me" % self.SECRET, encoding="utf-8")
            proc = self._scan(out_dir, base, env_file, env)

            self.assertEqual(proc.returncode, 1)
            # Имя источника печатается, значение -- никогда.
            output = proc.stdout + proc.stderr
            self.assertIn(b"SOME_API_KEY_1", output)
            self.assertNotIn(self.SECRET.encode(), output)
            # Артефакт перезаписан редакцией, прочий текст не тронут.
            after = log.read_bytes()
            self.assertNotIn(self.SECRET.encode(), after)
            self.assertIn(b"[REDACTED]", after)
            self.assertIn(b"keep-me", after)
            report = json.loads(
                (out_dir / "freellmapi-scan.json").read_text(encoding="utf-8")
            )
            self.assertEqual(report["hits"], ["SOME_API_KEY_1"])

    def test_unified_key_pattern_detected_and_redacted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base, env_file, env = self._fixture(Path(tmp))
            out_dir = Path(tmp) / "out"
            out_dir.mkdir()
            log = out_dir / "freellmapi.log"
            log.write_text("key: %s end" % self.UNIFIED, encoding="utf-8")
            proc = self._scan(out_dir, base, env_file, env)

            self.assertEqual(proc.returncode, 1)
            self.assertIn(b"unified_key_pattern", proc.stdout + proc.stderr)
            after = log.read_bytes()
            self.assertNotIn(self.UNIFIED.encode(), after)
            self.assertIn(b"[REDACTED]", after)

    def test_scan_covers_every_file_in_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base, env_file, env = self._fixture(Path(tmp))
            out_dir = Path(tmp) / "out"
            out_dir.mkdir()
            (out_dir / "freellmapi.log").write_text("clean", encoding="utf-8")
            other = out_dir / "meta-review-result.json"
            other.write_text(
                '{"reasons": ["leak: %s"]}' % self.SECRET, encoding="utf-8"
            )
            proc = self._scan(out_dir, base, env_file, env)

            self.assertEqual(proc.returncode, 1)
            after = other.read_bytes()
            self.assertNotIn(self.SECRET.encode(), after)
            self.assertIn(b"[REDACTED]", after)
            report = json.loads(
                (out_dir / "freellmapi-scan.json").read_text(encoding="utf-8")
            )
            self.assertEqual(report["hits"], ["SOME_API_KEY_1"])

    def test_missing_artifact_is_clean(self) -> None:
        # Нет артефакта -- не находка: шаг Stop обязан проходить и без
        # лога (роутер мог не стартовать); fail-closed -- про находки.
        with tempfile.TemporaryDirectory() as tmp:
            base, env_file, env = self._fixture(Path(tmp))
            proc = self._scan(Path(tmp) / "absent", base, env_file, env)
        self.assertEqual(proc.returncode, 0)


if __name__ == "__main__":
    unittest.main()
