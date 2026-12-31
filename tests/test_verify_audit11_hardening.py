"""Verify audit11: redirect-auth, JSON bounds, non-UTF-8 checks (free files)."""
from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts import meta_review  # noqa: E402
from scripts import profiles  # noqa: E402
from scripts import reviewer_app_identity as identity  # noqa: E402
from scripts import verify  # noqa: E402

HEAD_SHA = "a" * 40
REPO = "free-autonomy-harness/fah-work"


class _ServerThread:
    """Локальный HTTP-сервер для проверки redirect-поведения."""

    def __init__(self, handler):
        self.server = HTTPServer(("127.0.0.1", 0), handler)
        self.thread = threading.Thread(
            target=self.server.serve_forever, daemon=True
        )
        self.thread.start()

    @property
    def url(self) -> str:
        host, port = self.server.server_address
        return f"http://{host}:{port}"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def _redirector(target_url: str):
    class Handler(BaseHTTPRequestHandler):
        def _redirect(self):
            self.send_response(302)
            self.send_header("Location", target_url)
            self.send_header("Content-Length", "0")
            self.end_headers()

        do_GET = _redirect
        do_POST = _redirect

        def log_message(self, *args):
            pass

    return Handler


def _collector(seen: list):
    class Handler(BaseHTTPRequestHandler):
        def _ok(self):
            seen.append(self.headers.get("Authorization"))
            body = b"{}"
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        do_GET = _ok
        do_POST = _ok

        def log_message(self, *args):
            pass

    return Handler


class _Body:
    def __init__(self, data: bytes) -> None:
        self.data = data
        self.seen_read_sizes: list[int] = []

    def read(self, size: int = -1) -> bytes:
        self.seen_read_sizes.append(size)
        if size is None or size < 0:
            return self.data
        return self.data[:size]

    def __enter__(self) -> "_Body":
        return self

    def __exit__(self, *exc: object) -> None:
        return None


