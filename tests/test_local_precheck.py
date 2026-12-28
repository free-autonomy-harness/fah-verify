"""Тесты локального precheck meta-review (fah-verify).

Инварианты:
- NoPublishGitHub перехватывает ЛЮБУЮ запись на choke point ``GitHub.request``
  (check run, комментарий и будущие publish-пути), ничего не отправляя;
- чтения остаются настоящими методами ``meta_review.GitHub``;
- CLI (``main``) реально подключает NoPublishGitHub и печатает перехваченное.
"""
from __future__ import annotations

import http.client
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

    def test_direct_non_get_request_is_suppressed(self) -> None:
        # post - не единственный путь к request(): прямой request("POST"/
        # "PATCH", ...) тоже не должен уйти в сеть (fail-closed).
        gh = local_precheck.NoPublishGitHub("dummy-token")
        with mock.patch.object(
            local_precheck.mr.GitHub, "request", return_value={"sent": True}
        ) as request:
            self.assertEqual(gh.request("POST", "/repos/o/r/x", {"a": 1}), {})
            self.assertEqual(gh.request("patch", "/repos/o/r/x", {"b": 2}), {})
            self.assertEqual(gh.request("GET", "/repos/o/r/x"), {"sent": True})
        request.assert_called_once_with("GET", "/repos/o/r/x", None)
        self.assertEqual(
            [entry["method"] for entry in gh.suppressed], ["POST", "PATCH"]
        )

    def test_suppressed_payload_is_copied_and_kwargs_recorded(self) -> None:
        # Payload хранится копией (мутация вызывающим кодом после вызова не
        # меняет отчёт), а kwargs записываются вместе с ним.
        gh = local_precheck.NoPublishGitHub("dummy-token")
        payload = {"body": "x"}
        gh.post("/repos/o/r/issues/1/comments", payload, allow_invalid_json=True)
        payload["body"] = "mutated"
        entry = gh.suppressed[0]
        self.assertEqual(entry["payload"], {"body": "x"})
        self.assertEqual(entry["kwargs"], {"allow_invalid_json": True})

    def test_read_methods_stay_real(self) -> None:
        # Подавляются только записи: сами чтения наследуются от настоящего
        # клиента. get_pull переопределён лишь как валидирующая обёртка и
        # делегирует реальное чтение в super() (см. следующий тест).
        self.assertIs(
            local_precheck.NoPublishGitHub.get, local_precheck.mr.GitHub.get
        )

    def test_get_pull_delegates_to_real_read_and_validates_shape(self) -> None:
        gh = local_precheck.NoPublishGitHub("dummy-token")
        payload = {
            "head": {"sha": "a" * 40, "ref": "harness/issue-1"},
            "base": {"sha": "b" * 40},
        }
        with mock.patch.object(
            local_precheck.mr.GitHub, "get", return_value=payload
        ) as get:
            self.assertEqual(gh.get_pull("o/r", 36), payload)
        get.assert_called_once_with("/repos/o/r/pulls/36")

        # base может отсутствовать или быть None: review_pull заменит на {}.
        for payload in (
            {"head": {"sha": "a" * 40}},
            {"head": {"sha": "a" * 40}, "base": None},
        ):
            with self.subTest(payload=payload):
                with mock.patch.object(
                    local_precheck.mr.GitHub, "get", return_value=payload
                ):
                    self.assertEqual(gh.get_pull("o/r", 36), payload)

        for payload in (
            {"head": "oops", "base": {"sha": "b" * 40}},
            {"head": {"sha": "a" * 40}, "base": "oops"},
            {"head": {"sha": "a" * 40}, "base": ["oops"]},
        ):
            with self.subTest(payload=payload):
                with mock.patch.object(
                    local_precheck.mr.GitHub, "get", return_value=payload
                ):
                    with self.assertRaises(local_precheck.mr.ReviewError):
                        gh.get_pull("o/r", 36)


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
        self.assertEqual(
            doc["result"],
            {
                "verdict": "approve",
                "stream": 2,
                "check_posted": False,
                "comment_posted": False,
            },
        )
        self.assertEqual(
            [entry["path"] for entry in doc["suppressed_publications"]],
            ["/repos/free-autonomy-harness/fah-verify/issues/36/comments",
             "/repos/free-autonomy-harness/fah-verify/check-runs"],
        )

    def test_posted_flags_are_reset_because_nothing_is_published(self) -> None:
        # review_pull выставляет флаги true после успешного вызова
        # create_check_run/comment, а NoPublishGitHub их молча перехватывает
        # (не бросает). Отчёт не должен утверждать, что публикация была.
        def fake_review_pull(gh, **kwargs):
            return {"verdict": "approve", "check_posted": True, "comment_posted": True}

        out = io.StringIO()
        with (
            mock.patch.object(local_precheck.mr, "review_pull", fake_review_pull),
            mock.patch.dict(os.environ, {"GH_TOKEN": "dummy-token"}),
            redirect_stdout(out),
        ):
            rc = local_precheck.main(
                ["free-autonomy-harness/fah-verify", "36"]
            )

        self.assertEqual(rc, 0)
        doc = json.loads(out.getvalue())
        self.assertIs(doc["result"]["check_posted"], False)
        self.assertIs(doc["result"]["comment_posted"], False)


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


