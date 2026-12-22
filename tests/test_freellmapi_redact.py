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


if __name__ == "__main__":
    unittest.main()
