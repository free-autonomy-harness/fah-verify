"""Audit12: bounded HTTP/SSE reads, O_NOFOLLOW writes, int bounds, and harness2 redaction."""
from __future__ import annotations

import io
import os
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts import harness2_review  # noqa: E402
from scripts import meta_review  # noqa: E402


class _FakeBody:
    def __init__(self, data: bytes) -> None:
        self.data = data
        self.seen_sizes: list[int] = []

    def read(self, size: int = -1) -> bytes:
        self.seen_sizes.append(size)
        if size is None or size < 0:
            return self.data
        return self.data[:size]

    def __enter__(self) -> "_FakeBody":
        return self

    def __exit__(self, *exc: object) -> None:
        return None


class _LineStream:
    def __init__(self, lines: list[bytes]) -> None:
        self._lines = list(lines)
        self._idx = 0

    def readline(self, size: int = -1) -> bytes:
        if self._idx >= len(self._lines):
            return b""
        line = self._lines[self._idx]
        self._idx += 1
        if size is not None and size >= 0:
            return line[:size]
        return line


class MetaReviewHttpBoundsTest(unittest.TestCase):
    """GitHub & NVIDIA HTTP/SSE responses are strictly bounded."""

    def test_github_response_exceeding_cap_raises_review_error(self) -> None:
        with mock.patch.object(meta_review, "GITHUB_RESPONSE_MAX_BYTES", 32):
            body = _FakeBody(b"x" * 33)
            with mock.patch("urllib.request.urlopen", return_value=body):
                with self.assertRaises(meta_review.ReviewError):
                    meta_review.GitHub("tok").get("/repos/o/r")
            self.assertEqual(body.seen_sizes, [33])

    def test_github_http_error_body_is_bounded(self) -> None:
        err = urllib.error.HTTPError(
            "https://api.github.com/x",
            500,
            "err",
            {},
            io.BytesIO(b"A" * 200),
        )
        with mock.patch.object(meta_review, "ERROR_BODY_MAX_BYTES", 64):
            with mock.patch("urllib.request.urlopen", side_effect=err):
                with self.assertRaises(meta_review.GitHubError) as ctx:
                    meta_review.GitHub("tok").get("/x")
        self.assertEqual(len(ctx.exception.body), 64)

    def test_nvidia_http_error_body_is_bounded(self) -> None:
        err = urllib.error.HTTPError(
            "https://integrate.api.nvidia.com/v1/chat/completions",
            502,
            "bad gateway",
            {},
            io.BytesIO(b"B" * 200),
        )
        with mock.patch.object(meta_review, "ERROR_BODY_MAX_BYTES", 64):
            with mock.patch("urllib.request.urlopen", side_effect=err):
                with self.assertRaises(meta_review.NvidiaHTTPError) as ctx:
                    meta_review.call_nvidia(
                        "nvapi-secret", prompt="prompt", model="model", timeout=5
                    )
        self.assertEqual(len(ctx.exception.body), 64)


class MetaReviewSseBoundsTest(unittest.TestCase):
    """SSE line, event, non-SSE, and accumulated content bounds."""

    def test_sse_oversized_line_raises_review_error(self) -> None:
        stream = _LineStream([b'data: {"k": "' + b"a" * 100 + b'"}\n\n'])
        with mock.patch.object(meta_review, "SSE_MAX_LINE_BYTES", 32):
            with self.assertRaisesRegex(meta_review.ReviewError, r"line exceeds 32 bytes"):
                list(meta_review._iter_sse_events(stream))

    def test_sse_oversized_event_payload_raises_review_error(self) -> None:
        stream = _LineStream(
            [
                b'data: {"a":\n',
                b'data: "' + b"b" * 25 + b'"}\n',
                b"\n",
            ]
        )
        with mock.patch.object(meta_review, "SSE_MAX_EVENT_BYTES", 30):
            with self.assertRaisesRegex(
                meta_review.ReviewError, r"event payload exceeds 30 bytes"
            ):
                list(meta_review._iter_sse_events(stream))

    def test_non_sse_oversized_payload_raises_review_error(self) -> None:
        stream = _LineStream([b'{"a": "' + b"x" * 40 + b'"}\n'])
        with mock.patch.object(meta_review, "SSE_MAX_EVENT_BYTES", 30):
            with self.assertRaisesRegex(
                meta_review.ReviewError, r"non-SSE response exceeds 30 bytes"
            ):
                list(meta_review._iter_sse_events(stream))

    def test_stream_completion_oversized_content_raises_review_error(self) -> None:
        chunk1 = (
            b'data: {"choices":[{"delta":{"content":"'
            + b"x" * 25
            + b'"},"finish_reason":null}]}\n'
        )
        chunk2 = (
            b'data: {"choices":[{"delta":{"content":"'
            + b"y" * 25
            + b'"},"finish_reason":"stop"}]}\n'
        )
        stream = _LineStream([chunk1, b"\n", chunk2, b"\n", b"data: [DONE]\n"])
        with mock.patch.object(meta_review, "SSE_MAX_CONTENT_CHARS", 30):
            with self.assertRaisesRegex(
                meta_review.ReviewError, r"response exceeds 30 chars"
            ):
                meta_review._stream_completion(stream, deadline=1e12, clock=lambda: 0.0)