class InvalidTokenTest(unittest.TestCase):
    def test_token_with_control_chars_fails_closed_without_value(self) -> None:
        # GH_TOKEN с "\n"/"\r" давал ValueError: Invalid header value из
        # http.client. Теперь: rc=2, «invalid GH_TOKEN», значение не печатается.
        for bad in ("good\nbad", "good\rbad", "abc\ndef\rghi"):
            with self.subTest(token=repr(bad)):
                out, err = io.StringIO(), io.StringIO()
                with (
                    mock.patch.dict(os.environ, {"GH_TOKEN": bad}),
                    mock.patch.object(
                        local_precheck.mr, "review_pull"
                    ) as review_pull,
                    mock.patch.object(
                        local_precheck, "NoPublishGitHub"
                    ) as client_cls,
                    redirect_stdout(out),
                    redirect_stderr(err),
                ):
                    rc = local_precheck.main(
                        ["free-autonomy-harness/fah-verify", "36"]
                    )

                self.assertEqual(rc, 2)
                self.assertIn("invalid GH_TOKEN", err.getvalue())
                self.assertNotIn("Traceback", err.getvalue())
                self.assertNotIn("ValueError", err.getvalue())
                self.assertNotIn("good", err.getvalue())
                self.assertNotIn("abc", err.getvalue())
                self.assertEqual(out.getvalue(), "")
                review_pull.assert_not_called()
                client_cls.assert_not_called()

    def _assert_token_rejected(self, bad: str) -> None:
        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch.object(os, "environ", {"GH_TOKEN": bad}),
            mock.patch.object(local_precheck.mr, "review_pull") as review_pull,
            mock.patch.object(local_precheck, "NoPublishGitHub") as client_cls,
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            rc = local_precheck.main(["free-autonomy-harness/fah-verify", "36"])

        self.assertEqual(rc, 2)
        self.assertIn("invalid GH_TOKEN", err.getvalue())
        self.assertNotIn("Traceback", err.getvalue())
        self.assertNotIn("UnicodeEncodeError", err.getvalue())
        self.assertNotIn(bad, err.getvalue())
        self.assertEqual(out.getvalue(), "")
        review_pull.assert_not_called()
        client_cls.assert_not_called()

    def test_token_with_cyrillic_fails_closed_without_value(self) -> None:
        # Кириллица проходила прежний guard (нет управляющих символов), но
        # http.client кодирует заголовок в latin-1 -> UnicodeEncodeError.
        # Теперь: rc=2, без трейсбека, без публикаций, значение не печатается.
        self._assert_token_rejected("секрет-токен")

    def test_token_with_lone_surrogate_fails_closed_without_value(self) -> None:
        # Lone surrogate тоже не кодируется в latin-1. Настоящий os.environ
        # его не принимает (POSIX кодирует utf-8/surrogateescape), поэтому в
        # этом тесте environ подменяется целиком.
        self._assert_token_rejected("abc\ud800def")

    def test_ascii_and_long_ascii_tokens_pass_guard(self) -> None:
        # Обычный и очень длинный ASCII-токен кодируются в latin-1 - guard
        # их не отбрасывает.
        for token in ("dummy-token", "A" * 8192):
            with self.subTest(length=len(token)):
                seen: dict = {}

                def fake_review_pull(gh, **kwargs):
                    seen["token"] = gh.token
                    return {"verdict": "approve"}

                out = io.StringIO()
                with (
                    mock.patch.dict(os.environ, {"GH_TOKEN": token}),
                    mock.patch.object(
                        local_precheck.mr, "review_pull", fake_review_pull
                    ),
                    redirect_stdout(out),
                ):
                    rc = local_precheck.main(
                        ["free-autonomy-harness/fah-verify", "36"]
                    )

                self.assertEqual(rc, 0)
                self.assertEqual(seen["token"], token)

    def test_surrounding_whitespace_is_stripped_and_token_used(self) -> None:
        # Ведущий/хвостовой "\n" без внутренних управляющих символов - это
        # нормальный токен после strip.
        seen: dict = {}

        def fake_review_pull(gh, **kwargs):
            seen["token"] = gh.token
            return {"verdict": "approve"}

        out = io.StringIO()
        with (
            mock.patch.dict(os.environ, {"GH_TOKEN": "\n  dummy-token \r\n"}),
            mock.patch.object(local_precheck.mr, "review_pull", fake_review_pull),
            redirect_stdout(out),
        ):
            rc = local_precheck.main(["free-autonomy-harness/fah-verify", "36"])

        self.assertEqual(rc, 0)
        self.assertEqual(seen["token"], "dummy-token")


