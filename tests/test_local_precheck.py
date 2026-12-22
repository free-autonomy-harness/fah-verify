"""Тесты локального precheck meta-review (fah-verify).

Инварианты:
- NoPublishGitHub перехватывает ЛЮБУЮ запись на choke point ``GitHub.post``
  (check run, комментарий и будущие publish-пути), ничего не отправляя;
- чтения остаются настоящими методами ``meta_review.GitHub``;
- CLI (``main``) реально подключает NoPublishGitHub и печатает перехваченное.
"""
from __future__ import annotations

import io
import json
import os
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import local_precheck  # noqa: E402


class NoPublishGitHubTest(unittest.TestCase):
    def test_every_post_is_captured_and_none_is_sent(self) -> None:
        gh = local_precheck.NoPublishGitHub("dummy-token")
        gh.post("/repos/o/r/check-runs", {"head_sha": "a" * 40})
        gh.post("/repos/o/r/issues/1/comments", {"body": "x"})
        # Будущий publish-путь с незнакомым URL и kwargs тоже не должен уйти.
        gh.post("/repos/o/r/future-write", {"z": 1}, allow_invalid_json=True)
        self.assertEqual(
            [entry["path"] for entry in gh.suppressed],
            [
                "/repos/o/r/check-runs",
                "/repos/o/r/issues/1/comments",
                "/repos/o/r/future-write",
            ],
        )
        self.assertEqual(gh.suppressed[1]["payload"], {"body": "x"})

    def test_publish_helpers_go_through_post(self) -> None:
        gh = local_precheck.NoPublishGitHub("dummy-token")
        self.assertEqual(
            gh.create_check_run(
                "o/r",
                "b" * 40,
                conclusion="success",
                title="meta-review: approve",
                summary="s",
            ),
            {},
        )
        gh.comment("o/r", 3, "verdict body")
        self.assertEqual(
            [entry["path"] for entry in gh.suppressed],
            ["/repos/o/r/check-runs", "/repos/o/r/issues/3/comments"],
        )
        check_payload = gh.suppressed[0]["payload"]
        self.assertEqual(check_payload["name"], local_precheck.mr.CHECK_RUN_NAME)
        self.assertEqual(check_payload["conclusion"], "success")
        self.assertEqual(check_payload["output"]["title"], "meta-review: approve")

    def test_read_methods_stay_real(self) -> None:
        # Подавляются только записи: чтения наследуются от настоящего клиента.
        self.assertIs(
            local_precheck.NoPublishGitHub.get, local_precheck.mr.GitHub.get
        )
        self.assertIs(
            local_precheck.NoPublishGitHub.get_pull,
            local_precheck.mr.GitHub.get_pull,
        )


class MainWiringTest(unittest.TestCase):
    def test_main_uses_no_publish_client_and_prints_suppressed(self) -> None:
        seen: dict = {}

        def fake_review_pull(gh, **kwargs):
            seen["gh"] = gh
            seen["kwargs"] = kwargs
            gh.comment(kwargs["repo"], kwargs["pr_number"], "would-comment")
            gh.create_check_run(
                kwargs["repo"],
                "c" * 40,
                conclusion="success",
                title="meta-review: approve",
                summary="s",
            )
            return {"verdict": "approve", "stream": 2}

        out = io.StringIO()
        with (
            mock.patch.object(local_precheck.mr, "review_pull", fake_review_pull),
            mock.patch.dict(os.environ, {"GH_TOKEN": "dummy-token"}),
            redirect_stdout(out),
        ):
            rc = local_precheck.main(
                ["free-autonomy-harness/fah-verify", "36", "--stream", "2"]
            )

        self.assertEqual(rc, 0)
        self.assertIsInstance(seen["gh"], local_precheck.NoPublishGitHub)
        self.assertEqual(seen["kwargs"]["stream"], "2")
        self.assertEqual(seen["kwargs"]["run_url"], "local://precheck")
        doc = json.loads(out.getvalue())
        self.assertEqual(doc["result"], {"verdict": "approve", "stream": 2})
        self.assertEqual(
            [entry["path"] for entry in doc["suppressed_publications"]],
            ["/repos/free-autonomy-harness/fah-verify/issues/36/comments",
             "/repos/free-autonomy-harness/fah-verify/check-runs"],
        )


