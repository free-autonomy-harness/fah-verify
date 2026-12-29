"""Контракт scripts/post_verify_status.py: last-resort external/verify failure.

Скрипт самодостаточен (stdlib-only) и вызывается fallback-шагами workflow:
он никогда не ставит success, а координаты читает из файла или argv.
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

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

    def test_sha_file_at_limit_is_accepted(self) -> None:
        # Граница: файл ровно MAX_STATUS_RESPONSE_BYTES (SHA + пробелы)
        # читается и валидируется как раньше.
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "head-sha"
            padding = post_verify_status.MAX_STATUS_RESPONSE_BYTES - len(SHA)
            path.write_text(SHA + " " * padding, encoding="utf-8")
            self.assertEqual(path.stat().st_size, post_verify_status.MAX_STATUS_RESPONSE_BYTES)
            self.assertEqual(post_verify_status.read_head_sha(str(path)), SHA)

    def test_oversized_sha_file_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "head-sha"
            path.write_bytes(
                (SHA + " " * post_verify_status.MAX_STATUS_RESPONSE_BYTES).encode()
            )
            with self.assertRaisesRegex(RuntimeError, "exceeds"):
                post_verify_status.read_head_sha(str(path))

    def test_invalid_utf8_sha_file_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "head-sha"
            path.write_bytes(b"\xff" * 40)
            with self.assertRaisesRegex(RuntimeError, "40-hex"):
                post_verify_status.read_head_sha(str(path))

    def test_symlink_sha_file_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            real = Path(tmp) / "real"
            real.write_text(SHA)
            link = Path(tmp) / "head-sha"
            try:
                link.symlink_to(real)
            except (OSError, NotImplementedError):
                self.skipTest("symlinks are not supported on this platform")
            with self.assertRaises(OSError):
                post_verify_status.read_head_sha(str(link))

    def test_oversized_status_response_fails_closed(self) -> None:
        class Response:
            def __init__(self) -> None:
                self.requested: list[int] = []

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return None

            def read(self, size: int = -1) -> bytes:
                self.requested.append(size)
                return b"{" + b"x" * post_verify_status.MAX_STATUS_RESPONSE_BYTES

        resp = Response()
        with mock.patch("urllib.request.urlopen", return_value=resp):
            with self.assertRaisesRegex(RuntimeError, "exceeds"):
                post_verify_status.post_failure("tok", "o/r", SHA, "d", "")
        self.assertEqual(
            resp.requested, [post_verify_status.MAX_STATUS_RESPONSE_BYTES + 1]
        )


if __name__ == "__main__":
    unittest.main()