class MalformedPayloadTest(unittest.TestCase):
    def test_non_dict_head_is_domain_error_not_attribute_error(self) -> None:
        # {"head": "oops"} раньше давал AttributeError: 'str' object has no
        # attribute 'get'. Теперь - доменная ошибка, rc=2, без трейсбека.
        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch.object(
                local_precheck.NoPublishGitHub,
                "get",
                return_value={"head": "oops"},
            ),
            mock.patch.dict(os.environ, {"GH_TOKEN": "dummy-token"}),
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            rc = local_precheck.main(["free-autonomy-harness/fah-verify", "36"])

        self.assertEqual(rc, 2)
        self.assertEqual(out.getvalue(), "")
        self.assertNotIn("Traceback", err.getvalue())
        self.assertNotIn("AttributeError", err.getvalue())
        self.assertIn("malformed PR payload", err.getvalue())

    def test_head_without_string_sha_is_domain_error(self) -> None:
        for payload in ({"head": {}}, {"head": {"sha": 123}}, {"head": None}):
            with self.subTest(payload=payload):
                err = io.StringIO()
                with (
                    mock.patch.object(
                        local_precheck.NoPublishGitHub,
                        "get",
                        return_value=payload,
                    ),
                    mock.patch.dict(os.environ, {"GH_TOKEN": "dummy-token"}),
                    redirect_stdout(io.StringIO()),
                    redirect_stderr(err),
                ):
                    rc = local_precheck.main(
                        ["free-autonomy-harness/fah-verify", "36"]
                    )
                self.assertEqual(rc, 2)
                self.assertNotIn("Traceback", err.getvalue())
                self.assertNotIn("AttributeError", err.getvalue())

    def test_non_dict_base_is_domain_error_not_attribute_error(self) -> None:
        # {"base": "oops"} раньше давал AttributeError: 'str' object has no
        # attribute 'get' в review_pull. Теперь - доменная ошибка, rc=2.
        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch.object(
                local_precheck.NoPublishGitHub,
                "get",
                return_value={"head": {"sha": "a" * 40}, "base": "oops"},
            ),
            mock.patch.dict(os.environ, {"GH_TOKEN": "dummy-token"}),
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            rc = local_precheck.main(["free-autonomy-harness/fah-verify", "36"])

        self.assertEqual(rc, 2)
        self.assertEqual(out.getvalue(), "")
        self.assertNotIn("Traceback", err.getvalue())
        self.assertNotIn("AttributeError", err.getvalue())
        self.assertIn("malformed PR payload", err.getvalue())
        self.assertIn("base", err.getvalue())