class MetaReviewFileSafetyTest(unittest.TestCase):
    """_write_output and _write_result refuse symlinks and FIFOs."""

    def test_write_result_refuses_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            real_target = Path(tmp) / "real.json"
            real_target.write_text("original", encoding="utf-8")
            link = Path(tmp) / "out.json"
            link.symlink_to(real_target)
            with self.assertRaises(OSError):
                meta_review._write_result(str(link), {"ok": True})
            self.assertEqual(real_target.read_text(encoding="utf-8"), "original")

    def test_write_output_refuses_symlink_and_fifo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            real_target = Path(tmp) / "real.out"
            real_target.write_text("original\n", encoding="utf-8")
            link = Path(tmp) / "gh_output"
            link.symlink_to(real_target)
            with mock.patch.dict(os.environ, {"GITHUB_OUTPUT": str(link)}):
                meta_review._write_output("verdict", "approve")
            self.assertEqual(real_target.read_text(encoding="utf-8"), "original\n")

            fifo = Path(tmp) / "gh_fifo"
            os.mkfifo(fifo)
            with mock.patch.dict(os.environ, {"GITHUB_OUTPUT": str(fifo)}):
                meta_review._write_output("verdict", "approve")


class MetaReviewIntBoundsTest(unittest.TestCase):
    """Huge/Unicode digit strings do not raise raw ValueError."""

    def test_parse_policy_audit_blocks_huge_and_unicode_pr(self) -> None:
        lines = [
            "  chan1:",
            "    repository: o/r",
            "    head_ref: main",
            "    pr: " + "9" * 5000,
            "  chan2:",
            "    repository: o/r",
            "    head_ref: main",
            "    pr: \u00b2\u00b3",
        ]
        blocks = meta_review.parse_policy_audit_blocks(lines)
        self.assertEqual([b.pr for b in blocks], [0, 0])

    def test_extract_issue_ref_huge_or_unicode_branch_raises_review_error(self) -> None:
        for ref in ("harness/issue-" + "9" * 5000, "harness/issue-\u0662"):
            with self.subTest(ref=ref[:32]):
                with self.assertRaises(meta_review.ReviewError):
                    meta_review.extract_issue_ref(
                        {"head": {"ref": ref}, "body": ""},
                        repo="free-autonomy-harness/fah-verify",
                    )


class Harness2HardeningTest(unittest.TestCase):
    """_dead_candidate redacts secrets; assembler prompt fails closed."""

    def test_dead_candidate_redacts_secrets(self) -> None:
        exc = RuntimeError(
            "failed with Authorization: Bearer SECRET_TOKEN_1234567890 "
            "and nvapi-ABCDEFGHIJKLMNOPQRSTUVWXYZ123456"
        )
        record = harness2_review._dead_candidate("strict", exc)
        reason = record["reasons"][0]
        self.assertNotIn("SECRET_TOKEN_1234567890", reason)
        self.assertNotIn("nvapi-ABCDEFGHIJKLMNOPQRSTUVWXYZ123456", reason)
        self.assertIn("[REDACTED]", reason)

    def test_validate_plan_fails_closed_on_missing_or_symlink_assembler_prompt(self) -> None:
        plan = {
            "merge_policy": "synthesis",
            "strategies": ["strict"],
            "candidates": 1,
            "candidate_streams": [1],
            "assembler_stream": 1,
        }
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "missing_assembler.md"
            with mock.patch.object(harness2_review, "ASSEMBLER_PROMPT_PATH", missing):
                with self.assertRaises(harness2_review.Harness2Error):
                    harness2_review.validate_plan(plan)
                with self.assertRaises(OSError):
                    harness2_review.build_assembler_prompt("base", [])

            real_file = Path(tmp) / "real.md"
            real_file.write_text("{{CANDIDATES}}", encoding="utf-8")
            sym = Path(tmp) / "sym_assembler.md"
            sym.symlink_to(real_file)
            with mock.patch.object(harness2_review, "ASSEMBLER_PROMPT_PATH", sym):
                with self.assertRaises(harness2_review.Harness2Error):
                    harness2_review.validate_plan(plan)

    def test_unavailable_assembler_does_not_duplicate_first_reason(self) -> None:
        harness2 = {
            "merge_policy": "synthesis",
            "strategies": ["strict"],
            "candidates": 2,
            "min_candidates": 1,
            "candidate_streams": [1],
            "assembler_stream": 1,
            "fallback_policy": "consensus_or_reject",
            "assembler_reserve_seconds": 0,
        }

        def fake_run_for(chain, attempts_list, streams):
            def _call(prompt):
                if "Кандидат 1" in prompt:
                    return {
                        "verdict": "unavailable",
                        "reasons": ["assembler down"],
                        "model": "m-asm",
                        "stream": 1,
                    }
                return {
                    "verdict": "approve",
                    "reasons": ["looks good"],
                    "model": "m-cand",
                    "stream": 1,
                }

            return _call

        cfg = mock.Mock(budget_seconds=600)
        with mock.patch.object(
            harness2_review.review_streams, "load_streams", return_value=(object(),)
        ), mock.patch.object(
            harness2_review, "load_strategy_suffix", return_value="suffix"
        ), mock.patch.object(
            harness2_review, "_stream_chain", return_value=[(1, "m")]
        ):
            outcome = harness2_review.run_harness2_review(
                harness2=harness2,
                base_prompt="base",
                run_for=fake_run_for,
                cfg=cfg,
                review_started=0.0,
                clock_fn=lambda: 1.0,
                attempts=[],
            )
        self.assertEqual(outcome["verdict"], "approve")
        self.assertEqual(outcome["reasons"].count("looks good"), 1)


if __name__ == "__main__":
    unittest.main()
