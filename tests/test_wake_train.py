"""Контракт scripts/wake_train.py: advisory wake merge-train из meta-review.

Wake — уведомление, а не решение: payload producer-complete (repository/pr/
head_sha) валидируется строго (контракт merge_train.producer_complete_payload),
любой сбой/невалидные координаты/404/403/сеть — fail-soft (exit 0, без POST,
без утечки токена). Target-репозиторий — из fah.config.yml repos.manage
(stdlib-срез без PyYAML тоже работает) или override.
"""
from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts import wake_train  # noqa: E402

SHA = "a" * 40
REPO = "free-autonomy-harness/fah-work"
MANAGE = "free-autonomy-harness/fah-manage-settings"
TOKEN = "ghs_FAKEtokenvalue_do_not_leak"


class _Response:
    def __init__(self, status: int = 204, body: bytes = b"") -> None:
        self.status = status
        self._body = body

    def read(self, _limit: int = -1) -> bytes:
        return self._body

    def getcode(self) -> int:
        return self.status

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _Recorder:
    """Fake urlopen: пишет запрос и возвращает заданный ответ/ошибку."""

    def __init__(self, response: _Response | None = None, error: Exception | None = None) -> None:
        self.response = response or _Response()
        self.error = error
        self.calls: list[dict] = []

    def __call__(self, request, timeout=None):
        self.calls.append(
            {
                "url": request.full_url,
                "method": request.get_method(),
                "headers": {k.lower(): v for k, v in request.header_items()},
                "body": json.loads(request.data.decode("utf-8")),
                "timeout": timeout,
            }
        )
        if self.error is not None:
            raise self.error
        return self.response


class ValidationTest(unittest.TestCase):
    def test_build_payload_contract(self) -> None:
        payload = wake_train.build_payload(REPO, "219", SHA)
        self.assertEqual(
            payload, {"repository": REPO, "pr": 219, "head_sha": SHA}
        )
        # pr — именно int (контракт merge_train требует int, не строку).
        self.assertIs(type(payload["pr"]), int)

    def test_invalid_coordinates_are_rejected(self) -> None:
        bad_cases = [
            ("owner", 1, SHA),
            ("owner/../repo", 1, SHA),
            ("free-autonomy-harness/fah work", 1, SHA),
            ("free-autonomy-harness/fah-work\nx=y", 1, SHA),
            ("", 1, SHA),
            (REPO, 0, SHA),
            (REPO, -5, SHA),
            (REPO, "abc", SHA),
            (REPO, "0", SHA),
            (REPO, True, SHA),
            (REPO, "1\nx=y", SHA),
            (REPO, 1, "A" * 40),
            (REPO, 1, SHA.upper()),
            (REPO, 1, SHA[:-1]),
            (REPO, 1, SHA + "0"),
            (REPO, 1, ""),
        ]
        for args in bad_cases:
            with self.subTest(args=args):
                with self.assertRaises(wake_train.WakeError):
                    wake_train.build_payload(*args)