class GitHubApiErrorTest(unittest.TestCase):
    """Мусорный токен/сбой GitHub API: rc=2, один формат, без публикаций."""

    TOKEN = "secret-token"

    def _run_with_read_error(
        self, exc: Exception, token: str | None = None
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
            mock.patch.dict(
                os.environ, {"GH_TOKEN": self.TOKEN if token is None else token}
            ),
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
            # Сырые транспортные ошибки urllib перебрасывает как есть:
            # TimeoutError/ConnectionResetError - подклассы OSError,
            # IncompleteRead - подкласс http.client.HTTPException.
            "timeout": TimeoutError("timed out"),
            "connection-reset": ConnectionResetError(
                104, "Connection reset by peer"
            ),
            "incomplete-read": http.client.IncompleteRead(b"partial body"),
        }
        for name, exc in cases.items():
            with self.subTest(name=name):
                rc, out, err, gh = self._run_with_read_error(exc)
                self.assertEqual(rc, 2)
                self.assertEqual(out, "")
                self.assertEqual(gh.suppressed, [])
                self.assertNotIn("Traceback", err)
                self.assertNotIn(self.TOKEN, err)
                # «GitHub API error» - только для настоящего ответа GitHub;
                # ReviewError мог прийти из LLM-маршрута, транспортный сбой -
                # вообще не ответ API: у них нейтральный префикс.
                prefix = (
                    "local_precheck: GitHub API error: "
                    if isinstance(exc, local_precheck.mr.GitHubError)
                    else "local_precheck: error: "
                )
                self.assertTrue(err.startswith(prefix), err)

    def test_local_oserror_is_not_masked_as_github_api_error(self) -> None:
        # FileNotFoundError - подкласс OSError, но это локальный I/O-сбой,
        # а не ответ GitHub API: нейтральное сообщение, rc=2, без трейсбека.
        rc, out, err, gh = self._run_with_read_error(
            FileNotFoundError(2, "No such file or directory", "helper.json")
        )
        self.assertEqual(rc, 2)
        self.assertEqual(out, "")
        self.assertEqual(gh.suppressed, [])
        self.assertNotIn("Traceback", err)
        self.assertNotIn("GitHub API error", err)
        self.assertNotIn(self.TOKEN, err)
        self.assertTrue(err.startswith("local_precheck: error: "), err)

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

    def test_token_at_truncation_boundary_is_fully_redacted(self) -> None:
        # GitHubError усекает тело до 400 символов. Токен, начинающийся до
        # границы, раньше редактировался лишь частично (виден префикс).
        # Теперь: сначала редакция полного тела, потом усечение.
        token = "Q7zXk2Lm9Np4Rt8Vw3Yb6"
        body = "x" * (400 - 10) + token + " tail"
        exc = local_precheck.mr.GitHubError(500, body, "https://api.github.com/x")
        # Санити: в исходном сообщении префикс токена действительно есть.
        self.assertIn(token[:10], str(exc))

        rc, _, err, gh = self._run_with_read_error(exc, token=token)
        self.assertEqual(rc, 2)
        self.assertEqual(gh.suppressed, [])
        self.assertNotIn("Traceback", err)
        for i in range(1, len(token)):
            self.assertNotIn(token[:i], err, f"leaked token prefix {token[:i]!r}")
        self.assertIn("***", err)

    def test_nvidia_token_at_truncation_boundary_is_fully_redacted(self) -> None:
        # NvidiaHTTPError хранит полное тело в .body (как GitHubError), а в
        # str(exc) усекает до 300 символов. Токен на границе 300 раньше
        # редактировался лишь частично (виден префикс). Теперь _error_message
        # редактирует ПОЛНОЕ тело и только потом усекает до 300.
        token = "Q7zXk2Lm9Np4Rt8Vw3Yb6"
        body = "x" * (300 - 10) + token + " tail"
        exc = local_precheck.mr.NvidiaHTTPError(500, body)
        self.assertEqual(exc.body, body)
        # Санити: в str(exc) префикс токена действительно есть.
        self.assertIn(token[:10], str(exc))

        message = local_precheck._error_message(exc, token)
        self.assertNotIn("Traceback", message)
        for i in range(1, len(token)):
            self.assertNotIn(token[:i], message, f"leaked token prefix {token[:i]!r}")
        self.assertIn("***", message)
        self.assertTrue(message.startswith("NVIDIA API 500: "), message)

        rc, _, err, gh = self._run_with_read_error(exc, token=token)
        self.assertEqual(rc, 2)
        self.assertEqual(gh.suppressed, [])
        self.assertNotIn("Traceback", err)
        for i in range(1, len(token)):
            self.assertNotIn(token[:i], err, f"leaked token prefix {token[:i]!r}")
        self.assertIn("***", err)

    def test_nvidia_error_message_keeps_max_length_after_redaction(self) -> None:
        # Редакция до среза не снимает ограничение длины: без секретов тело
        # по-прежнему усекается до 300 символов.
        exc = local_precheck.mr.NvidiaHTTPError(502, "y" * 500)
        message = local_precheck._error_message(exc)
        self.assertEqual(message, "NVIDIA API 502: " + "y" * 300)

    def test_multiline_error_is_collapsed_to_one_line(self) -> None:
        # GitHubError.body - сырое тело ответа с переводами строк: сообщение
        # должно остаться одной строкой (формат + защита от инъекции в лог).
        exc = local_precheck.mr.GitHubError(
            500,
            '{\n  "message": "boom",\n  "hint": "second"\n}',
            "https://api.github.com/repos/o/r/pulls/36",
        )
        rc, out, err, gh = self._run_with_read_error(exc)
        self.assertEqual(rc, 2)
        self.assertEqual(out, "")
        self.assertEqual(gh.suppressed, [])
        self.assertNotIn("Traceback", err)
        self.assertNotIn("\n", err.strip())
        self.assertIn("boom", err)
        self.assertIn("second", err)

    def test_llm_keys_echoed_by_upstream_are_redacted(self) -> None:
        # Редактируется не только GH_TOKEN: LLM-ключи тоже.
        review_key, subq_key = "rv-secret-123", "sq-secret-456"
        exc = local_precheck.mr.ReviewError(
            f"LLM auth failed: {review_key} / {subq_key}"
        )
        err = io.StringIO()
        with (
            mock.patch.object(
                os,
                "environ",
                {
                    "GH_TOKEN": "dummy-token",
                    "REVIEW_API_KEY": review_key,
                    "SUBQ_API_KEY": subq_key,
                },
            ),
            mock.patch.object(local_precheck.mr, "review_pull", side_effect=exc),
            redirect_stdout(io.StringIO()),
            redirect_stderr(err),
        ):
            rc = local_precheck.main(["free-autonomy-harness/fah-verify", "36"])
        self.assertEqual(rc, 2)
        text = err.getvalue()
        self.assertNotIn(review_key, text)
        self.assertNotIn(subq_key, text)
        self.assertIn("***", text)
        self.assertTrue(text.startswith("local_precheck: error: "), text)

    def test_indexed_and_extra_env_secrets_are_redacted(self) -> None:
        # Автосбор секретов из os.environ: *_TOKEN, *_KEY, *_SECRET,
        # *_PRIVATE_KEY и индексированные *_<DIGITS>; несекретный FOO_BAR_1
        # не трогается.
        env_secrets = {
            "NVIDIA_API_KEY_2": "nvidia-val-2-secret",
            "SUBQ_API_KEY_2": "subq-val-2-secret",
            "VERIFY_NVIDIA_API_KEY": "verify-nvidia-secret",
            "FREELLMAPI_KEY": "freellmapi-secret-val",
            "CUSTOM_TOKEN_3": "custom-tok-3-secret",
            "APP_PRIVATE_KEY": "app-priv-key-secret",
            "MY_SECRET_16": "my-secret-16-val",
        }
        non_secret = "non-secret-foo-bar-1"
        exc = local_precheck.mr.ReviewError(
            " / ".join([*env_secrets.values(), non_secret])
        )
        err = io.StringIO()
        with (
            mock.patch.object(
                os,
                "environ",
                {
                    "GH_TOKEN": "dummy-token",
                    "FOO_BAR_1": non_secret,
                    **env_secrets,
                },
            ),
            mock.patch.object(local_precheck.mr, "review_pull", side_effect=exc),
            redirect_stdout(io.StringIO()),
            redirect_stderr(err),
        ):
            rc = local_precheck.main(["free-autonomy-harness/fah-verify", "36"])
        self.assertEqual(rc, 2)
        text = err.getvalue()
        for val in env_secrets.values():
            self.assertNotIn(val, text)
        self.assertIn(non_secret, text)
        self.assertIn("***", text)

    def test_redact_longest_first_and_shape_patterns(self) -> None:
        # Longest-first не оставляет хвост более длинного секрета;
        # shape-паттерны редактируются даже без записи в os.environ,
        # без ложных срабатываний на обычные слова вроде task-1234.
        short_secret = "shared-prefix-val"
        long_secret = "shared-prefix-val-suffix"
        text_in = (
            f"long={long_secret} short={short_secret} "
            "nv=nvapi-AbCd1234 sk=sk-XyZ98765 "
            "gh=ghp_AbCdEfGh12345678 pat=github_pat_AbCdEfGh_12345678 "
            "ok=task-1234 keep=visible-non-secret"
        )
        with mock.patch.object(
            os,
            "environ",
            {
                "NVIDIA_API_KEY": short_secret,
                "NVIDIA_API_KEY_2": long_secret,
                "FOO_BAR_1": "visible-non-secret",
            },
        ):
            redacted = local_precheck._redact(text_in)
        self.assertNotIn(long_secret, redacted)
        self.assertNotIn(short_secret, redacted)
        self.assertNotIn("-suffix", redacted)
        self.assertNotIn("nvapi-", redacted)
        self.assertNotIn("sk-XyZ98765", redacted)
        self.assertNotIn("ghp_", redacted)
        self.assertNotIn("github_pat_", redacted)
        self.assertIn("task-1234", redacted)
        self.assertIn("visible-non-secret", redacted)


