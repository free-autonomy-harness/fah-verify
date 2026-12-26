"""Контракт scripts/post_verify_status.py: last-resort external/verify failure.

Скрипт самодостаточен (stdlib-only) и вызывается fallback-шагами workflow:
он никогда не ставит success, а координаты читает из файла или argv.
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts import post_verify_status  # noqa: E402

SHA = "b" * 40


class ReadHeadShaTest(unittest.TestCase):
    def test_reads_exact_sha(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "head-sha"
            path.write_text(f"{SHA}\n")
            self.assertEqual(post_verify_status.read_head_sha(str(path)), SHA)

    def test_rejects_non_sha(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "head-sha"
            path.write_text("not-a-sha\n")
            with self.assertRaisesRegex(RuntimeError, "40-hex"):
                post_verify_status.read_head_sha(str(path))

    def test_missing_file_raises(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(OSError):
                post_verify_status.read_head_sha(str(Path(tmp) / "absent"))


if __name__ == "__main__":
    unittest.main()