class TargetRepoResolutionTest(unittest.TestCase):
    def test_config_manage_role_via_yaml(self) -> None:
        self.assertEqual(wake_train.resolve_target_repo(), MANAGE)

    def test_config_manage_role_stdlib_fallback(self) -> None:
        # Тот же результат без PyYAML (runner без review-зависимостей).
        self.assertEqual(
            wake_train.resolve_target_repo(prefer_stdlib=True), MANAGE
        )

    def test_override_wins_and_is_validated(self) -> None:
        self.assertEqual(
            wake_train.resolve_target_repo(override="owner/custom-manage"),
            "owner/custom-manage",
        )
        with self.assertRaises(wake_train.WakeError):
            wake_train.resolve_target_repo(override="not-a-repo")
        with self.assertRaises(wake_train.WakeError):
            wake_train.resolve_target_repo(override="owner/../x")

    def test_invalid_config_fails_soft(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "fah.config.yml"
            bad.write_text("owner: free-autonomy-harness\nrepos:\n  work: fah-work\n", encoding="utf-8")
            with self.assertRaises(wake_train.WakeError):
                wake_train.resolve_target_repo(bad, prefer_stdlib=True)
            with self.assertRaises(Exception):
                wake_train.resolve_target_repo(bad)

    def test_stdlib_config_bounds_rejects_oversize_symlink_and_fifo(self) -> None:
        import os as _os

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = root / "fah.config.yml"
            raw = "owner: free-autonomy-harness\nrepos:\n  manage: fah-manage-settings\n"
            cfg.write_text(raw, encoding="utf-8")
            with mock.patch.object(wake_train, "MAX_CONFIG_BYTES", len(raw) - 1):
                with self.assertRaisesRegex(wake_train.WakeError, "size limit"):
                    wake_train.resolve_target_repo(cfg, prefer_stdlib=True)

            link = root / "link.yml"
            try:
                link.symlink_to(cfg)
            except (OSError, NotImplementedError):
                pass
            else:
                with self.assertRaises(wake_train.WakeError):
                    wake_train.resolve_target_repo(link, prefer_stdlib=True)

            fifo = root / "fifo.yml"
            if hasattr(_os, "mkfifo"):
                try:
                    _os.mkfifo(fifo)
                except (OSError, NotImplementedError):
                    pass
                else:
                    with self.assertRaises(wake_train.WakeError):
                        wake_train.resolve_target_repo(fifo, prefer_stdlib=True)


class DispatchTest(unittest.TestCase):
    def test_posts_exact_dispatch_contract(self) -> None:
        rec = _Recorder()
        payload = wake_train.build_payload(REPO, 219, SHA)
        status = wake_train.dispatch_wake(TOKEN, MANAGE, payload, urlopen_fn=rec)
        self.assertEqual(status, 204)
        self.assertEqual(len(rec.calls), 1)
        call = rec.calls[0]
        self.assertEqual(call["method"], "POST")
        self.assertEqual(
            call["url"],
            f"https://api.github.com/repos/{MANAGE}/dispatches",
        )
        self.assertEqual(call["headers"]["authorization"], f"Bearer {TOKEN}")
        self.assertEqual(call["headers"]["accept"], "application/vnd.github+json")
        self.assertEqual(
            call["body"],
            {
                "event_type": "producer-complete",
                "client_payload": {
                    "repository": REPO,
                    "pr": 219,
                    "head_sha": SHA,
                },
            },
        )
        # Никаких лишних полей в client_payload (контракт train).
        self.assertEqual(
            set(call["body"]["client_payload"]), {"repository", "pr", "head_sha"}
        )

    def test_empty_token_never_posts(self) -> None:
        rec = _Recorder()
        with self.assertRaises(wake_train.WakeError):
            wake_train.dispatch_wake(
                "", MANAGE, wake_train.build_payload(REPO, 1, SHA), urlopen_fn=rec
            )
        self.assertEqual(rec.calls, [])

    def test_invalid_payload_never_posts(self) -> None:
        rec = _Recorder()
        with self.assertRaises(wake_train.WakeError):
            wake_train.dispatch_wake(
                TOKEN, MANAGE, {"repository": "bad", "pr": 1, "head_sha": SHA},
                urlopen_fn=rec,
            )
        self.assertEqual(rec.calls, [])

    def test_oversized_response_is_error(self) -> None:
        rec = _Recorder(response=_Response(204, b"x" * (wake_train.MAX_RESPONSE_BYTES + 1)))
        with self.assertRaises(wake_train.WakeError):
            wake_train.dispatch_wake(
                TOKEN, MANAGE, wake_train.build_payload(REPO, 1, SHA), urlopen_fn=rec
            )

    def test_same_origin_redirect_guard_exists(self) -> None:
        # Токен не уходит на чужой origin при редиректе.
        handler = wake_train._SameOriginRedirectHandler
        self.assertTrue(issubclass(handler, __import__("urllib.request").request.HTTPRedirectHandler))


class MainFailSoftTest(unittest.TestCase):
    def _run(self, argv: list[str], env: dict[str, str], rec: _Recorder | None = None):
        stdout = io.StringIO()
        stderr = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True), \
             mock.patch("sys.stdout", stdout), mock.patch("sys.stderr", stderr):
            rc = wake_train.main(argv, urlopen_fn=rec or _Recorder())
        return rc, stdout.getvalue(), stderr.getvalue()

    def test_dispatches_with_valid_token_and_coordinates(self) -> None:
        rec = _Recorder()
        rc, out, err = self._run(
            ["--repo", REPO, "--pr", "219", "--head-sha", SHA, "--config", str(ROOT / "fah.config.yml")],
            {"WAKE_TOKEN": TOKEN},
            rec,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(len(rec.calls), 1)
        self.assertEqual(rec.calls[0]["url"], f"https://api.github.com/repos/{MANAGE}/dispatches")
        self.assertIn("dispatched producer-complete", out)
        # Токен в лог не попадает.
        self.assertNotIn(TOKEN, out + err)

    def test_missing_token_skips_without_post(self) -> None:
        rec = _Recorder()
        rc, out, _ = self._run(
            ["--repo", REPO, "--pr", "219", "--head-sha", SHA], {}, rec
        )
        self.assertEqual(rc, 0)
        self.assertEqual(rec.calls, [])
        self.assertIn("skipped", out)
        self.assertIn("wake token is not configured", out)

    def test_invalid_coordinates_skip_without_post(self) -> None:
        for argv in (
            ["--repo", "bad", "--pr", "219", "--head-sha", SHA],
            ["--repo", REPO, "--pr", "zero", "--head-sha", SHA],
            ["--repo", REPO, "--pr", "219", "--head-sha", "short"],
            ["--repo", REPO, "--pr", "219", "--head-sha", ""],
        ):
            with self.subTest(argv=argv):
                rec = _Recorder()
                rc, out, _ = self._run(argv, {"WAKE_TOKEN": TOKEN}, rec)
                self.assertEqual(rc, 0)
                self.assertEqual(rec.calls, [])
                self.assertIn("skipped", out)

    def test_http_errors_are_fail_soft_and_do_not_leak_token(self) -> None:
        for code in (401, 403, 404, 422):
            with self.subTest(code=code):
                err = urllib.error.HTTPError(
                    "https://api.github.com/", code, "denied", {}, io.BytesIO(b"body")
                )
                rec = _Recorder(error=err)
                rc, out, stderr = self._run(
                    ["--repo", REPO, "--pr", "1", "--head-sha", SHA],
                    {"WAKE_TOKEN": TOKEN},
                    rec,
                )
                self.assertEqual(rc, 0)
                self.assertIn(f"HTTP {code}", out)
                self.assertNotIn(TOKEN, out + stderr)
                self.assertNotIn("body", out + stderr)

    def test_network_error_is_fail_soft(self) -> None:
        rec = _Recorder(error=urllib.error.URLError("dns down"))
        rc, out, stderr = self._run(
            ["--repo", REPO, "--pr", "1", "--head-sha", SHA],
            {"WAKE_TOKEN": TOKEN},
            rec,
        )
        self.assertEqual(rc, 0)
        self.assertIn("network error", out)
        self.assertNotIn(TOKEN, out + stderr)

    def test_target_override_from_env(self) -> None:
        rec = _Recorder()
        rc, _, _ = self._run(
            ["--repo", REPO, "--pr", "1", "--head-sha", SHA],
            {"WAKE_TOKEN": TOKEN, "WAKE_TARGET_REPO": "owner/other-manage"},
            rec,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            rec.calls[0]["url"],
            "https://api.github.com/repos/owner/other-manage/dispatches",
        )


class PrepareTest(unittest.TestCase):
    def _prepare(self, env: dict[str, str], argv: list[str] | None = None) -> dict[str, str]:
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "output"
            output.write_text("", encoding="utf-8")
            full_env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "GITHUB_OUTPUT": str(output),
                **env,
            }
            base_argv = [
                "--prepare",
                "--repo", REPO, "--pr", "219", "--head-sha", SHA,
                "--config", str(ROOT / "fah.config.yml"),
            ]
            with mock.patch.dict(os.environ, full_env, clear=True), \
                 mock.patch("sys.stdout", io.StringIO()):
                rc = wake_train.main(argv or base_argv)
            self.assertEqual(rc, 0)
            return dict(
                line.split("=", 1)
                for line in output.read_text(encoding="utf-8").splitlines()
                if "=" in line
            )

    def test_valid_coordinates_and_app_id_enable_wake(self) -> None:
        outputs = self._prepare({"WAKE_APP_ID": "12345"})
        self.assertEqual(outputs["enabled"], "true")
        self.assertEqual(outputs["target_repo"], MANAGE)
        self.assertEqual(outputs["target_name"], "fah-manage-settings")

    def test_empty_app_id_disables_wake(self) -> None:
        outputs = self._prepare({"WAKE_APP_ID": ""})
        self.assertEqual(outputs["enabled"], "false")
        self.assertEqual(outputs["target_repo"], "")
        self.assertEqual(outputs["target_name"], "")

    def test_invalid_coordinates_disable_wake(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "output"
            output.write_text("", encoding="utf-8")
            with mock.patch.dict(os.environ, {"GITHUB_OUTPUT": str(output), "WAKE_APP_ID": "12345"}, clear=True), \
                 mock.patch("sys.stdout", io.StringIO()):
                rc = wake_train.main([
                    "--prepare", "--repo", "bad", "--pr", "219",
                    "--head-sha", SHA, "--config", str(ROOT / "fah.config.yml"),
                ])
            self.assertEqual(rc, 0)
            outputs = dict(
                line.split("=", 1)
                for line in output.read_text(encoding="utf-8").splitlines()
            )
            self.assertEqual(outputs["enabled"], "false")

    def test_override_target_sets_name_for_token_scope(self) -> None:
        outputs = self._prepare(
            {"WAKE_APP_ID": "12345", "WAKE_TARGET_REPO": "owner/custom-manage"}
        )
        self.assertEqual(outputs["enabled"], "true")
        self.assertEqual(outputs["target_repo"], "owner/custom-manage")
        self.assertEqual(outputs["target_name"], "custom-manage")


if __name__ == "__main__":
    unittest.main()