class SurrogateOutputTest(unittest.TestCase):
    class StrictUtf8Stream(io.StringIO):
        def write(self, s: str) -> int:
            # Реальный UTF-8 stdout падает на lone surrogate.
            s.encode("utf-8")
            return super().write(s)

    def test_surrogate_in_result_does_not_crash_stdout(self) -> None:
        out = self.StrictUtf8Stream()
        with (
            mock.patch.object(
                local_precheck.mr,
                "review_pull",
                return_value={"verdict": "reject", "reasons": ["bad \ud800"]},
            ),
            mock.patch.dict(os.environ, {"GH_TOKEN": "dummy-token"}),
            redirect_stdout(out),
        ):
            rc = local_precheck.main(["free-autonomy-harness/fah-verify", "36"])

        self.assertEqual(rc, 0)
        self.assertIn("\\ud800", out.getvalue())


class SuccessOutputRedactionTest(unittest.TestCase):
    """Success-JSON проходит ту же _redact, что и error-путь.

    result приходит из review_pull (например, error_detail в
    model_attempts может содержать эхо upstream) - секреты не должны уйти
    в stdout даже на success-пути. Для текста без секретов _redact -
    no-op: вывод байт-в-байт прежний.
    """

    def test_secret_shapes_in_result_are_redacted_on_success_path(self) -> None:
        result = {
            "verdict": "reject",
            "model_attempts": [
                {
                    "model": "m1",
                    "error_detail": (
                        "upstream echoed sk-XyZ98765abcd and "
                        "ghp_AbCdEfGh12345678"
                    ),
                }
            ],
        }
        out = io.StringIO()
        with (
            mock.patch.object(
                local_precheck.mr, "review_pull", return_value=result
            ),
            mock.patch.dict(os.environ, {"GH_TOKEN": "dummy-token"}),
            redirect_stdout(out),
        ):
            rc = local_precheck.main(["free-autonomy-harness/fah-verify", "36"])

        self.assertEqual(rc, 0)
        text = out.getvalue()
        self.assertNotIn("sk-XyZ98765abcd", text)
        self.assertNotIn("ghp_AbCdEfGh12345678", text)
        self.assertIn("***", text)
        # Отчёт остаётся валидным JSON с сохранённой структурой.
        doc = json.loads(text)
        self.assertEqual(
            doc["result"]["model_attempts"][0]["error_detail"],
            "upstream echoed *** and ***",
        )

    def test_env_secret_in_result_is_redacted_on_success_path(self) -> None:
        result = {"verdict": "approve", "note": "leak nvidia-val-9-secret"}
        out = io.StringIO()
        with (
            mock.patch.object(
                local_precheck.mr, "review_pull", return_value=result
            ),
            mock.patch.dict(
                os.environ,
                {
                    "GH_TOKEN": "dummy-token",
                    "NVIDIA_API_KEY_2": "nvidia-val-9-secret",
                },
            ),
            redirect_stdout(out),
        ):
            rc = local_precheck.main(["free-autonomy-harness/fah-verify", "36"])

        self.assertEqual(rc, 0)
        text = out.getvalue()
        self.assertNotIn("nvidia-val-9-secret", text)
        self.assertIn("***", text)

    def test_clean_result_output_is_unchanged_byte_for_byte(self) -> None:
        # Текст без секретов: _redact - no-op, вывод идентичен прежнему
        # (включая кириллицу и порядок ключей result).
        result = {
            "verdict": "approve",
            "stream": 2,
            "reasons": ["обычный текст — кириллица"],
        }
        out = io.StringIO()
        with (
            mock.patch.object(
                local_precheck.mr, "review_pull", return_value=result
            ),
            mock.patch.dict(os.environ, {"GH_TOKEN": "dummy-token"}),
            redirect_stdout(out),
        ):
            rc = local_precheck.main(["free-autonomy-harness/fah-verify", "36"])

        self.assertEqual(rc, 0)
        expected = (
            json.dumps(
                {
                    "result": {
                        "verdict": "approve",
                        "stream": 2,
                        "reasons": ["обычный текст — кириллица"],
                        "check_posted": False,
                        "comment_posted": False,
                    },
                    "suppressed_publications": [],
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n"
        )
        self.assertEqual(out.getvalue(), expected)


if __name__ == "__main__":
    unittest.main()