class MissingTokenTest(unittest.TestCase):
    def test_missing_gh_token_fails_closed_without_traceback(self) -> None:
        # env-missing-gh-token: без GH_TOKEN - понятная ошибка и rc=2,
        # без KeyError/трейсбека и без единой публикации.
        env = {k: v for k, v in os.environ.items() if k != "GH_TOKEN"}
        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.object(local_precheck.mr, "review_pull") as review_pull,
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            rc = local_precheck.main(["free-autonomy-harness/fah-verify", "36"])

        self.assertEqual(rc, 2)
        self.assertIn("GH_TOKEN", err.getvalue())
        self.assertNotIn("Traceback", err.getvalue())
        self.assertNotIn("KeyError", err.getvalue())
        self.assertEqual(out.getvalue(), "")
        review_pull.assert_not_called()


class GitHubApiErrorTest(unittest.TestCase):
    """Мусорный токен/сбой GitHub API: rc=2, один формат, без публикаций."""

    TOKEN = "secret-token"

    def _run_with_read_error(
        self, exc: Exception
    ) -> tuple[int, str, str, local_precheck.NoPublishGitHub]:
        clients: list[local_precheck.NoPublishGitHub] = []

        class FailingGitHub(local_precheck.NoPublishGitHub):
            def __init__(self, token: str) -> None:
                super().__init__(token)
                clients.append(self)

            def get_pull(self, repo: str, number: int) -> dict:
                raise exc

        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch.object(local_precheck, "NoPublishGitHub", FailingGitHub),
            mock.patch.dict(os.environ, {"GH_TOKEN": self.TOKEN}),
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            rc = local_precheck.main(["free-autonomy-harness/fah-verify", "36"])
        return rc, out.getvalue(), err.getvalue(), clients[0]

    def test_read_errors_fail_closed_without_traceback(self) -> None:
        # 401 от мусорного GH_TOKEN и прочие сбои чтения: понятная ошибка в
        # stderr, rc=2, без трейсбека, токена и единой публикации.
        cases = {
            "401": local_precheck.mr.GitHubError(
                401,
                '{"message": "Bad credentials"}',
                "https://api.github.com/repos/o/r/pulls/36",
            ),
            "403": local_precheck.mr.GitHubError(
                403, "rate limited", "https://api.github.com/repos/o/r/pulls/36"
            ),
            "500": local_precheck.mr.GitHubError(
                500, "boom", "https://api.github.com/repos/o/r/pulls/36"
            ),
            "review": local_precheck.mr.ReviewError(
                "network error for https://api.github.com: timed out"
            ),
        }
        for name, exc in cases.items():
            with self.subTest(name=name):
                rc, out, err, gh = self._run_with_read_error(exc)
                self.assertEqual(rc, 2)
                self.assertEqual(out, "")
                self.assertEqual(gh.suppressed, [])
                self.assertNotIn("Traceback", err)
                self.assertNotIn(self.TOKEN, err)
                self.assertTrue(
                    err.startswith("local_precheck: GitHub API error: "), err
                )

    def test_token_echoed_by_upstream_is_redacted(self) -> None:
        exc = local_precheck.mr.GitHubError(
            401,
            f'{{"message": "bad {self.TOKEN}"}}',
            "https://api.github.com/repos/o/r/pulls/36",
        )
        rc, _, err, gh = self._run_with_read_error(exc)
        self.assertEqual(rc, 2)
        self.assertEqual(gh.suppressed, [])
        self.assertNotIn(self.TOKEN, err)
        self.assertIn("***", err)


if __name__ == "__main__":
    unittest.main()