class CrossOriginRedirectAuthTest(unittest.TestCase):
    """Bearer-токен не уходит на другой origin при 302."""

    def _cross_origin(self, opener_fn, *, method: str = "GET") -> list:
        seen: list = []
        collector = _ServerThread(_collector(seen))
        redirector = _ServerThread(_redirector(f"{collector.url}/target"))
        try:
            req = urllib.request.Request(
                f"{redirector.url}/start",
                data=b"{}" if method == "POST" else None,
                headers={"Authorization": "Bearer SECRET-TOKEN"},
                method=method,
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                with opener_fn(req, timeout=5) as resp:
                    resp.read()
            ctx.exception.close()
        finally:
            redirector.close()
            collector.close()
        return seen

    def test_meta_review_github_urlopen_does_not_leak_auth(self) -> None:
        seen = self._cross_origin(meta_review._urlopen)
        self.assertEqual(seen, [])

    def test_meta_review_nvidia_urlopen_does_not_leak_auth(self) -> None:
        seen = self._cross_origin(meta_review._urlopen, method="POST")
        self.assertEqual(seen, [])

    def test_verify_urlopen_does_not_leak_auth(self) -> None:
        seen = self._cross_origin(verify._urlopen)
        self.assertEqual(seen, [])

    def test_reviewer_identity_default_opener_does_not_leak_jwt(self) -> None:
        seen: list = []
        collector = _ServerThread(_collector(seen))
        redirector = _ServerThread(_redirector(f"{collector.url}/app"))
        try:
            with mock.patch.object(identity, "APP_URL", f"{redirector.url}/app"):
                ok = identity.verify_app_id("42", "jwt-SECRET")
        finally:
            redirector.close()
            collector.close()
        self.assertFalse(ok)
        self.assertEqual(seen, [])


class MetaReviewJsonBoundsTest(unittest.TestCase):
    """GitHub/SSE/verdict JSON: huge-int/RecursionError → ReviewError."""

    def _payloads(self) -> tuple[bytes, bytes]:
        return (
            b'{"n": ' + b"9" * 5000 + b"}",
            b"[" * 100000 + b"]" * 100000,
        )

    def test_github_request_huge_and_deep_json_are_review_error(self) -> None:
        for body in self._payloads():
            with self.subTest(body=body[:16]):
                with mock.patch(
                    "urllib.request.urlopen", return_value=_Body(body)
                ):
                    with self.assertRaises(meta_review.ReviewError):
                        meta_review.GitHub("tok").get("/x")

    def test_github_allow_invalid_json_returns_none_on_bad_json_shape(self) -> None:
        # 2xx check-run уже создан: огромное число/глубина в теле не должны
        # падать исключением (иначе main создаст второй failure check-run).
        for body in self._payloads():
            with self.subTest(body=body[:16]):
                with mock.patch(
                    "urllib.request.urlopen", return_value=_Body(body)
                ):
                    result = meta_review.GitHub("tok").request(
                        "POST", "/x", {}, allow_invalid_json=True
                    )
                self.assertIsNone(result)

    def test_parse_verdict_huge_and_deep_json_are_review_error(self) -> None:
        for content in (
            '{"verdict": "approve", "reasons": ["ok"], "n": '
            + "9" * 5000
            + "}",
            '{"verdict": "approve", "reasons": ['
            + "[" * 100000
            + "]" * 100000
            + "]}",
        ):
            with self.subTest(content=content[:16]):
                with self.assertRaises(meta_review.ReviewError):
                    meta_review.parse_verdict(content)

    def test_sse_event_huge_and_deep_payload_are_review_error(self) -> None:
        for payload in self._payloads():
            with self.subTest(payload=payload[:16]):
                lines = [b"data: " + payload + b"\n", b"\n"]

                class Resp:
                    def __init__(self) -> None:
                        self.lines = list(lines)

                    def readline(self) -> bytes:
                        return self.lines.pop(0) if self.lines else b""

                with self.assertRaises(meta_review.ReviewError):
                    list(meta_review._iter_sse_events(Resp()))

    def test_sse_error_code_unicode_digits_and_huge_string_are_review_error(
        self,
    ) -> None:
        for code in ("²", "9" * 5000):
            with self.subTest(code=code[:8]):
                event = json.dumps(
                    {"error": {"code": code, "message": "boom"}}
                ).encode()
                lines = [b"data: " + event + b"\n", b"\n"]

                class Resp:
                    def __init__(self) -> None:
                        self.lines = list(lines)

                    def readline(self) -> bytes:
                        return self.lines.pop(0) if self.lines else b""

                with self.assertRaises(meta_review.ReviewError) as ctx:
                    list(meta_review._stream_completion(Resp(), deadline=1e18))
                self.assertNotIsInstance(
                    ctx.exception, meta_review.NvidiaHTTPError
                )

    def test_parse_verdict_replaces_lone_surrogate_and_artifact_writes(self) -> None:
        verdict, reasons = meta_review.parse_verdict(
            '{"verdict": "approve", "reasons": ["ok \\ud800"]}'
        )
        self.assertEqual(verdict, "approve")
        self.assertTrue(all(0xD800 > ord(ch) or ord(ch) > 0xDFFF
                            for reason in reasons for ch in reason))
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "result.json"
            meta_review._write_result(str(out), {"reasons": reasons})
            data = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual(data["reasons"], reasons)

    def test_details_url_huge_run_id_is_false_not_value_error(self) -> None:
        url = (
            "https://github.com/free-autonomy-harness/fah-verify/actions/runs/"
            + "9" * 5000
        )
        self.assertFalse(
            meta_review.details_url_matches(
                url, "free-autonomy-harness/fah-verify"
            )
        )

    def test_extract_issue_ref_huge_digits_are_review_error_or_ignored(
        self,
    ) -> None:
        for body in (REPO + "#" + "9" * 5000, "https://github.com/"
                     + REPO + "/issues/" + "9" * 5000):
            with self.subTest(body=body[:24]):
                with self.assertRaises(meta_review.ReviewError):
                    meta_review.extract_issue_ref(
                        {"head": {"ref": "misc"}, "body": body}, REPO
                    )
        ref = meta_review.extract_issue_ref(
            {"head": {"ref": "misc"}, "body": "Closes #" + "9" * 5000},
            REPO,
        )
        self.assertIsNone(ref)


class VerifyJsonAndRedirectTest(unittest.TestCase):
    def test_read_json_huge_deep_non_utf8_symlink_are_runtime_error(self) -> None:
        payloads = (
            b'{"n": ' + b"9" * 5000 + b"}",
            b"[" * 100000 + b"]" * 100000,
            b"\xff\xfe",
        )
        for raw in payloads:
            with self.subTest(raw=raw[:12]), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "x.json"
                path.write_bytes(raw)
                with self.assertRaises(RuntimeError):
                    verify._read_json(path)
        with tempfile.TemporaryDirectory() as tmp:
            real = Path(tmp) / "real.json"
            real.write_text('{"ok": true}', encoding="utf-8")
            link = Path(tmp) / "link.json"
            link.symlink_to(real)
            with self.assertRaises(RuntimeError):
                verify._read_json(link)

    def test_read_json_oversized_is_runtime_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "big.json"
            path.write_bytes(
                b" " * (verify._MAX_JSON_FILE_BYTES + 1) + b"{}"
            )
            with self.assertRaisesRegex(RuntimeError, "exceeds"):
                verify._read_json(path)

    def test_post_status_with_hostile_report_still_posts_failure(self) -> None:
        for raw in (
            b'{"ok": true, "n": ' + b"9" * 5000 + b"}",
            b"[" * 100000 + b"]" * 100000,
            b"\xff\xfe",
        ):
            with self.subTest(raw=raw[:12]), tempfile.TemporaryDirectory() as tmp:
                report = Path(tmp) / "verify-report.json"
                report.write_bytes(raw)
                captured: dict = {}

                class Response:
                    def __enter__(self):
                        return self

                    def __exit__(self, *args):
                        return None

                    def read(self) -> bytes:
                        return b"{}"

                def fake_urlopen(req, timeout=0):
                    captured["url"] = req.full_url
                    captured["payload"] = json.loads(req.data)
                    return Response()

                with mock.patch("urllib.request.urlopen", fake_urlopen):
                    verify.post_verify_status(
                        report_path=report,
                        token="tok",
                        fallback_head_sha=HEAD_SHA,
                        fallback_target_repo=REPO,
                        checks_result="success",
                    )
                self.assertEqual(captured["payload"]["state"], "failure")
                self.assertIn(HEAD_SHA, captured["url"])

    def test_pull_request_head_deep_json_is_runtime_error(self) -> None:
        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return None

            def read(self, size: int = -1) -> bytes:
                return b"[" * 100000 + b"]" * 100000

        with mock.patch("urllib.request.urlopen", lambda req, timeout=0: Response()):
            with self.assertRaisesRegex(RuntimeError, "invalid JSON"):
                verify.pull_request_head(REPO, "12", "tok")

    def test_pull_request_head_oversized_response_is_runtime_error(self) -> None:
        limit = verify._MAX_RESPONSE_BYTES

        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return None

            def read(self, size: int = -1) -> bytes:
                if size is None or size < 0:
                    return b" " * (limit + 10)
                return b" " * min(size, limit + 10)

        with mock.patch("urllib.request.urlopen", lambda req, timeout=0: Response()):
            with self.assertRaisesRegex(RuntimeError, "exceeds"):
                verify.pull_request_head(REPO, "12", "tok")

    def test_set_status_oversized_response_is_runtime_error(self) -> None:
        limit = verify._MAX_RESPONSE_BYTES

        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return None

            def read(self, size: int = -1) -> bytes:
                return b"x" * (limit + 1)

        with mock.patch("urllib.request.urlopen", lambda req, timeout=0: Response()):
            with self.assertRaisesRegex(RuntimeError, "exceeds"):
                verify.set_status("tok", REPO, HEAD_SHA, "success", "ok", None)

    def test_run_check_non_utf8_output_does_not_crash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "HOME": tmp,
            }
            ok, detail = verify.run_check(
                'printf "\\377\\376"', cwd=Path(tmp), env=env, timeout=30
            )
            self.assertTrue(ok)
            self.assertEqual(detail, "")
            ok, detail = verify.run_check(
                'printf "\\377\\376" >&2; exit 3',
                cwd=Path(tmp),
                env=env,
                timeout=30,
            )
            self.assertFalse(ok)
            self.assertIn("\ufffd", detail)


class ProfilesPackageJsonBoundsTest(unittest.TestCase):
    def test_huge_deep_and_non_object_deps_fail_closed(self) -> None:
        for raw in (
            '{"dependencies": "oops"}',
            '{"devDependencies": ["vite"]}',
            '{"n": ' + "9" * 5000 + "}",
            "[" * 100000 + "]" * 100000,
        ):
            with self.subTest(raw=raw[:20]), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root / "package.json").write_text(raw, encoding="utf-8")
                with self.assertRaises(RuntimeError):
                    profiles.detect_mode(root)


if __name__ == "__main__":
    unittest.main()
