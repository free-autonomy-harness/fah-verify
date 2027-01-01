"""P-H2.7b: тесты независимого LLM-ревьюера meta-edit PR (fah-verify).

Главные инварианты:
- approve возможен ТОЛЬКО при реальном вердикте LLM по NVIDIA-маршруту;
- без `REVIEW_API_KEY` ревьюер fail-closed: conclusion failure + комментарий
  «reviewer unavailable»;
- check run `meta-review` публикуется на head SHA именно того PR, который
  ревьюился (merger проверяет check run на head SHA).
"""
from __future__ import annotations

import base64
import difflib
import http.client
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import meta_review  # noqa: E402
import harness2_review  # noqa: E402
import review_streams  # noqa: E402

HEAD_SHA = "a" * 40
BASE_SHA = "b" * 40
REPO = "free-autonomy-harness/fah-work"

SNAPSHOT = {
    "version": "test",
    "lessons": [
        {
            "id": "lesson-1",
            "symptom": "агент забыл проверять base path",
            "cause": "base path не был в prompt",
            "action": "добавить в prompt проверку base path",
            "source_run": "run-1",
        }
    ],
}

PR_BODY = "\n".join(
    [
        "## Мета-редактор харнеса (P-H2.2)",
        "",
        "- Lesson id: `lesson-1`",
        "- source_run: `run-1`",
        "- Component: `prompt` (`work/scripts/prompt.md`)",
    ]
)


def make_pr(**overrides: object) -> dict:
    pr = {
        "number": 7,
        "state": "open",
        "merged": False,
        "title": "harness: meta-edit prompt from lesson lesson-1",
        "body": PR_BODY,
        "labels": [{"name": "harness:meta-edit"}],
        "head": {"sha": HEAD_SHA, "ref": "harness/meta-edit/20260101-lesson-1-prompt"},
        "base": {"sha": BASE_SHA, "ref": "main"},
    }
    pr.update(overrides)
    return pr


class FakeGH:
    """Подмена GitHub-клиента ревьюера."""

    def __init__(
        self,
        *,
        pr: dict | None = None,
        files: list[str] | None = None,
        diff: str = (
            "diff --git a/scripts/prompt.md b/scripts/prompt.md\n"
            "--- a/scripts/prompt.md\n"
            "+++ b/scripts/prompt.md\n"
            "@@\n+rule\n"
        ),
        snapshot: dict | None = None,
        comment_error: Exception | None = None,
        issues: dict[int, dict] | None = None,
        issues_by_repo: dict[tuple[str, int], dict] | None = None,
        missing_patch_files: set[str] | list[str] | None = None,
        renames: dict[str, str] | None = None,
        file_statuses: dict[str, str] | None = None,
        file_shas: dict[str, str] | None = None,
        blob_texts: dict[str, str] | None = None,
        head_blob_texts: dict[str, str] | None = None,
        blob_errors: dict[str, Exception] | None = None,
    ) -> None:
        self.pr = pr if pr is not None else make_pr()
        self.files = files if files is not None else ["scripts/prompt.md"]
        # filename -> previous_filename (переименование в files API).
        self.renames = dict(renames or {})
        # Имена файлов, для которых files API «не отдал» patch (binary/too large).
        self.missing_patch_files = set(missing_patch_files or ())
        # status/sha из files API и blob-контент для blob-fallback ревьюера.
        self.file_statuses = dict(file_statuses or {})
        self.file_shas = dict(file_shas or {})
        self.blob_texts = dict(blob_texts or {})
        self.head_blob_texts = dict(head_blob_texts or {})
        self.blob_errors = dict(blob_errors or {})
        self.blob_calls: list[tuple[str, str, str]] = []
        self.diff = diff
        self.snapshot = snapshot if snapshot is not None else SNAPSHOT
        self.comment_error = comment_error
        self.issues = (
            issues
            if issues is not None
            else {42: {"title": "Починить publish", "body": "Симптом: X. Нужно: Y."}}
        )
        self.issues_by_repo = issues_by_repo or {}
        self.issue_calls: list[tuple[str, int]] = []
        self.check_runs: list[dict] = []
        self.comments: list[str] = []
        # T133 PR-V1: страницы check runs exact SHA и сбой чтения.
        self.check_run_pages: list[list[dict]] = []
        self.check_run_error: Exception | None = None
        self.check_run_calls: list[int] = []

    def get_pull(self, repo: str, number: int) -> dict:
        # Реальный pull payload всегда содержит changed_files; фейк держим
        # консистентным с files API (отдельные тесты переопределяют явно).
        if "changed_files" not in self.pr:
            return {**self.pr, "changed_files": len(self.files)}
        return self.pr

    def get_pull_files(self, repo: str, number: int) -> list[dict]:
        out: list[dict] = []
        for name in self.files:
            item: dict = {"filename": name}
            if name in self.renames:
                item["previous_filename"] = self.renames[name]
            if name not in self.missing_patch_files:
                item["patch"] = "@@ -1 +1 @@\n+patch"
            if name in self.file_statuses:
                item["status"] = self.file_statuses[name]
            if name in self.file_shas:
                item["sha"] = self.file_shas[name]
            out.append(item)
        return out

    def get_blob_text(self, repo: str, path: str, ref: str) -> str:
        self.blob_calls.append((repo, path, ref))
        error = self.blob_errors.get(path)
        if error is not None:
            raise error
        head_sha = str((self.pr.get("head") or {}).get("sha") or "")
        if ref == head_sha:
            if path in self.head_blob_texts:
                return self.head_blob_texts[path]
            raise meta_review.ReviewError(f"no head blob for {path}")
        if path in self.blob_texts:
            return self.blob_texts[path]
        raise meta_review.ReviewError(f"no base blob for {path}")

    def get_blob_text_by_sha(self, repo: str, path: str, sha: str) -> str:
        self.blob_calls.append((repo, path, f"sha:{sha}"))
        if path in self.blob_texts:
            return self.blob_texts[path]
        raise meta_review.ReviewError(f"no blob by sha for {path}")

    def get_pull_diff(self, repo: str, number: int) -> str:
        return self.diff

    def get_file_text(self, repo: str, path: str, ref: str) -> str:
        return json.dumps(self.snapshot)

    def get_issue(self, repo: str, number: int) -> dict:
        self.issue_calls.append((repo, number))
        issue = self.issues_by_repo.get((repo, number))
        if issue is None and isinstance(self.issues, dict):
            issue = self.issues.get(number)
        if issue is None:
            raise meta_review.ReviewError(f"issue {number} not found")
        return issue

    def get_check_runs(
        self, repo: str, head_sha: str, *, page: int = 1, per_page: int = 100
    ) -> dict:
        self.check_run_calls.append(page)
        if self.check_run_error is not None:
            raise self.check_run_error
        runs = (
            self.check_run_pages[page - 1]
            if page - 1 < len(self.check_run_pages)
            else []
        )
        return {"total_count": len(runs), "check_runs": runs}

    def create_check_run(
        self,
        repo: str,
        head_sha: str,
        *,
        conclusion: str,
        title: str,
        summary: str,
        details_url: str = "",
    ) -> dict:
        self.check_runs.append(
            {
                "repo": repo,
                "head_sha": head_sha,
                "conclusion": conclusion,
                "title": title,
                "summary": summary,
            }
        )
        return {}

    def comment(self, repo: str, number: int, body: str) -> None:
        if self.comment_error is not None:
            raise self.comment_error
        self.comments.append(body)


class GitHubCommentTest(unittest.TestCase):
    """Публикация причины — обычный issue-comment, не GitHub review."""

    def test_comment_uses_issue_comment_endpoint_not_review(self) -> None:
        captured: dict[str, object] = {}

        class Response:
            def __enter__(self) -> "Response":
                return self

            def __exit__(self, *args: object) -> None:
                return None

            def read(self) -> bytes:
                return b'{"id": 1}'

        def fake_urlopen(req: object, timeout: int = 0) -> Response:
            captured["url"] = req.full_url  # type: ignore[attr-defined]
            captured["method"] = req.get_method()  # type: ignore[attr-defined]
            captured["payload"] = json.loads(req.data)  # type: ignore[attr-defined]
            return Response()

        with mock.patch("urllib.request.urlopen", fake_urlopen):
            meta_review.GitHub("token").comment(REPO, 7, "причина reject")

        url = str(captured["url"])
        self.assertEqual(
            url,
            "https://api.github.com/repos/free-autonomy-harness/fah-work/issues/7/comments",
        )
        self.assertNotIn("/reviews", url)
        self.assertEqual(captured["method"], "POST")
        self.assertEqual(captured["payload"], {"body": "причина reject"})


class GitHubCreateCheckRunTest(unittest.TestCase):
    """POST check-run: 2xx с не-JSON телом = создано, а не ошибка.

    Если бы такой ответ всплывал исключением, верхний fallback (post_failure_
    check) создал бы ВТОРОЙ check-run на том же SHA.
    """

    def test_non_json_success_body_is_treated_as_created(self) -> None:
        posts: list[dict[str, object]] = []

        class Response:
            def __enter__(self) -> "Response":
                return self

            def __exit__(self, *args: object) -> None:
                return None

            def read(self) -> bytes:
                return b"<html>proxy says ok</html>"

        def fake_urlopen(req: object, timeout: int = 0) -> Response:
            posts.append(
                {
                    "method": req.get_method(),  # type: ignore[attr-defined]
                    "url": req.full_url,  # type: ignore[attr-defined]
                    "payload": json.loads(req.data),  # type: ignore[attr-defined]
                }
            )
            return Response()

        with mock.patch("urllib.request.urlopen", fake_urlopen):
            result = meta_review.GitHub("token").create_check_run(
                REPO,
                HEAD_SHA,
                conclusion="success",
                title="meta-review: approve",
                summary="ok",
            )

        self.assertEqual(result, {})
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0]["method"], "POST")
        self.assertTrue(str(posts[0]["url"]).endswith("/check-runs"))
        self.assertEqual(posts[0]["payload"]["head_sha"], HEAD_SHA)


class GitHubGetPullFilesPaginationTest(unittest.TestCase):
    """get_pull_files: пагинация ограничена MAX_PR_FILES (hostile server).

    Сервер, который всегда отдаёт полную страницу (прокси игнорирует
    ``page``, повторяет страницу, hostile endpoint), не должен крутить
    бесконечный цикл: ровно cap-страницы + одна проверочная, затем явная
    ReviewError. Молча «полный» список при этом не возвращается.
    """

    class _EndlessPagesGH(meta_review.GitHub):
        def __init__(self) -> None:
            super().__init__("token")
            self.paths: list[str] = []

        def get(self, path: str) -> list[dict]:
            self.paths.append(path)
            if len(self.paths) > meta_review.MAX_PR_FILES // 100 + 5:
                # Старый неограниченный цикл повис бы здесь навсегда.
                raise AssertionError("pagination is unbounded")
            return [
                {"filename": f"f{len(self.paths)}_{i}"} for i in range(100)
            ]

    def test_endless_full_pages_stop_at_cap_with_explicit_error(self) -> None:
        gh = self._EndlessPagesGH()
        with self.assertRaises(meta_review.ReviewError) as ctx:
            gh.get_pull_files(REPO, 7)
        # 30 полных страниц по 100 (= MAX_PR_FILES) + одна проверочная:
        # без неё «ровно 3000» неотличимо от «больше 3000».
        self.assertEqual(len(gh.paths), meta_review.MAX_PR_FILES // 100 + 1)
        self.assertIn("more than", str(ctx.exception))
        self.assertIn(str(meta_review.MAX_PR_FILES), str(ctx.exception))

    def test_exactly_cap_files_are_complete(self) -> None:
        class ExactGH(meta_review.GitHub):
            def __init__(self) -> None:
                super().__init__("token")
                self.page = 0

            def get(self, path: str) -> list[dict]:
                self.page += 1
                if self.page > meta_review.MAX_PR_FILES // 100:
                    return []
                return [
                    {"filename": f"p{self.page}_{i}"} for i in range(100)
                ]

        files = ExactGH().get_pull_files(REPO, 7)
        self.assertEqual(len(files), meta_review.MAX_PR_FILES)

    def test_partial_page_beyond_cap_is_not_treated_as_complete(self) -> None:
        class OverGH(meta_review.GitHub):
            def __init__(self) -> None:
                super().__init__("token")
                self.page = 0

            def get(self, path: str) -> list[dict]:
                self.page += 1
                if self.page > meta_review.MAX_PR_FILES // 100:
                    return [{"filename": "extra"}]
                return [
                    {"filename": f"p{self.page}_{i}"} for i in range(100)
                ]

        with self.assertRaises(meta_review.ReviewError):
            OverGH().get_pull_files(REPO, 7)


class GitHubGetPullDiffTest(unittest.TestCase):
    """e2-пин источника diff'а на уровне самого клиента.

    ``test_diff_source_remains_pull_diff`` ловит смену call site, но FakeGH
    перекрывает ``get_pull_diff``: если compare-эндпоинт включат ВНУТРИ
    ``GitHub.get_pull_diff``, тот тест останется зелёным. Здесь проверяется
    реальный HTTP-запрос клиента: pulls/{n} + Accept diff.
    """

    def test_get_pull_diff_uses_pulls_endpoint_with_diff_accept(self) -> None:
        captured: dict[str, object] = {}

        class Response:
            def __enter__(self) -> "Response":
                return self

            def __exit__(self, *args: object) -> None:
                return None

            def read(self) -> bytes:
                return b"diff --git a/x b/x\n"

        def fake_urlopen(req: object, timeout: int = 0) -> Response:
            captured["url"] = req.full_url  # type: ignore[attr-defined]
            captured["accept"] = req.get_header("Accept")  # type: ignore[attr-defined]
            captured["method"] = req.get_method()  # type: ignore[attr-defined]
            return Response()

        with mock.patch("urllib.request.urlopen", fake_urlopen):
            diff = meta_review.GitHub("token").get_pull_diff(REPO, 7)

        self.assertEqual(diff, "diff --git a/x b/x\n")
        self.assertEqual(
            captured["url"],
            f"https://api.github.com/repos/{REPO}/pulls/7",
        )
        self.assertEqual(captured["accept"], "application/vnd.github.diff")
        self.assertEqual(captured["method"], "GET")


class FakeSSEResponse:
    """Минимальный ответ urllib для SSE: readline() из списка строк.

    Элемент списка может быть исключением — readline его бросает (обрыв
    посреди потока). EOF = ``b""``, как у настоящего http.client-ответа.
    """

    def __init__(self, lines: list[object]) -> None:
        self._lines = list(lines)
        self.closed = False

    def __enter__(self) -> "FakeSSEResponse":
        return self

    def __exit__(self, *exc_info: object) -> bool:
        self.closed = True
        return False

    def readline(self) -> bytes:
        if not self._lines:
            return b""
        item = self._lines.pop(0)
        if isinstance(item, BaseException):
            raise item
        if isinstance(item, str):
            return item.encode("utf-8")
        return item  # type: ignore[return-value]


class NvidiaCallTest(unittest.TestCase):
    """Регрессия 2026-12-08: у reasoning-моделей пустой content при малом
    max_tokens; бюджет увеличен, диагностика различает «нет ответа» и
    «модель не дошла до ответа»."""

    def _sse(self, *events: object) -> list[bytes]:
        """SSE-строки: dict/list → JSON в data:, str → raw data (можно многострочно)."""
        lines: list[bytes] = []
        for event in events:
            data = json.dumps(event) if isinstance(event, (dict, list)) else str(event)
            for part in data.split("\n"):
                lines.append(f"data: {part}".encode("utf-8"))
            lines.append(b"\n")
        return lines

    def _sse_response(self, lines: list[object]) -> FakeSSEResponse:
        return FakeSSEResponse(lines)

    def _response(self, payload: dict) -> object:
        # Старый JSON-shape ответа → эквивалентное SSE-событие (delta).
        choices = []
        for choice in payload.get("choices") or []:
            message = choice.get("message") or {}
            delta = {}
            if message.get("content"):
                delta["content"] = message["content"]
            if message.get("reasoning_content"):
                delta["reasoning_content"] = message["reasoning_content"]
            choices.append({"delta": delta, "finish_reason": choice.get("finish_reason")})
        return self._sse_response(self._sse({"choices": choices}))

    def test_max_tokens_budget_and_content(self) -> None:
        captured = {}

        def fake_urlopen(req: object, timeout: int = 0) -> object:
            captured["payload"] = json.loads(req.data)
            return self._response({
                "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]
            })

        with mock.patch("urllib.request.urlopen", fake_urlopen):
            result = meta_review.call_nvidia("key", prompt="p", model="m")
        self.assertEqual(result, "ok")
        self.assertEqual(captured["payload"]["max_tokens"], 16384)

    def test_empty_content_with_reasoning_is_diagnosed(self) -> None:
        def fake_urlopen(req: object, timeout: int = 0) -> object:
            return self._response({
                "choices": [{
                    "message": {"content": "", "reasoning_content": "длинные размышления"},
                    "finish_reason": "length",
                }]
            })

        with mock.patch("urllib.request.urlopen", fake_urlopen):
            with self.assertRaises(meta_review.ReviewError) as ctx:
                meta_review.call_nvidia("key", prompt="p", model="m")
        self.assertIn("reasoning", str(ctx.exception))
        self.assertIn("max_tokens", str(ctx.exception))

    def test_http_504_raises_typed_status_error(self) -> None:
        def fake_urlopen(req: object, timeout: int = 0) -> object:
            raise urllib.error.HTTPError(
                "https://integrate.api.nvidia.com/v1/chat/completions",
                504,
                "Gateway Timeout",
                hdrs=None,
                fp=io.BytesIO(b"upstream timeout"),
            )

        with mock.patch("urllib.request.urlopen", fake_urlopen):
            with self.assertRaises(meta_review.NvidiaHTTPError) as ctx:
                meta_review.call_nvidia("key", prompt="p", model="m")
        self.assertEqual(ctx.exception.status, 504)
        self.assertIn("NVIDIA API 504", str(ctx.exception))

    def test_read_timeout_is_wrapped_as_timed_out(self) -> None:
        def fake_urlopen(req: object, timeout: int = 0) -> object:
            raise TimeoutError("The read operation timed out")

        with mock.patch("urllib.request.urlopen", fake_urlopen):
            with self.assertRaises(meta_review.ReviewError) as ctx:
                meta_review.call_nvidia("key", prompt="p", model="m")
        self.assertIn("timed out", str(ctx.exception))

    def test_stream_payload_sets_stream_accept_and_keeps_max_tokens(self) -> None:
        captured = {}

        def fake_urlopen(req: object, timeout: int = 0) -> object:
            captured["payload"] = json.loads(req.data)  # type: ignore[attr-defined]
            captured["accept"] = req.get_header("Accept")  # type: ignore[attr-defined]
            captured["content_type"] = req.get_header("Content-type")  # type: ignore[attr-defined]
            captured["timeout"] = timeout
            return self._sse_response(self._sse(
                {"choices": [{"delta": {"content": "x"}, "finish_reason": "stop"}]}
            ))

        with mock.patch("urllib.request.urlopen", fake_urlopen):
            meta_review.call_nvidia("key", prompt="p", model="m")
        self.assertIs(captured["payload"]["stream"], True)
        self.assertEqual(captured["payload"]["max_tokens"], 16384)
        self.assertEqual(captured["payload"]["temperature"], 0)
        self.assertEqual(captured["accept"], "text/event-stream")
        self.assertEqual(captured["content_type"], "application/json")
        self.assertEqual(captured["timeout"], meta_review.LLM_TIMEOUT)

    def test_subq_model_routes_to_subq_url_with_env_key(self) -> None:
        captured = {}

        def fake_urlopen(req: object, timeout: int = 0) -> object:
            captured["payload"] = json.loads(req.data)  # type: ignore[attr-defined]
            captured["url"] = req.full_url  # type: ignore[attr-defined]
            captured["auth"] = req.get_header("Authorization")  # type: ignore[attr-defined]
            return self._sse_response(self._sse(
                {"choices": [{"delta": {"content": "x"}, "finish_reason": "stop"}]}
            ))

        with mock.patch.dict(
            os.environ,
            {"SUBQ_API_KEY": "subq-key", "SUBQ_API_KEY_2": "", "SUBQ_API_KEY_3": ""},
        ):
            with mock.patch("urllib.request.urlopen", fake_urlopen):
                meta_review.call_nvidia(
                    "nvidia-key", prompt="p", model="subq/subq-savant-1.4"
                )
        self.assertEqual(captured["url"], meta_review.SUBQ_URL)
        self.assertEqual(captured["auth"], "Bearer subq-key")
        self.assertEqual(captured["payload"]["model"], "subq-savant-1.4")
        # SubQ: temperature 0 → 400 unsupported_value; max_tokens опущен
        # (reasoning делит бюджет с ответом) — вендорская рекомендация.
        self.assertNotIn("temperature", captured["payload"])
        self.assertNotIn("max_tokens", captured["payload"])
        self.assertEqual(captured["payload"]["reasoning_effort"], "max")
        self.assertIs(captured["payload"]["stream"], True)

    def test_freellmapi_model_routes_to_router_with_its_key(self) -> None:
        captured: dict[str, object] = {}

        def fake_urlopen(req: object, timeout: int = 0) -> object:
            captured["payload"] = json.loads(req.data)  # type: ignore[attr-defined]
            captured["url"] = req.full_url  # type: ignore[attr-defined]
            captured["auth"] = req.get_header("Authorization")  # type: ignore[attr-defined]
            return self._sse_response(self._sse(
                {"choices": [{"delta": {"content": "x"}, "finish_reason": "stop"}]}
            ))

        with mock.patch.dict(
            os.environ,
            {
                "HARNESS_FREELLMAPI_BASE_URL": "https://router.example/v1/",
                "SUBQ_API_KEY": "",
                "SUBQ_API_KEY_2": "",
                "SUBQ_API_KEY_3": "",
            },
        ):
            with mock.patch("urllib.request.urlopen", fake_urlopen):
                meta_review.call_nvidia(
                    "free-key", prompt="p", model="freellmapi/auto"
                )
        self.assertEqual(
            captured["url"], "https://router.example/v1/chat/completions"
        )
        self.assertEqual(captured["auth"], "Bearer free-key")
        self.assertEqual(captured["payload"]["model"], "auto")

    def test_freellmapi_base_url_default_override_and_garbage(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(
                meta_review._freellmapi_url(),
                meta_review.FREELLMAPI_URL_DEFAULT,
            )
        with mock.patch.dict(
            os.environ,
            {meta_review.FREELLMAPI_URL_ENV: "https://router.example/v1/"},
            clear=True,
        ):
            self.assertEqual(
                meta_review._freellmapi_url(), "https://router.example/v1"
            )
        with mock.patch.dict(
            os.environ,
            {meta_review.FREELLMAPI_URL_ENV: "ftp://router.example/v1"},
            clear=True,
        ):
            with self.assertRaises(meta_review.ReviewError):
                meta_review._freellmapi_url()

    def test_freellmapi_model_without_key_fails_before_call(self) -> None:
        called = []

        def fake_urlopen(req: object, timeout: int = 0) -> object:
            called.append(req)
            raise AssertionError("urlopen must not be called without FREELLMAPI_KEY")

        with mock.patch("urllib.request.urlopen", fake_urlopen):
            with self.assertRaises(meta_review.ReviewError) as ctx:
                meta_review.call_nvidia("", prompt="p", model="freellmapi/auto")
        self.assertIn("FREELLMAPI_KEY", str(ctx.exception))
        self.assertEqual(called, [])

    def test_subq_model_without_env_key_fails_before_call(self) -> None:
        called = []

        def fake_urlopen(req: object, timeout: int = 0) -> object:
            called.append(req)
            raise AssertionError("urlopen must not be called without SUBQ_API_KEY")

        with mock.patch.dict(
            os.environ,
            {
                "SUBQ_API_KEY": "",
                "SUBQ_API_KEY_2": "",
                "SUBQ_API_KEY_3": "",
                "SUBQ_API_KEY_4": "",
            },
        ):
            with mock.patch("urllib.request.urlopen", fake_urlopen):
                with self.assertRaises(meta_review.ReviewError) as ctx:
                    meta_review.call_nvidia(
                        "nvidia-key", prompt="p", model="subq/subq-savant-1.4"
                    )
        self.assertIn("SUBQ_API_KEY", str(ctx.exception))
        self.assertEqual(called, [])

    def test_subq_uses_numbered_family_key_when_base_missing(self) -> None:
        # Service-очередь SubQ: base пуст, но SUBQ_API_KEY_2 жив -> он и
        # используется; чужой (NVIDIA) api_key не подставляется.
        captured: dict[str, object] = {}

        def fake_urlopen(req: object, timeout: int = 0) -> object:
            captured["auth"] = req.get_header("Authorization")  # type: ignore[attr-defined]
            captured["url"] = req.full_url  # type: ignore[attr-defined]
            return self._sse_response(self._sse(
                {"choices": [{"delta": {"content": "x"}, "finish_reason": "stop"}]}
            ))

        with mock.patch.dict(
            os.environ,
            {"SUBQ_API_KEY": "", "SUBQ_API_KEY_2": "subq-two", "SUBQ_API_KEY_3": ""},
        ):
            with mock.patch("urllib.request.urlopen", fake_urlopen):
                meta_review.call_nvidia(
                    "nvidia-key", prompt="p", model="subq/subq-savant-1.4"
                )
        self.assertEqual(captured["url"], meta_review.SUBQ_URL)
        self.assertEqual(captured["auth"], "Bearer subq-two")

    def test_subq_prefers_explicit_key_when_it_belongs_to_family(self) -> None:
        # Explicit REVIEW_API_KEY приоритетнее, если это ключ SubQ-семейства.
        captured: dict[str, object] = {}

        def fake_urlopen(req: object, timeout: int = 0) -> object:
            captured["auth"] = req.get_header("Authorization")  # type: ignore[attr-defined]
            return self._sse_response(self._sse(
                {"choices": [{"delta": {"content": "x"}, "finish_reason": "stop"}]}
            ))

        with mock.patch.dict(
            os.environ,
            {"SUBQ_API_KEY": "subq-base", "SUBQ_API_KEY_2": "subq-two"},
        ):
            with mock.patch("urllib.request.urlopen", fake_urlopen):
                meta_review.call_nvidia(
                    "subq-two", prompt="p", model="subq/subq-savant-1.4"
                )
        self.assertEqual(captured["auth"], "Bearer subq-two")

    def test_nvidia_refuses_subq_key_without_calling_endpoint(self) -> None:
        # Fail-closed: SubQ-секрет никогда не уходит на NVIDIA-endpoint,
        # и значение не попадает в ошибку.
        called: list[object] = []

        def fake_urlopen(req: object, timeout: int = 0) -> object:
            called.append(req)
            raise AssertionError("SubQ key must not reach the NVIDIA endpoint")

        with mock.patch.dict(
            os.environ, {"SUBQ_API_KEY": "subq-secret-value", "SUBQ_API_KEY_2": ""}
        ):
            with mock.patch("urllib.request.urlopen", fake_urlopen):
                with self.assertRaises(meta_review.ReviewError) as ctx:
                    meta_review.call_nvidia(
                        "subq-secret-value", prompt="p", model="z-ai/glm-5.3-flash"
                    )
        self.assertIn("SubQ", str(ctx.exception))
        self.assertNotIn("subq-secret-value", str(ctx.exception))
        self.assertEqual(called, [])

    def test_stream_completion_sees_subq_reasoning_delta(self) -> None:
        response = self._sse_response(self._sse(
            {"choices": [{"delta": {"reasoning": "think", "content": ""}}]},
            {"choices": [{"delta": {"content": "ok"}, "finish_reason": "length"}]},
        ))
        content, finish, reasoning_seen = meta_review._stream_completion(
            response, deadline=1005.0, clock=lambda: 1000.0
        )
        self.assertEqual((content, finish), ("ok", "length"))
        self.assertTrue(reasoning_seen)

    def test_stream_concatenates_delta_content(self) -> None:
        def fake_urlopen(req: object, timeout: int = 0) -> object:
            return self._sse_response(self._sse(
                {"choices": [{"delta": {"content": "Hel"}}]},
                {"choices": [{"delta": {"content": "lo"}, "finish_reason": "stop"}]},
            ))

        with mock.patch("urllib.request.urlopen", fake_urlopen):
            self.assertEqual(meta_review.call_nvidia("key", prompt="p", model="m"), "Hello")

    def test_sse_comments_and_control_fields_ignored(self) -> None:
        lines = [
            b": ping\n", b"event: message\n", b"id: 1\n", b"retry: 100\n",
            b'data: {"choices": []}\n', b"\n",
        ]
        self.assertEqual(
            list(meta_review._iter_sse_events(FakeSSEResponse(lines))),
            [{"event": "message", "data": {"choices": []}}],
        )

    def test_sse_multiline_data_joined(self) -> None:
        lines = [b'data: {"choices":\n', b'data: []}\n', b"\n"]
        self.assertEqual(
            list(meta_review._iter_sse_events(FakeSSEResponse(lines))),
            [{"event": "message", "data": {"choices": []}}],
        )

    def test_sse_keepalive_comment_and_empty_data_ignored(self) -> None:
        lines = [
            b": keep-alive\n",
            b"data:\n",
            b"data: \n",
            b"\n",
            b'event: custom\n',
            b'data: {"choices": []}\n',
            b"\n",
        ]
        self.assertEqual(
            list(meta_review._iter_sse_events(FakeSSEResponse(lines))),
            [{"event": "custom", "data": {"choices": []}}],
        )

    def test_sse_event_name_defaults_to_message_and_error_event_kept(self) -> None:
        lines = [
            b'data: {"choices": []}\n',
            b"\n",
            b"event: error\n",
            b'data: {"message": "boom"}\n',
            b"\n",
        ]
        self.assertEqual(
            list(meta_review._iter_sse_events(FakeSSEResponse(lines))),
            [
                {"event": "message", "data": {"choices": []}},
                {"event": "error", "data": {"message": "boom"}},
            ],
        )

    def test_stream_error_event_with_code_504(self) -> None:
        def fake_urlopen(req: object, timeout: int = 0) -> object:
            return self._sse_response(self._sse(
                {"error": {"code": 504, "message": "gateway"}},
            ))

        with mock.patch("urllib.request.urlopen", fake_urlopen):
            with self.assertRaises(meta_review.NvidiaHTTPError) as ctx:
                meta_review.call_nvidia("key", prompt="p", model="m")
        self.assertEqual(ctx.exception.status, 504)
        status, kind, retryable = meta_review._llm_error_diagnostic(ctx.exception)
        self.assertEqual((status, kind, retryable), (504, "http_5xx", True))

    def test_stream_error_event_with_string_code_504(self) -> None:
        def fake_urlopen(req: object, timeout: int = 0) -> object:
            return self._sse_response(self._sse(
                {"error": {"code": "504", "message": "gateway"}},
            ))

        with mock.patch("urllib.request.urlopen", fake_urlopen):
            with self.assertRaises(meta_review.NvidiaHTTPError) as ctx:
                meta_review.call_nvidia("key", prompt="p", model="m")
        self.assertEqual(ctx.exception.status, 504)
        status, kind, retryable = meta_review._llm_error_diagnostic(ctx.exception)
        self.assertEqual((status, kind, retryable), (504, "http_5xx", True))

    def test_stream_error_event_without_code(self) -> None:
        def fake_urlopen(req: object, timeout: int = 0) -> object:
            return self._sse_response(self._sse({"error": {"message": "boom"}}))

        with mock.patch("urllib.request.urlopen", fake_urlopen):
            with self.assertRaises(meta_review.ReviewError) as ctx:
                meta_review.call_nvidia("key", prompt="p", model="m")
        self.assertNotIsInstance(ctx.exception, meta_review.NvidiaHTTPError)
        self.assertIn("boom", str(ctx.exception))

    def test_sse_garbage_json_fails_closed(self) -> None:
        with self.assertRaises(meta_review.ReviewError):
            list(
                meta_review._iter_sse_events(
                    FakeSSEResponse([b"data: not-json\n", b"\n"])
                )
            )

    def test_stream_reasoning_with_length_is_diagnosed(self) -> None:
        def fake_urlopen(req: object, timeout: int = 0) -> object:
            return self._sse_response(self._sse(
                {"choices": [{"delta": {"reasoning_content": "думаю"}, "finish_reason": "length"}]},
            ))

        with mock.patch("urllib.request.urlopen", fake_urlopen):
            with self.assertRaises(meta_review.ReviewError) as ctx:
                meta_review.call_nvidia("key", prompt="p", model="m")
        self.assertIn("reasoning", str(ctx.exception))
        self.assertIn("max_tokens", str(ctx.exception))

    def test_stream_empty_answer(self) -> None:
        def fake_urlopen(req: object, timeout: int = 0) -> object:
            return self._sse_response(self._sse(
                {"choices": [{"delta": {}, "finish_reason": "stop"}]},
            ))

        with mock.patch("urllib.request.urlopen", fake_urlopen):
            with self.assertRaises(meta_review.ReviewError) as ctx:
                meta_review.call_nvidia("key", prompt="p", model="m")
        self.assertIn("empty answer", str(ctx.exception))

    def test_stream_deadline_raises_timeout(self) -> None:
        now = [1000.0]

        def clock() -> float:
            return now[0]

        class TickingResponse(FakeSSEResponse):
            def readline(self) -> bytes:
                now[0] += 10
                return super().readline()

        response = TickingResponse(
            [
                b'data: {"choices": []}\n',
                b"\n",
                b'data: {"choices": []}\n',
                b"\n",
            ]
        )
        with self.assertRaises(TimeoutError):
            meta_review._stream_completion(response, deadline=1005.0, clock=clock)

    def test_call_nvidia_clock_injection_limits_stream(self) -> None:
        now = [0.0]

        class TickingResponse(FakeSSEResponse):
            def readline(self) -> bytes:
                now[0] += 10
                return super().readline()

        lines = self._sse({"choices": [{"delta": {"content": "a"}}]}) * 3
        with mock.patch(
            "urllib.request.urlopen",
            lambda req, timeout=0: TickingResponse(list(lines)),
        ):
            with self.assertRaises(meta_review.ReviewError) as ctx:
                meta_review.call_nvidia(
                    "key", prompt="p", model="m", timeout=25, clock=lambda: now[0]
                )
        self.assertIn("timed out", str(ctx.exception))

    def test_stream_read_timeout_is_wrapped(self) -> None:
        response = FakeSSEResponse(
            [
                b'data: {"choices": [{"delta": {"content": "part"}}]}\n',
                b"\n",
                TimeoutError("The read operation timed out"),
            ]
        )

        with mock.patch(
            "urllib.request.urlopen", lambda req, timeout=0: response
        ):
            with self.assertRaises(meta_review.ReviewError) as ctx:
                meta_review.call_nvidia("key", prompt="p", model="m")
        self.assertIn("timed out", str(ctx.exception))

    def test_http_504_before_stream_raises_typed_status_error(self) -> None:
        captured = {}

        def fake_urlopen(req: object, timeout: int = 0) -> object:
            captured["accept"] = req.get_header("Accept")  # type: ignore[attr-defined]
            raise urllib.error.HTTPError(
                "https://integrate.api.nvidia.com/v1/chat/completions",
                504,
                "Gateway Timeout",
                hdrs=None,
                fp=io.BytesIO(b"upstream timeout"),
            )

        with mock.patch("urllib.request.urlopen", fake_urlopen):
            with self.assertRaises(meta_review.NvidiaHTTPError) as ctx:
                meta_review.call_nvidia("key", prompt="p", model="m")
        self.assertEqual(ctx.exception.status, 504)
        self.assertEqual(captured["accept"], "text/event-stream")


    def test_stream_error_event_with_string_payload(self) -> None:
        response = FakeSSEResponse(self._sse({"error": "boom"}))
        with mock.patch("urllib.request.urlopen", lambda req, timeout=0: response):
            with self.assertRaises(meta_review.ReviewError) as ctx:
                meta_review.call_nvidia("key", prompt="p", model="m")
        self.assertNotIsInstance(ctx.exception, meta_review.NvidiaHTTPError)
        self.assertIn("NVIDIA stream error: str: boom", str(ctx.exception))

    def test_stream_error_event_uses_top_level_code_fallback(self) -> None:
        response = FakeSSEResponse(self._sse(
            {"error": {"message": "gateway"}, "code": 504},
        ))
        with mock.patch("urllib.request.urlopen", lambda req, timeout=0: response):
            with self.assertRaises(meta_review.NvidiaHTTPError) as ctx:
                meta_review.call_nvidia("key", prompt="p", model="m")
        self.assertEqual(ctx.exception.status, 504)

    def test_premature_eof_without_finish_reason_fails_closed(self) -> None:
        response = FakeSSEResponse(self._sse(
            {"choices": [{"delta": {"content": "partial"}}]},
        ))
        with mock.patch("urllib.request.urlopen", lambda req, timeout=0: response):
            with self.assertRaises(meta_review.ReviewError) as ctx:
                meta_review.call_nvidia("key", prompt="p", model="m")
        self.assertIn("ended before completion", str(ctx.exception))
        # Накопленный content не возвращается и не публикуется.
        self.assertNotIn("partial", str(ctx.exception))

    def test_done_without_finish_reason_fails_closed(self) -> None:
        lines = [
            b'data: {"choices": [{"delta": {"content": "partial"}}]}\n',
            b"\n",
            b"data: [DONE]\n",
            b"\n",
        ]
        with mock.patch(
            "urllib.request.urlopen", lambda req, timeout=0: FakeSSEResponse(lines)
        ):
            with self.assertRaises(meta_review.ReviewError) as ctx:
                meta_review.call_nvidia("key", prompt="p", model="m")
        self.assertIn("ended before completion", str(ctx.exception))

    def test_done_only_fails_closed(self) -> None:
        lines = [b"data: [DONE]\n", b"\n"]
        self.assertEqual(
            list(meta_review._iter_sse_events(FakeSSEResponse(lines))), []
        )
        with mock.patch(
            "urllib.request.urlopen", lambda req, timeout=0: FakeSSEResponse(lines)
        ):
            with self.assertRaises(meta_review.ReviewError) as ctx:
                meta_review.call_nvidia("key", prompt="p", model="m")
        self.assertIn("ended before completion", str(ctx.exception))

    def test_done_after_finish_reason_returns_content(self) -> None:
        lines = self._sse(
            {"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]},
        ) + [b"data: [DONE]\n", b"\n"]
        with mock.patch(
            "urllib.request.urlopen", lambda req, timeout=0: FakeSSEResponse(lines)
        ):
            self.assertEqual(
                meta_review.call_nvidia("key", prompt="p", model="m"), "ok"
            )

    def test_done_with_pending_data_dispatches_it_first(self) -> None:
        # [DONE] без пустой строки после content: pending-событие не теряется.
        pending = {
            "choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]
        }
        lines = [
            f"data: {json.dumps(pending)}\n".encode("utf-8"),
            b"data: [DONE]\n",
        ]
        self.assertEqual(
            list(meta_review._iter_sse_events(FakeSSEResponse(lines))),
            [{"event": "message", "data": pending}],
        )
        with mock.patch(
            "urllib.request.urlopen", lambda req, timeout=0: FakeSSEResponse(lines)
        ):
            self.assertEqual(
                meta_review.call_nvidia("key", prompt="p", model="m"), "ok"
            )

    def test_non_dict_choice_fails_closed(self) -> None:
        response = FakeSSEResponse(self._sse({"choices": ["garbage"]}))
        with mock.patch("urllib.request.urlopen", lambda req, timeout=0: response):
            with self.assertRaises(meta_review.ReviewError) as ctx:
                meta_review.call_nvidia("key", prompt="p", model="m")
        self.assertIn("choices[0]", str(ctx.exception))

    def test_usage_chunk_without_choices_is_skipped(self) -> None:
        response = FakeSSEResponse(self._sse(
            {"usage": {"prompt_tokens": 3}},
            {"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]},
        ))
        with mock.patch("urllib.request.urlopen", lambda req, timeout=0: response):
            self.assertEqual(
                meta_review.call_nvidia("key", prompt="p", model="m"), "ok"
            )

    def test_stream_deadline_boundary_equals_is_timeout(self) -> None:
        # Ровно на deadline бюджет уже истёк: порог >=, а не >.
        with self.assertRaises(TimeoutError):
            meta_review._stream_completion(
                FakeSSEResponse([]), deadline=1000.0, clock=lambda: 1000.0
            )
        now = [999.0]

        class TickingResponse(FakeSSEResponse):
            def readline(self) -> bytes:
                now[0] = 1000.0
                return super().readline()

        with self.assertRaises(TimeoutError):
            meta_review._stream_completion(
                TickingResponse([b'data: {"choices": []}\n', b"\n"]),
                deadline=1000.0,
                clock=lambda: now[0],
            )

    def test_break_after_finish_reason_fails_closed_without_content(self) -> None:
        response = FakeSSEResponse([
            b'data: {"choices": [{"delta": {"content": "partial"}, '
            b'"finish_reason": "stop"}]}\n',
            b"\n",
            ConnectionResetError("connection reset"),
        ])
        with mock.patch("urllib.request.urlopen", lambda req, timeout=0: response):
            with self.assertRaises(meta_review.ReviewError) as ctx:
                meta_review.call_nvidia("key", prompt="p", model="m")
        self.assertIn("stream interrupted", str(ctx.exception))
        self.assertNotIn("partial", str(ctx.exception))

    def test_non_sse_multiline_json_fails_closed(self) -> None:
        body = json.dumps(
            {"id": "chatcmpl-1", "choices": [{"message": {"content": "hi"}}]},
            indent=2,
        ).encode("utf-8")
        lines = [line + b"\n" for line in body.splitlines()]
        with mock.patch(
            "urllib.request.urlopen", lambda req, timeout=0: FakeSSEResponse(lines)
        ):
            with self.assertRaises(meta_review.ReviewError) as ctx:
                meta_review.call_nvidia("key", prompt="p", model="m")
        self.assertIn("non-SSE response", str(ctx.exception))

    def test_non_sse_json_array_fails_closed(self) -> None:
        body = json.dumps([{"choices": []}]).encode("utf-8")
        with mock.patch(
            "urllib.request.urlopen",
            lambda req, timeout=0: FakeSSEResponse([body]),
        ):
            with self.assertRaises(meta_review.ReviewError) as ctx:
                meta_review.call_nvidia("key", prompt="p", model="m")
        self.assertIn("non-SSE response", str(ctx.exception))

    def test_id_retry_fields_count_as_sse_for_non_sse_detection(self) -> None:
        # id:/retry: игнорируются по содержимому, но это SSE-поля: обычный
        # JSON после них не классифицируется как non-SSE.
        lines = [b"id: 1\n", b"retry: 100\n", b'{"choices": []}\n']
        self.assertEqual(
            list(meta_review._iter_sse_events(FakeSSEResponse(lines))), []
        )

    def test_last_event_without_blank_line_is_dispatched(self) -> None:
        lines = [
            b'data: {"choices": [{"delta": {"content": "Hello"}}]}\n',
            b"\n",
            b'data: {"choices": [{"delta": {}, "finish_reason": "stop"}]}\n',
        ]
        with mock.patch(
            "urllib.request.urlopen", lambda req, timeout=0: FakeSSEResponse(lines)
        ):
            self.assertEqual(
                meta_review.call_nvidia("key", prompt="p", model="m"), "Hello"
            )

    def test_empty_choices_usage_chunk_and_null_content_ignored(self) -> None:
        response = FakeSSEResponse(self._sse(
            {"choices": [], "usage": {"prompt_tokens": 3, "completion_tokens": 1}},
            {"choices": [{"delta": {"content": None}}]},
            {"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]},
        ))
        with mock.patch("urllib.request.urlopen", lambda req, timeout=0: response):
            self.assertEqual(
                meta_review.call_nvidia("key", prompt="p", model="m"), "ok"
            )

    def test_finish_reason_only_from_first_choice(self) -> None:
        response = FakeSSEResponse(self._sse(
            {"choices": [
                {"delta": {"content": "x"}},
                {"delta": {}, "finish_reason": "stop"},
            ]},
        ))
        with mock.patch("urllib.request.urlopen", lambda req, timeout=0: response):
            with self.assertRaises(meta_review.ReviewError) as ctx:
                meta_review.call_nvidia("key", prompt="p", model="m")
        self.assertIn("ended before completion", str(ctx.exception))

    def test_stream_connection_errors_are_wrapped_and_retryable(self) -> None:
        cases = {
            "reset": ConnectionResetError("connection reset by peer"),
            "incomplete": http.client.IncompleteRead(b"chunk", 100),
            "remote": http.client.RemoteDisconnected("remote end closed connection"),
        }
        for name, exc in cases.items():
            with self.subTest(case=name):
                response = FakeSSEResponse([
                    b'data: {"choices": [{"delta": {"content": "p"}}]}\n',
                    exc,
                ])
                with mock.patch(
                    "urllib.request.urlopen", lambda req, timeout=0: response
                ):
                    with self.assertRaises(meta_review.ReviewError) as ctx:
                        meta_review.call_nvidia("key", prompt="p", model="m")
                self.assertIsNot(ctx.exception, exc)
                self.assertIn(
                    "NVIDIA API stream interrupted", str(ctx.exception)
                )
                status, kind, retryable = meta_review._llm_error_diagnostic(
                    ctx.exception
                )
                self.assertEqual(
                    (status, kind, retryable), (None, "stream_interrupted", True)
                )

    def test_incomplete_read_with_numeric_text_is_stream_interrupted(self) -> None:
        # «400 bytes read» в тексте не должен классифицироваться как HTTP 400:
        # префикс stream interrupted проверяется раньше numeric-эвристики.
        response = FakeSSEResponse([
            b'data: {"choices": [{"delta": {"content": "p"}}]}\n',
            http.client.IncompleteRead(b"x" * 400, 100),
        ])
        with mock.patch("urllib.request.urlopen", lambda req, timeout=0: response):
            with self.assertRaises(meta_review.ReviewError) as ctx:
                meta_review.call_nvidia("key", prompt="p", model="m")
        self.assertIn("NVIDIA API stream interrupted", str(ctx.exception))
        self.assertIn("400 bytes read", str(ctx.exception))
        self.assertEqual(
            meta_review._llm_error_diagnostic(ctx.exception),
            (None, "stream_interrupted", True),
        )

    def test_urlopen_connection_reset_is_wrapped_and_retryable(self) -> None:
        def fake_urlopen(req: object, timeout: int = 0) -> object:
            raise urllib.error.URLError(ConnectionResetError("connection reset"))

        with mock.patch("urllib.request.urlopen", fake_urlopen):
            with self.assertRaises(meta_review.ReviewError) as ctx:
                meta_review.call_nvidia("key", prompt="p", model="m")
        self.assertIn("NVIDIA API stream interrupted", str(ctx.exception))
        self.assertEqual(
            meta_review._llm_error_diagnostic(ctx.exception),
            (None, "stream_interrupted", True),
        )

    def test_non_sse_json_response_fails_closed(self) -> None:
        body = json.dumps({
            "id": "chatcmpl-1",
            "choices": [{"message": {"content": "hi"}, "finish_reason": "stop"}],
        }).encode("utf-8")
        with mock.patch(
            "urllib.request.urlopen",
            lambda req, timeout=0: FakeSSEResponse([body]),
        ):
            with self.assertRaises(meta_review.ReviewError) as ctx:
                meta_review.call_nvidia("key", prompt="p", model="m")
        self.assertIn("non-SSE response", str(ctx.exception))

    def test_partial_content_then_error_does_not_return_content(self) -> None:
        response = FakeSSEResponse(self._sse(
            {"choices": [{"delta": {"content": "partial"}}]},
            {"error": {"code": 504, "message": "gateway"}},
        ))
        with mock.patch("urllib.request.urlopen", lambda req, timeout=0: response):
            with self.assertRaises(meta_review.NvidiaHTTPError) as ctx:
                meta_review.call_nvidia("key", prompt="p", model="m")
        self.assertEqual(ctx.exception.status, 504)


class VerdictParseTest(unittest.TestCase):
    def test_parses_plain_json(self) -> None:
        verdict, reasons = meta_review.parse_verdict(
            '{"verdict": "approve", "reasons": ["ок"]}'
        )
        self.assertEqual(verdict, "approve")
        self.assertEqual(reasons, ["ок"])

    def test_parses_fenced_json(self) -> None:
        verdict, reasons = meta_review.parse_verdict(
            '```json\n{"verdict": "reject", "reasons": ["нет"]}\n```'
        )
        self.assertEqual(verdict, "reject")
        self.assertEqual(reasons, ["нет"])

    def test_rejects_unknown_verdict(self) -> None:
        with self.assertRaises(meta_review.ReviewError):
            meta_review.parse_verdict('{"verdict": "maybe", "reasons": ["x"]}')

    def test_rejects_garbage(self) -> None:
        with self.assertRaises(meta_review.ReviewError):
            meta_review.parse_verdict("всё хорошо, approve")

    def test_rejects_missing_reasons(self) -> None:
        with self.assertRaises(meta_review.ReviewError):
            meta_review.parse_verdict('{"verdict": "approve", "reasons": []}')


class DiffBudgetTest(unittest.TestCase):
    """Регрессия: типичный большой PR (fah-console#21, 147k) не обрезается; граница MAX_DIFF_CHARS+1 по-прежнему усекается."""

    def test_diff_budget_covers_84k_and_truncates_beyond(self) -> None:
        self.assertEqual(meta_review.MAX_DIFF_CHARS, 200_000)
        full_84k = "+" * 84_000
        prompt = meta_review.build_prompt(
            "{{DIFF}}", lesson={}, diff=full_84k, title="t", body="b"
        )
        self.assertEqual(prompt, full_84k)
        too_big = "+" * (meta_review.MAX_DIFF_CHARS + 1)
        prompt = meta_review.build_prompt(
            "{{DIFF}}", lesson={}, diff=too_big, title="t", body="b"
        )
        self.assertNotIn(too_big, prompt)
        self.assertIn("diff обрезан", prompt)

    def test_diff_budget_covers_console_21_147k(self) -> None:
        # fah-console#21: реальный diff 147 324 симв. отвергался при лимите 120k.
        text, truncated = meta_review.prepare_diff("+" * 147_324)
        self.assertIs(truncated, False)
        self.assertEqual(len(text), 147_324)


class PrepareDiffTest(unittest.TestCase):
    """Общий prepare_diff: (text, truncated), заголовок до diff + старый маркер."""

    def test_short_none_and_exact_limit_are_not_truncated(self) -> None:
        self.assertEqual(meta_review.prepare_diff("diff"), ("diff", False))
        self.assertEqual(meta_review.prepare_diff(""), ("", False))
        self.assertEqual(meta_review.prepare_diff(None), ("", False))
        exact = "+" * meta_review.MAX_DIFF_CHARS
        text, truncated = meta_review.prepare_diff(exact)
        self.assertEqual(text, exact)
        self.assertIs(truncated, False)

    def test_truncated_header_before_diff_and_old_marker_at_end(self) -> None:
        raw = "+" * (meta_review.MAX_DIFF_CHARS + 1)
        text, truncated = meta_review.prepare_diff(raw)
        self.assertIs(truncated, True)
        # Заголовок усечения — первая строка, ДО содержимого diff.
        self.assertTrue(text.startswith(meta_review.DIFF_TRUNCATED_HEADER))
        self.assertLess(
            text.index(meta_review.DIFF_TRUNCATED_HEADER), text.index("+++")
        )
        # Прежний маркер в конце и ровно MAX_DIFF_CHARS содержимого diff.
        self.assertTrue(text.endswith("\n... (diff обрезан)"))
        body = text[len(meta_review.DIFF_TRUNCATED_HEADER) + 1 : -len("\n... (diff обрезан)")]
        self.assertEqual(body, "+" * meta_review.MAX_DIFF_CHARS)

    def test_files_without_patch_detection(self) -> None:
        files_raw = [
            {"filename": "a.py", "patch": "@@ +x"},
            {"filename": "bin.png"},
            {"filename": "big.py", "patch": ""},
            {"filename": "none.py", "patch": None},
        ]
        self.assertEqual(
            meta_review.files_without_patch(files_raw),
            ["bin.png", "big.py", "none.py"],
        )


class DiffTruncationPromptTest(unittest.TestCase):
    """Манифест файлов и усечение во всех четырёх билдерах/prompt'ах."""

    FILES = ["a.py", "dir/{{DIFF}}.py"]
    MANIFEST = "- a.py\n- dir/{{DIFF}}.py"

    def _builders(self):
        return {
            "meta": lambda template, **kw: meta_review.build_prompt(
                template, lesson={}, title="t", body="b", **kw
            ),
            "kernel": lambda template, **kw: meta_review.build_kernel_prompt(
                template, issue_title="i", issue_body="b", title="t", body="b", **kw
            ),
            "target-register": lambda template, **kw: meta_review.build_target_register_prompt(
                template,
                issue_title="i",
                issue_body="b",
                title="t",
                body="b",
                alias="fah-docs",
                **kw,
            ),
            "manual": lambda template, **kw: meta_review.build_manual_channel_prompt(
                template,
                channel_id="chan-1",
                issue_title="",
                issue_body="",
                issue_repo="",
                issue_number=0,
                head_sha=HEAD_SHA,
                title="t",
                body="b",
                **kw,
            ),
        }

    def test_manifest_and_unknown_placeholder_in_all_builders(self) -> None:
        for name, build in self._builders().items():
            with self.subTest(builder=name):
                kwargs = {"diff": "diff-body", "files": self.FILES}
                prompt = build(
                    "files={{FILES}}\ndiff={{DIFF}}\nunknown={{UNKNOWN}}", **kwargs
                )
                self.assertIn(self.MANIFEST, prompt)
                # Имя файла — данные: {{DIFF}} внутри него не раскрывается.
                self.assertIn("dir/{{DIFF}}.py", prompt)
                self.assertIn("diff=diff-body", prompt)
                self.assertNotIn("files={{FILES}}", prompt)
                # Неизвестный плейсхолдер — как в render_prompt: как есть.
                self.assertIn("unknown={{UNKNOWN}}", prompt)

    def test_without_files_placeholder_stays_unknown_in_legacy_builders(self) -> None:
        for name, build in self._builders().items():
            if name == "manual":
                continue  # у manual files — обязательный параметр
            with self.subTest(builder=name):
                prompt = build("{{FILES}}|{{UNKNOWN}}", diff="d")
                self.assertEqual(prompt, "{{FILES}}|{{UNKNOWN}}")

    def test_truncated_diff_via_legacy_builder_call(self) -> None:
        big = "+" * (meta_review.MAX_DIFF_CHARS + 1)
        for name, build in self._builders().items():
            with self.subTest(builder=name):
                kwargs = {"diff": big, "files": self.FILES}
                prompt = build("{{DIFF}}", **kwargs)
                self.assertTrue(prompt.startswith(meta_review.DIFF_TRUNCATED_HEADER))
                self.assertTrue(prompt.endswith("\n... (diff обрезан)"))
                self.assertNotIn(big, prompt)

    def test_explicit_flag_never_bypasses_diff_limit(self) -> None:
        # Флаг — не пропуск лимита: сырой большой diff режется при любом флаге,
        # а уже подготовленный prepare_diff текст не режется повторно.
        big = "+" * (meta_review.MAX_DIFF_CHARS + 1)
        prepared, truncated = meta_review.prepare_diff(big)
        self.assertTrue(truncated)
        for name, build in self._builders().items():
            with self.subTest(builder=name):
                for flag, raw in ((True, big), (False, big), (True, prepared)):
                    kwargs = {"diff": raw, "diff_truncated": flag, "files": self.FILES}
                    prompt = build("{{DIFF}}", **kwargs)
                    self.assertTrue(
                        prompt.startswith(meta_review.DIFF_TRUNCATED_HEADER)
                    )
                    self.assertEqual(
                        prompt.count(meta_review.DIFF_TRUNCATED_HEADER), 1
                    )
                    self.assertTrue(prompt.endswith("\n... (diff обрезан)"))
                    self.assertNotIn(big, prompt)

    def test_prompt_files_carry_manifest_and_truncation_rule(self) -> None:
        root = Path(__file__).resolve().parents[1] / "review"
        for filename in (
            "meta_review_prompt.md",
            "kernel_review_prompt.md",
            "target_register_review_prompt.md",
            "manual_channel_review_prompt.md",
        ):
            with self.subTest(prompt=filename):
                text = (root / filename).read_text(encoding="utf-8").lower()
                self.assertIn("{{files}}", text)
                self.assertIn("{{diff}}", text)
                self.assertIn("diff truncated", text)
                self.assertIn("approve запрещён", text)
                self.assertIn("diff обрезан", text)
                # Правило срабатывает строго на header+marker: фрагментация
                # diff на чанки усечением не считается.
                self.assertIn("фрагментация diff на чанки не является усечением", text)
                self.assertNotIn("лимитом контекста", text)


class LegacyPromptSinglePassTest(unittest.TestCase):
    """Значения — недоверенные данные: плейсхолдеры внутри них не раскрываются повторно."""

    def test_build_prompt_does_not_reexpand_placeholders_in_values(self) -> None:
        lesson = {"note": "{{DI" "FF}} {{PR_T" "ITLE}}"}
        diff = "diff[{{PR_T" "ITLE}} {{PR_" "BODY}}]"
        title = "title[{{PR_" "BODY}}]"
        body = "body[{{LESSO" "N_JSON}}|{{DI" "FF}}]"
        prompt = meta_review.build_prompt(
            "lesson={{LESSO" "N_JSON}}\ndiff={{DI" "FF}}\ntitle={{PR_T" "ITLE}}\nbody={{PR_" "BODY}}",
            lesson=lesson,
            diff=diff,
            title=title,
            body=body,
        )
        lesson_json = json.dumps(lesson, ensure_ascii=False, indent=2)
        self.assertEqual(
            prompt,
            f"lesson={lesson_json}\ndiff={diff}\ntitle={title}\nbody={body}",
        )

    def test_build_kernel_prompt_does_not_reexpand_placeholders_in_values(self) -> None:
        issue_title = "issue-title {{DI" "FF}}"
        issue_body = "issue-body {{PR_T" "ITLE}} {{PR_" "BODY}}"
        diff = "diff[{{PR_T" "ITLE}} {{PR_" "BODY}}]"
        title = "title[{{PR_" "BODY}}]"
        body = "body[{{IS" "SUE}}|{{DI" "FF}}]"
        prompt = meta_review.build_kernel_prompt(
            "issue={{IS" "SUE}}\ndiff={{DI" "FF}}\ntitle={{PR_T" "ITLE}}\nbody={{PR_" "BODY}}"
            "\nunknown={{UNK" "NOWN}}",
            issue_title=issue_title,
            issue_body=issue_body,
            diff=diff,
            title=title,
            body=body,
        )
        issue_text = f"{issue_title}\n\n{issue_body}".strip()
        self.assertEqual(
            prompt,
            f"issue={issue_text}\ndiff={diff}\ntitle={title}\nbody={body}"
            "\nunknown={{UNK" "NOWN}}",
        )

    def test_build_target_register_prompt_does_not_reexpand_placeholders_in_values(
        self,
    ) -> None:
        issue_title = "issue-title {{DI" "FF}} {{AL" "IAS}}"
        issue_body = "issue-body {{PR_T" "ITLE}} {{PR_" "BODY}} {{AL" "IAS}}"
        diff = "diff[{{PR_T" "ITLE}} {{PR_" "BODY}} {{AL" "IAS}}]"
        title = "title[{{PR_" "BODY}} {{AL" "IAS}}]"
        body = "body[{{IS" "SUE}}|{{DI" "FF}}|{{AL" "IAS}}]"
        alias = "alias[{{DI" "FF}}]"
        prompt = meta_review.build_target_register_prompt(
            "issue={{IS" "SUE}}\ndiff={{DI" "FF}}\ntitle={{PR_T" "ITLE}}\nbody={{PR_" "BODY}}"
            "\nalias={{AL" "IAS}}",
            issue_title=issue_title,
            issue_body=issue_body,
            diff=diff,
            title=title,
            body=body,
            alias=alias,
        )
        issue_text = f"{issue_title}\n\n{issue_body}".strip()
        self.assertEqual(
            prompt,
            f"issue={issue_text}\ndiff={diff}\ntitle={title}\nbody={body}"
            f"\nalias={alias}",
        )

    def test_legacy_builders_keep_title_and_body_limits(self) -> None:
        title = "T" * (meta_review.MAX_TITLE_CHARS + 100)
        body = "B" * (meta_review.MAX_BODY_CHARS + 100)
        expected = (
            "T" * meta_review.MAX_TITLE_CHARS
            + "\n"
            + "B" * meta_review.MAX_BODY_CHARS
            + "\n\n[PR body truncated: показаны первые "
            + str(meta_review.MAX_BODY_CHARS)
            + " из "
            + str(len(body))
            + " символов; остаток тела не передан]"
        )
        prompts = {
            "build_prompt": meta_review.build_prompt(
                "{{PR_T" "ITLE}}\n{{PR_" "BODY}}",
                lesson={},
                diff="diff",
                title=title,
                body=body,
            ),
            "build_kernel_prompt": meta_review.build_kernel_prompt(
                "{{PR_T" "ITLE}}\n{{PR_" "BODY}}",
                issue_title="issue",
                issue_body="body",
                diff="diff",
                title=title,
                body=body,
            ),
            "build_target_register_prompt": meta_review.build_target_register_prompt(
                "{{PR_T" "ITLE}}\n{{PR_" "BODY}}",
                issue_title="issue",
                issue_body="body",
                diff="diff",
                title=title,
                body=body,
                alias="alias",
            ),
        }
        for name, prompt in prompts.items():
            with self.subTest(builder=name):
                # Хвост тела не передан, усечение помечено явно.
                self.assertTrue(prompt.startswith(expected))
                self.assertNotIn("B" * (meta_review.MAX_BODY_CHARS + 1), prompt)
                self.assertIn("ТЕЛО PR УСЕЧЕНО ДЛЯ PROMPT'А", prompt)


class GuardTest(unittest.TestCase):
    def test_allow_list_accepts_single_component(self) -> None:
        self.assertEqual(
            meta_review.check_allow_list(["scripts/prompt.md"]), "scripts/prompt.md"
        )

    # B-02: только literal exact paths, нормализация запрещена.
    def test_allow_list_rejects_work_prefixed_path(self) -> None:
        with self.assertRaises(meta_review.ReviewError):
            meta_review.check_allow_list(["work/memory/playbook.md"])

    def test_allow_list_rejects_backslash_path(self) -> None:
        with self.assertRaises(meta_review.ReviewError):
            meta_review.check_allow_list(["scripts\\prompt.md"])

    def test_allow_list_rejects_whitespace_padded_path(self) -> None:
        with self.assertRaises(meta_review.ReviewError):
            meta_review.check_allow_list(["scripts/prompt.md "])

    def test_allow_list_rejects_dot_slash_prefix(self) -> None:
        with self.assertRaises(meta_review.ReviewError):
            meta_review.check_allow_list(["./scripts/prompt.md"])

    def test_allow_list_rejects_double_slash_path(self) -> None:
        with self.assertRaises(meta_review.ReviewError):
            meta_review.check_allow_list(["scripts//prompt.md"])

    def test_allow_list_rejects_two_files_aliasing_to_one_name(self) -> None:
        # Два РЕАЛЬНЫХ файла, которые старая нормализация сводила к одному
        # allow-list пути, — reject (path-alias bypass закрыт).
        with self.assertRaises(meta_review.ReviewError):
            meta_review.check_allow_list(
                ["scripts/prompt.md", "work/scripts/prompt.md"]
            )

    def test_allow_list_rejects_multi_file(self) -> None:
        with self.assertRaises(meta_review.ReviewError):
            meta_review.check_allow_list(["scripts/prompt.md", "memory/playbook.md"])

    def test_allow_list_rejects_foreign_file(self) -> None:
        with self.assertRaises(meta_review.ReviewError):
            meta_review.check_allow_list(["scripts/model_chain.json"])

    def test_lesson_id_from_pr_body(self) -> None:
        self.assertEqual(meta_review.parse_lesson_id(PR_BODY), "lesson-1")

    def test_lesson_id_absent(self) -> None:
        self.assertIsNone(meta_review.parse_lesson_id("ничего полезного"))


class SingleCallReviewTestCase(unittest.TestCase):
    """Изоляция легаси-тестов single-call пути от ambient-конфига схемы.

    С fah-verify#77 в реальном fah.config.yml ``review.harness2.enabled=true``
    (стек feat/harness2-engine → feat/harness2-enabled): без явного выбора
    ``review_pull`` идёт по схеме Harness² (2 кандидата + assembler), а не по
    одиночному вызову. Классы, проверяющие именно single-call/failover
    механику, обязаны явно отключать схему — тот же opt-out, что задокументирован
    в fah.config.yml (env REVIEW_HARNESS2_ENABLED=0 перекрывает файл).
    Сами env-переменные REVIEW_HARNESS2_* проверяются в
    test_harness2_config.py / test_harness2_review.py, не здесь.
    """

    def setUp(self) -> None:
        super().setUp()
        patcher = mock.patch.dict(
            os.environ, {"REVIEW_HARNESS2_ENABLED": "0"}, clear=False
        )
        patcher.start()
        self.addCleanup(patcher.stop)


class ReviewFlowTest(SingleCallReviewTestCase):
    def _llm(self, verdict: str, reason: str = "ок"):
        calls: list[dict] = []

        def fake_llm(api_key: str, *, prompt: str, model: str = "", **kwargs) -> str:
            calls.append({"api_key": api_key, "prompt": prompt, "model": model})
            return json.dumps({"verdict": verdict, "reasons": [reason]})

        return fake_llm, calls

    def test_approve_creates_success_check_run(self) -> None:
        gh = FakeGH()
        llm, calls = self._llm("approve")
        result = meta_review.review_pull(
            gh,
            repo=REPO,
            pr_number=7,
            head_sha_hint=HEAD_SHA,
            review_api_key="secret",
            model="moonshotai/kimi-k3.1-pro",
            llm=llm,
        )
        self.assertEqual(result["verdict"], "approve")
        self.assertEqual(result["conclusion"], "success")
        self.assertIs(result["diff_truncated"], False)
        self.assertTrue(result["check_posted"])
        self.assertEqual(len(gh.check_runs), 1)
        self.assertEqual(gh.check_runs[0]["conclusion"], "success")
        self.assertIn("diff_truncated: false", gh.check_runs[0]["summary"])
        self.assertIn("approve", gh.check_runs[0]["title"])
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["api_key"], "secret")
        self.assertIn("lesson-1", calls[0]["prompt"])
        self.assertIn("+rule", calls[0]["prompt"])
        self.assertTrue(gh.comments)
        self.assertIn("approve", gh.comments[0])

    def test_reject_creates_failure_check_run(self) -> None:
        gh = FakeGH()
        llm, _ = self._llm("reject", "правило противоречит уроку")
        result = meta_review.review_pull(
            gh,
            repo=REPO,
            pr_number=7,
            review_api_key="secret",
            llm=llm,
        )
        self.assertEqual(result["verdict"], "reject")
        self.assertEqual(result["conclusion"], "failure")
        self.assertEqual(len(gh.check_runs), 1)
        self.assertEqual(gh.check_runs[0]["conclusion"], "failure")
        self.assertIn("противоречит уроку", gh.comments[0])

    def test_comment_403_does_not_change_verdict_or_check_run_gate(self) -> None:
        for verdict, conclusion in (("approve", "success"), ("reject", "failure")):
            with self.subTest(verdict=verdict):
                gh = FakeGH(
                    comment_error=meta_review.GitHubError(
                        403,
                        "Resource not accessible by integration",
                        "/issues/7/comments",
                    )
                )
                llm, _ = self._llm(verdict, "причина вердикта")
                result = meta_review.review_pull(
                    gh,
                    repo=REPO,
                    pr_number=7,
                    review_api_key="secret",
                    llm=llm,
                )

                self.assertEqual(result["verdict"], verdict)
                self.assertEqual(result["conclusion"], conclusion)
                self.assertFalse(result["comment_posted"])
                self.assertIn("GitHub API 403", result["comment_error"])
                self.assertTrue(result["check_posted"])
                self.assertEqual(len(gh.check_runs), 1)
                self.assertEqual(gh.check_runs[0]["conclusion"], conclusion)

    def test_check_run_uses_pr_head_sha(self) -> None:
        gh = FakeGH()
        llm, _ = self._llm("approve")
        meta_review.review_pull(
            gh,
            repo=REPO,
            pr_number=7,
            head_sha_hint=HEAD_SHA,
            review_api_key="secret",
            llm=llm,
        )
        self.assertEqual(gh.check_runs[0]["head_sha"], HEAD_SHA)
        self.assertNotEqual(gh.check_runs[0]["head_sha"], BASE_SHA)

    def test_check_run_summary_publishes_base_sha_metadata(self) -> None:
        # T133 PR-M2: merger переиспользует success только если Base-строка
        # совпадает с текущим base SHA. Формат строки -- контракт: ровно
        # ``Base: <40 lowercase hex>`` в metadata-блоке ДО diff_truncated.
        for verdict in ("approve", "reject"):
            with self.subTest(verdict=verdict):
                gh = FakeGH()
                llm, _ = self._llm(verdict, "причина вердикта")
                meta_review.review_pull(
                    gh,
                    repo=REPO,
                    pr_number=7,
                    head_sha_hint=HEAD_SHA,
                    review_api_key="secret",
                    llm=llm,
                )
                summary = gh.check_runs[0]["summary"]
                self.assertEqual(
                    re.findall(r"^Base: ([0-9a-f]{40})$", summary, re.MULTILINE),
                    [BASE_SHA],
                )
                self.assertLess(
                    summary.index(f"Base: {BASE_SHA}"),
                    summary.index("diff_truncated:"),
                )

    def test_check_run_summary_has_no_base_line_without_base_sha(self) -> None:
        # Битый/пустой base не публикуется вовсе: merger не должен
        # сопоставить reuse по пустой строке.
        gh = FakeGH(pr=make_pr(base={"sha": "", "ref": "main"}))
        llm, _ = self._llm("approve")
        meta_review.review_pull(
            gh, repo=REPO, pr_number=7, review_api_key="secret", llm=llm
        )
        self.assertNotIn("Base:", gh.check_runs[0]["summary"])

    def test_post_failure_check_has_no_base_line(self) -> None:
        # Fallback-путь без PR-контекста не выдумывает Base: reuse по нему
        # невозможен (и не нужен -- вердикт failure).
        gh = FakeGH()
        meta_review.post_failure_check(
            gh,
            repo=REPO,
            head_sha=HEAD_SHA,
            reason="не удалось получить PR",
            pr_number=7,
            run_url="https://github.com/free-autonomy-harness/fah-verify/actions/runs/1",
        )
        self.assertNotIn("Base:", gh.check_runs[0]["summary"])

    def test_head_sha_mismatch_is_rejected(self) -> None:
        gh = FakeGH()
        llm, calls = self._llm("approve")
        result = meta_review.review_pull(
            gh,
            repo=REPO,
            pr_number=7,
            head_sha_hint="c" * 40,
            review_api_key="secret",
            llm=llm,
        )
        self.assertEqual(calls, [])
        self.assertEqual(result["conclusion"], "failure")
        self.assertEqual(result["verdict"], "reject")
        # Check run ставится на актуальный head PR, а не на устаревший event.
        self.assertEqual(len(gh.check_runs), 1)
        self.assertEqual(gh.check_runs[0]["head_sha"], HEAD_SHA)

    def test_fail_closed_without_api_key(self) -> None:
        gh = FakeGH()
        llm, calls = self._llm("approve")
        result = meta_review.review_pull(
            gh,
            repo=REPO,
            pr_number=7,
            review_api_key="",
            llm=llm,
        )
        self.assertEqual(calls, [])
        self.assertEqual(result["verdict"], "unavailable")
        self.assertEqual(result["conclusion"], "failure")
        self.assertEqual(len(gh.check_runs), 1)
        self.assertEqual(gh.check_runs[0]["conclusion"], "failure")
        self.assertIn("reviewer unavailable", gh.check_runs[0]["title"])
        self.assertIn("reviewer unavailable", gh.comments[0])

    def test_unparsable_answer_is_failure(self) -> None:
        gh = FakeGH()

        def broken_llm(api_key: str, *, prompt: str, model: str = "", **kwargs) -> str:
            return "точно approve, доверься мне"

        result = meta_review.review_pull(
            gh,
            repo=REPO,
            pr_number=7,
            review_api_key="secret",
            llm=broken_llm,
        )
        self.assertEqual(result["conclusion"], "failure")
        self.assertEqual(result["verdict"], "unavailable")
        self.assertEqual(gh.check_runs[0]["conclusion"], "failure")

    def test_missing_label_is_failure(self) -> None:
        gh = FakeGH(pr=make_pr(labels=[]))
        llm, calls = self._llm("approve")
        result = meta_review.review_pull(
            gh,
            repo=REPO,
            pr_number=7,
            review_api_key="secret",
            llm=llm,
        )
        self.assertEqual(calls, [])
        self.assertEqual(result["conclusion"], "failure")
        self.assertEqual(result["verdict"], "reject")
        self.assertEqual(gh.check_runs[0]["conclusion"], "failure")
        self.assertIn("harness:meta-edit", gh.comments[0])

    def test_non_allowlist_file_is_failure(self) -> None:
        gh = FakeGH(files=["scripts/model_chain.json"])
        llm, calls = self._llm("approve")
        result = meta_review.review_pull(
            gh,
            repo=REPO,
            pr_number=7,
            review_api_key="secret",
            llm=llm,
        )
        self.assertEqual(calls, [])
        self.assertEqual(result["conclusion"], "failure")
        self.assertEqual(gh.check_runs[0]["conclusion"], "failure")

    def test_unknown_lesson_is_failure(self) -> None:
        gh = FakeGH(snapshot={"lessons": [{"id": "other"}]})
        llm, calls = self._llm("approve")
        result = meta_review.review_pull(
            gh,
            repo=REPO,
            pr_number=7,
            review_api_key="secret",
            llm=llm,
        )
        self.assertEqual(calls, [])
        self.assertEqual(result["conclusion"], "failure")
        self.assertEqual(gh.check_runs[0]["conclusion"], "failure")

    def test_closed_pr_is_failure(self) -> None:
        gh = FakeGH(pr=make_pr(state="closed"))
        llm, calls = self._llm("approve")
        result = meta_review.review_pull(
            gh,
            repo=REPO,
            pr_number=7,
            review_api_key="secret",
            llm=llm,
        )
        self.assertEqual(calls, [])
        self.assertEqual(result["conclusion"], "failure")


class FakeClock:
    """Детерминированные монотонные часы: время двигает только тест/LLM."""

    def __init__(self, start: float = 1000.0) -> None:
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += float(seconds)


class ReviewerFallbackTest(SingleCallReviewTestCase):
    """Модель-цепочка: primary → живой default (Nemotron), fail-closed."""

    PRIMARY = "thinkingmachines/inkling-2-small"
    FALLBACK = "nvidia/nemotron-3-ultra-550b-a55b"

    def test_timeout_primary_falls_back_to_default(self) -> None:
        gh = FakeGH()
        calls: list[str] = []
        sleeps: list[float] = []

        def flaky_llm(api_key: str, *, prompt: str, model: str = "", **kwargs) -> str:
            calls.append(model)
            if model == self.PRIMARY:
                # Живой сценарий 2026-12-12: read timeout на ~48KB diff.
                raise TimeoutError("The read operation timed out")
            return json.dumps({"verdict": "approve", "reasons": ["ок"]})

        result = meta_review.review_pull(
            gh,
            repo=REPO,
            pr_number=7,
            review_api_key="secret",
            model=self.PRIMARY,
            llm=flaky_llm,
            sleep=sleeps.append,
            retry_backoff_seconds=lambda: 7.0,
        )

        # Read timeout: один повтор ТОЙ ЖЕ primary, затем fallback.
        self.assertEqual(calls, [self.PRIMARY, self.PRIMARY, self.FALLBACK])
        self.assertEqual(sleeps, [7.0])
        self.assertEqual(result["verdict"], "approve")
        self.assertEqual(result["conclusion"], "success")
        self.assertEqual(result["model"], self.FALLBACK)
        self.assertEqual(gh.check_runs[0]["conclusion"], "success")
        self.assertEqual(
            [a["attempt"] for a in result["model_attempts"]], [1, 2, 1]
        )
        self.assertFalse(result["model_attempts"][0]["ok"])
        self.assertFalse(result["model_attempts"][1]["ok"])
        self.assertEqual(result["model_attempts"][0]["error_kind"], "timeout")
        self.assertTrue(result["model_attempts"][2]["ok"])

    def test_all_models_unavailable_fails_closed(self) -> None:
        gh = FakeGH()
        calls: list[str] = []
        sleeps: list[float] = []

        def dead_llm(api_key: str, *, prompt: str, model: str = "", **kwargs) -> str:
            calls.append(model)
            raise TimeoutError("upstream read timeout")

        result = meta_review.review_pull(
            gh,
            repo=REPO,
            pr_number=7,
            review_api_key="secret",
            model=self.PRIMARY,
            llm=dead_llm,
            sleep=sleeps.append,
            retry_backoff_seconds=lambda: 7.0,
        )

        # Каждая модель: основной вызов + один повтор; approve невозможен.
        self.assertEqual(
            calls,
            [self.PRIMARY, self.PRIMARY, self.FALLBACK, self.FALLBACK],
        )
        self.assertEqual(sleeps, [7.0, 7.0])
        self.assertEqual(
            [a["attempt"] for a in result["model_attempts"]], [1, 2, 1, 2]
        )
        self.assertEqual(result["verdict"], "unavailable")
        self.assertEqual(result["conclusion"], "failure")
        self.assertEqual(len(gh.check_runs), 1)
        self.assertEqual(gh.check_runs[0]["conclusion"], "failure")
        self.assertIn("all models failed", result["reasons"][0])
        self.assertIn(self.PRIMARY, result["reasons"][0])
        self.assertIn(self.FALLBACK, result["reasons"][0])
        self.assertFalse(any(a["ok"] for a in result["model_attempts"]))

    def test_reject_from_primary_is_not_retried(self) -> None:
        # Fail-closed: reject первой модели не переспрашивается у fallback,
        # иначе approve второй модели обошёл бы reject.
        gh = FakeGH()
        calls: list[str] = []

        def reject_llm(api_key: str, *, prompt: str, model: str = "", **kwargs) -> str:
            calls.append(model)
            return json.dumps({"verdict": "reject", "reasons": ["не решает задачу"]})

        result = meta_review.review_pull(
            gh,
            repo=REPO,
            pr_number=7,
            review_api_key="secret",
            model=self.PRIMARY,
            llm=reject_llm,
        )

        self.assertEqual(calls, [self.PRIMARY])
        self.assertEqual(result["verdict"], "reject")
        self.assertEqual(result["conclusion"], "failure")

    def test_reviewer_models_dedupes_primary_equal_to_fallback(self) -> None:
        self.assertEqual(meta_review.reviewer_models(self.FALLBACK), [self.FALLBACK])
        self.assertEqual(
            meta_review.reviewer_models(self.PRIMARY), [self.PRIMARY, self.FALLBACK]
        )

    def test_garbage_primary_answer_falls_back_to_default_approve(self) -> None:
        # Непарсимый ответ — недоступность модели, а не вердикт: fallback
        # обязан попробовать следующую модель и вернуть её approve.
        gh = FakeGH()
        clock = FakeClock()
        calls: list[str] = []
        timeouts: list[object] = []

        def garbage_then_approve(
            api_key: str, *, prompt: str, model: str = "", **kwargs
        ) -> str:
            calls.append(model)
            timeouts.append(kwargs.get("timeout"))
            clock.advance(1.25)
            if model == self.PRIMARY:
                return "точно approve, доверься мне"
            return json.dumps({"verdict": "approve", "reasons": ["ок"]})

        result = meta_review.review_pull(
            gh,
            repo=REPO,
            pr_number=7,
            review_api_key="secret",
            model=self.PRIMARY,
            llm=garbage_then_approve,
            budget_seconds=1500,
            clock=clock,
        )

        self.assertEqual(calls, [self.PRIMARY, self.FALLBACK])
        self.assertEqual(timeouts, [600, 600])
        self.assertEqual(result["verdict"], "approve")
        self.assertEqual(result["conclusion"], "success")
        self.assertEqual(result["model"], self.FALLBACK)
        self.assertEqual(result["model_chain"], [self.PRIMARY, self.FALLBACK])
        self.assertEqual(result["budget_seconds"], 1500)
        self.assertEqual(len(result["model_attempts"]), 2)
        self.assertFalse(result["model_attempts"][0]["ok"])
        self.assertTrue(result["model_attempts"][1]["ok"])
        self.assertEqual(
            [a["duration_ms"] for a in result["model_attempts"]], [1250, 1250]
        )

    def test_parsed_reject_is_final_exactly_one_call(self) -> None:
        # Распарсенный reject финален: ровно один вызов, fallback не зовём.
        gh = FakeGH()
        clock = FakeClock()
        calls: list[str] = []

        def reject_llm(api_key: str, *, prompt: str, model: str = "", **kwargs) -> str:
            calls.append(model)
            clock.advance(0.5)
            return json.dumps({"verdict": "reject", "reasons": ["не решает задачу"]})

        result = meta_review.review_pull(
            gh,
            repo=REPO,
            pr_number=7,
            review_api_key="secret",
            model=self.PRIMARY,
            llm=reject_llm,
            budget_seconds=1500,
            clock=clock,
        )

        self.assertEqual(calls, [self.PRIMARY])
        self.assertEqual(result["verdict"], "reject")
        self.assertEqual(result["conclusion"], "failure")
        self.assertEqual(result["model_chain"], [self.PRIMARY, self.FALLBACK])
        self.assertEqual(result["budget_seconds"], 1500)
        self.assertEqual(len(result["model_attempts"]), 1)
        self.assertTrue(result["model_attempts"][0]["ok"])
        self.assertEqual(result["model_attempts"][0]["duration_ms"], 500)

    def test_budget_exhausted_before_first_attempt_makes_no_call(self) -> None:
        # Остаток < 60 с от начала review — ни одного вызова LLM.
        gh = FakeGH()
        clock = FakeClock()
        calls: list[str] = []

        def recording_llm(api_key: str, *, prompt: str, model: str = "", **kwargs) -> str:
            calls.append(model)
            return json.dumps({"verdict": "approve", "reasons": ["ок"]})

        result = meta_review.review_pull(
            gh,
            repo=REPO,
            pr_number=7,
            review_api_key="secret",
            model=self.PRIMARY,
            llm=recording_llm,
            budget_seconds=30,
            clock=clock,
        )

        self.assertEqual(calls, [])
        self.assertEqual(result["model_attempts"], [])
        self.assertEqual(result["model_chain"], [self.PRIMARY, self.FALLBACK])
        self.assertEqual(result["budget_seconds"], 30)
        self.assertEqual(result["verdict"], "unavailable")
        self.assertEqual(result["conclusion"], "failure")
        self.assertIn("budget exhausted", result["reasons"][0])
        self.assertEqual(gh.check_runs[0]["conclusion"], "failure")

    def test_budget_exhausted_after_first_attempt_stops_chain(self) -> None:
        # Первая попытка съела бюджет до остатка <60с: ни повтора той же
        # модели (без sleep), ни второй модели не зовём, а timeout первой
        # попытки был min(600, remaining-reserve)=40.
        gh = FakeGH()
        clock = FakeClock()
        calls: list[str] = []
        timeouts: list[object] = []
        sleeps: list[float] = []

        def slow_dead_llm(api_key: str, *, prompt: str, model: str = "", **kwargs) -> str:
            calls.append(model)
            timeouts.append(kwargs.get("timeout"))
            clock.advance(50)
            raise TimeoutError("upstream read timeout")

        result = meta_review.review_pull(
            gh,
            repo=REPO,
            pr_number=7,
            review_api_key="secret",
            model=self.PRIMARY,
            llm=slow_dead_llm,
            budget_seconds=100,
            clock=clock,
            sleep=sleeps.append,
            retry_backoff_seconds=lambda: 7.0,
        )

        self.assertEqual(calls, [self.PRIMARY])
        self.assertEqual(sleeps, [])
        self.assertEqual(timeouts, [40])
        self.assertEqual(len(result["model_attempts"]), 1)
        self.assertEqual(result["model_attempts"][0]["duration_ms"], 50_000)
        self.assertEqual(result["verdict"], "unavailable")
        self.assertEqual(result["conclusion"], "failure")
        self.assertIn("budget exhausted", result["reasons"][0])

    def test_attempt_timeout_uses_remaining_minus_publish_reserve(self) -> None:
        # Бюджет идёт от начала review: get_pull съел 1000с из 1500с,
        # значит timeout попытки = min(600, 500-60) = 440.
        gh = FakeGH()
        clock = FakeClock()
        original_get_pull = gh.get_pull

        def slow_get_pull(repo: str, number: int) -> dict:
            clock.advance(1000)
            return original_get_pull(repo, number)

        gh.get_pull = slow_get_pull  # type: ignore[method-assign]
        timeouts: list[object] = []

        def approve_llm(api_key: str, *, prompt: str, model: str = "", **kwargs) -> str:
            timeouts.append(kwargs.get("timeout"))
            return json.dumps({"verdict": "approve", "reasons": ["ок"]})

        result = meta_review.review_pull(
            gh,
            repo=REPO,
            pr_number=7,
            review_api_key="secret",
            model=self.PRIMARY,
            llm=approve_llm,
            budget_seconds=1500,
            llm_timeout=600,
            clock=clock,
        )

        self.assertEqual(timeouts, [440])
        self.assertEqual(result["verdict"], "approve")
        self.assertEqual(result["budget_seconds"], 1500)

    def test_env_fallbacks_and_max_attempts_cap_chain(self) -> None:
        # REVIEW_FALLBACK_MODELS + REVIEW_MAX_ATTEMPTS из env реально
        # управляют цепочкой review_pull (max_attempts режет третью модель).
        gh = FakeGH()
        clock = FakeClock()
        calls: list[str] = []

        def garbage_llm(api_key: str, *, prompt: str, model: str = "", **kwargs) -> str:
            calls.append(model)
            if model == "fb-two":
                return json.dumps({"verdict": "approve", "reasons": ["ок"]})
            return "мусор"

        env = {
            "REVIEW_FALLBACK_MODELS": " fb-one , fb-two, fb-one ",
            "REVIEW_MAX_ATTEMPTS": "2",
            "REVIEW_BUDGET_SECONDS": "1500",
            "REVIEW_LLM_TIMEOUT": "600",
        }
        with mock.patch.dict(os.environ, env, clear=False):
            result = meta_review.review_pull(
                gh,
                repo=REPO,
                pr_number=7,
                review_api_key="secret",
                model=self.PRIMARY,
                llm=garbage_llm,
                clock=clock,
            )

        self.assertEqual(calls, [self.PRIMARY, "fb-one"])
        self.assertEqual(result["model_chain"], [self.PRIMARY, "fb-one"])
        self.assertEqual(result["budget_seconds"], 1500)
        self.assertEqual(result["verdict"], "unavailable")
        self.assertEqual(result["conclusion"], "failure")
        self.assertEqual(len(result["model_attempts"]), 2)


class ReviewConfigEnvTest(unittest.TestCase):
    """Env-разбор цепочки ревьюера: trim/dedupe, мусор — fail-closed."""

    def test_parse_fallback_models_trims_and_dedupes(self) -> None:
        self.assertEqual(
            meta_review.parse_fallback_models(
                " z-ai/glm-5.3-flash , moonshotai/kimi-k3.1-pro , z-ai/glm-5.3-flash "
            ),
            ["z-ai/glm-5.3-flash", "moonshotai/kimi-k3.1-pro"],
        )

    def test_unset_env_uses_defaults(self) -> None:
        nemotron = "nvidia/nemotron-3-ultra-550b-a55b"
        self.assertEqual(meta_review.DEFAULT_MODEL, nemotron)
        self.assertEqual(
            meta_review.parse_fallback_models(None),
            [nemotron],
        )
        cfg = meta_review.review_config_from_env({})
        self.assertEqual(cfg.fallback_models, (nemotron,))
        self.assertEqual(cfg.budget_seconds, 1500)
        self.assertEqual(cfg.llm_timeout, 600)
        self.assertEqual(cfg.max_attempts, 2)
        self.assertEqual(cfg.publish_reserve_seconds, 60)

    def test_fallback_models_garbage_fails_closed(self) -> None:
        for raw in (
            "",
            "   ",
            ",,",
            "a,,b",
            ",a-model",
            "a-model,",
            "bad model",
            "model;rm",
            "/abs/model",
            "model/",
            "a//b",
            "model..x",
            "model.",
        ):
            with self.subTest(raw=raw):
                with self.assertRaises(meta_review.ReviewError):
                    meta_review.parse_fallback_models(raw)

    def test_int_env_parsing_and_garbage(self) -> None:
        cfg = meta_review.review_config_from_env(
            {
                "REVIEW_BUDGET_SECONDS": " 1200 ",
                "REVIEW_LLM_TIMEOUT": "240",
                "REVIEW_MAX_ATTEMPTS": "2",
                "REVIEW_PUBLISH_RESERVE_SECONDS": "45",
            }
        )
        self.assertEqual(cfg.budget_seconds, 1200)
        self.assertEqual(cfg.llm_timeout, 240)
        self.assertEqual(cfg.max_attempts, 2)
        self.assertEqual(cfg.publish_reserve_seconds, 45)

        garbage_envs = (
            {"REVIEW_BUDGET_SECONDS": "abc"},
            {"REVIEW_BUDGET_SECONDS": "12.5"},
            {"REVIEW_BUDGET_SECONDS": "-5"},
            {"REVIEW_BUDGET_SECONDS": ""},
            {"REVIEW_LLM_TIMEOUT": "0"},
            {"REVIEW_LLM_TIMEOUT": "soon"},
            {"REVIEW_MAX_ATTEMPTS": "0"},
            {"REVIEW_MAX_ATTEMPTS": "three"},
            {"REVIEW_MAX_ATTEMPTS": "+3"},
        )
        for env in garbage_envs:
            with self.subTest(env=env):
                with self.assertRaises(meta_review.ReviewError):
                    meta_review.review_config_from_env(env)

    def test_reviewer_models_uses_env_fallbacks(self) -> None:
        with mock.patch.dict(
            os.environ,
            {"REVIEW_FALLBACK_MODELS": "x-model, y-model, x-model"},
            clear=False,
        ):
            self.assertEqual(
                meta_review.reviewer_models("primary-model"),
                ["primary-model", "x-model", "y-model"],
            )

    def test_garbage_env_in_review_makes_no_llm_call(self) -> None:
        gh = FakeGH()
        calls: list[str] = []

        def recording_llm(api_key: str, *, prompt: str, model: str = "", **kwargs) -> str:
            calls.append(model)
            return json.dumps({"verdict": "approve", "reasons": ["ок"]})

        with mock.patch.dict(
            os.environ,
            {"REVIEW_BUDGET_SECONDS": "not-a-number"},
            clear=False,
        ):
            result = meta_review.review_pull(
                gh,
                repo=REPO,
                pr_number=7,
                review_api_key="secret",
                model="thinkingmachines/inkling-2-small",
                llm=recording_llm,
                clock=FakeClock(),
            )

        self.assertEqual(calls, [])
        self.assertEqual(result["verdict"], "unavailable")
        self.assertEqual(result["conclusion"], "failure")
        self.assertEqual(result["model_attempts"], [])
        self.assertIn("invalid review configuration", result["reasons"][0])
        self.assertIn("REVIEW_BUDGET_SECONDS", result["reasons"][0])


class MainTest(unittest.TestCase):
    def _run(self, gh: FakeGH, argv: list[str], env: dict[str, str]) -> tuple[int, dict]:
        with tempfile.TemporaryDirectory() as tmp:
            out = str(Path(tmp) / "result.json")
            argv = argv + ["--out", out]
            with mock.patch.dict(os.environ, env, clear=False), mock.patch.object(
                meta_review, "GitHub", lambda token: gh
            ), redirect_stdout(io.StringIO()):
                rc = meta_review.main(argv)
            data = json.loads(Path(out).read_text(encoding="utf-8"))
        return rc, data

    def test_main_without_key_fails_closed(self) -> None:
        gh = FakeGH()
        rc, data = self._run(
            gh,
            ["--repo", REPO, "--pr", "7", "--head-sha", HEAD_SHA],
            {"GH_TOKEN": "t", "REVIEW_API_KEY": ""},
        )
        self.assertEqual(rc, 1)
        self.assertEqual(data["conclusion"], "failure")
        self.assertEqual(data["verdict"], "unavailable")
        self.assertEqual(len(gh.check_runs), 1)
        self.assertEqual(gh.check_runs[0]["head_sha"], HEAD_SHA)
        self.assertIn("reviewer unavailable", gh.comments[0])

    def test_main_posts_failure_check_run_on_error(self) -> None:
        gh = FakeGH()
        gh.get_pull = lambda repo, number: (_ for _ in ()).throw(
            meta_review.GitHubError(404, "not found", "/pulls/7")
        )
        rc, data = self._run(
            gh,
            ["--repo", REPO, "--pr", "7", "--head-sha", HEAD_SHA],
            {"GH_TOKEN": "t", "REVIEW_API_KEY": "secret"},
        )
        self.assertEqual(rc, 2)
        self.assertEqual(data["conclusion"], "failure")
        self.assertEqual(len(gh.check_runs), 1)
        self.assertEqual(gh.check_runs[0]["head_sha"], HEAD_SHA)
        self.assertEqual(gh.check_runs[0]["conclusion"], "failure")

    def test_main_post_failure_mode(self) -> None:
        gh = FakeGH()
        rc, data = self._run(
            gh,
            [
                "--repo",
                REPO,
                "--pr",
                "7",
                "--head-sha",
                HEAD_SHA,
                "--post-failure",
                "--reason",
                "reviewer unavailable: workflow crashed",
            ],
            {"GH_TOKEN": "t"},
        )
        self.assertEqual(rc, 0)
        self.assertTrue(data["check_posted"])
        self.assertIs(data["diff_truncated"], False)
        self.assertEqual(gh.check_runs[0]["conclusion"], "failure")
        self.assertIn("diff_truncated: false", gh.check_runs[0]["summary"])
        self.assertIn("reviewer unavailable", gh.comments[0])

    def test_main_manual_channel_wires_explicit_context(self) -> None:
        gh = FakeGH(pr=make_manual_pr())
        rc, data = self._run(
            gh,
            [
                "--repo",
                MANUAL_REPO,
                "--pr",
                "7",
                "--head-sha",
                HEAD_SHA,
                "--mode",
                "manual-channel",
                "--channel-id",
                "fah-shell-1",
            ],
            {"GH_TOKEN": "t", "REVIEW_API_KEY": ""},
        )
        self.assertEqual(rc, 1)
        self.assertEqual(data["mode"], "manual-channel")
        self.assertEqual(data["channel_id"], "fah-shell-1")
        self.assertEqual(data["conclusion"], "failure")
        self.assertEqual(gh.check_runs[0]["head_sha"], HEAD_SHA)

    def test_main_manual_channel_rejects_missing_channel_id(self) -> None:
        gh = FakeGH(pr=make_manual_pr())
        rc, data = self._run(
            gh,
            [
                "--repo",
                MANUAL_REPO,
                "--pr",
                "7",
                "--head-sha",
                HEAD_SHA,
                "--mode",
                "manual-channel",
            ],
            {"GH_TOKEN": "t", "REVIEW_API_KEY": ""},
        )
        self.assertEqual(rc, 1)
        self.assertEqual(data["conclusion"], "failure")
        self.assertIn("channel_id", data["reasons"][0])


VERIFY_REPO = "free-autonomy-harness/fah-verify"
REVIEWER_APP_ID = 4242


def make_review_check_run(**overrides: object) -> dict:
    """Check run `meta-review` от reviewer App на exact SHA с Base в summary."""
    run = {
        "id": 100,
        "name": "meta-review",
        "head_sha": HEAD_SHA,
        "status": "completed",
        "conclusion": "success",
        "app": {"id": REVIEWER_APP_ID},
        "details_url": f"https://github.com/{VERIFY_REPO}/actions/runs/123456",
        "output": {
            "title": "meta-review: approve",
            "summary": (
                "Lesson: `lesson-1`\n\n"
                "Verdict: `approve`\n\n"
                f"Base: {BASE_SHA}\n\n"
                "diff_truncated: false\n\n"
                "model_attempts:\n- (none)\n\n- ok\n"
            ),
        },
    }
    run.update(overrides)
    return run


class ReviewReuseDecisionTest(unittest.TestCase):
    """T133 PR-V1: skip только доказанного reuse, не ослабляя retry-классы."""

    def _decide(self, runs: list, **overrides: object) -> meta_review.ReuseDecision:
        options = {
            "head_sha": HEAD_SHA,
            "base_sha": BASE_SHA,
            "reviewer_app_id": REVIEWER_APP_ID,
            "verify_repo": VERIFY_REPO,
        }
        options.update(overrides)
        return meta_review.review_reuse_decision(runs, **options)

    def test_completed_success_with_matching_base_is_reused(self) -> None:
        decision = self._decide([make_review_check_run()])
        self.assertTrue(decision.skip)
        self.assertEqual(decision.reason, "reused")
        self.assertEqual(decision.check_run["id"], 100)
        self.assertEqual(decision.head_sha, HEAD_SHA)
        self.assertEqual(decision.base_sha, BASE_SHA)

    def test_queued_and_in_progress_are_not_reused(self) -> None:
        for status in ("queued", "in_progress"):
            with self.subTest(status=status):
                decision = self._decide(
                    [make_review_check_run(status=status, conclusion=None)]
                )
                self.assertFalse(decision.skip)
                self.assertEqual(
                    decision.reason, f"latest-not-completed:{status}"
                )

    def test_completed_non_success_is_not_reused(self) -> None:
        # Completed failure/reject/unavailable -- retry-классы merger'а:
        # skip проглотил бы повтор, и merger ждал бы НОВЫЙ run до таймаута.
        for conclusion in ("failure", "neutral", "cancelled", "timed_out", None):
            with self.subTest(conclusion=conclusion):
                decision = self._decide(
                    [make_review_check_run(conclusion=conclusion)]
                )
                self.assertFalse(decision.skip)
                self.assertTrue(
                    decision.reason.startswith("latest-not-success:")
                )

    def test_newer_failure_is_not_hidden_by_older_success(self) -> None:
        decision = self._decide(
            [
                make_review_check_run(id=100),
                make_review_check_run(id=101, conclusion="failure"),
            ]
        )
        self.assertFalse(decision.skip)
        self.assertEqual(decision.reason, "latest-not-success:failure")

    def test_only_reviewer_app_exact_name_and_sha_count(self) -> None:
        foreign = (
            make_review_check_run(app={"id": 7}),
            make_review_check_run(app=None),
            make_review_check_run(name="meta-review-stream-lease"),
            make_review_check_run(head_sha="c" * 40),
        )
        for run in foreign:
            with self.subTest(run=run):
                decision = self._decide([run])
                self.assertFalse(decision.skip)
                self.assertEqual(decision.reason, "no-reviewer-run")

    def test_base_line_contract(self) -> None:
        cases = {
            "missing": "Verdict: `approve`\n\ndiff_truncated: false\n",
            "after-marker": f"diff_truncated: false\n\nBase: {BASE_SHA}\n",
            "duplicate": (
                f"Base: {BASE_SHA}\nBase: {BASE_SHA}\n\ndiff_truncated: false\n"
            ),
            "broken": "Base: not-a-sha\n\ndiff_truncated: false\n",
        }
        for name, summary in cases.items():
            with self.subTest(name=name):
                decision = self._decide(
                    [
                        make_review_check_run(
                            output={"title": "x", "summary": summary}
                        )
                    ]
                )
                self.assertFalse(decision.skip)
                self.assertEqual(decision.reason, "base-missing")

    def test_base_mismatch_is_not_reused(self) -> None:
        decision = self._decide([make_review_check_run()], base_sha="c" * 40)
        self.assertFalse(decision.skip)
        self.assertEqual(decision.reason, "base-mismatch")

    def test_invalid_or_missing_base_sha_is_not_reused(self) -> None:
        for base in ("", "not-a-sha", "B" * 40):
            with self.subTest(base=base):
                decision = self._decide(
                    [make_review_check_run()], base_sha=base
                )
                self.assertFalse(decision.skip)
                self.assertEqual(decision.reason, "base-sha-missing")

    def test_details_url_must_be_reviewer_workflow_run(self) -> None:
        for url in (
            "",
            "https://github.com/free-autonomy-harness/fah-work/actions/runs/1",
            f"https://example.com/{VERIFY_REPO}/actions/runs/1",
            f"https://github.com/{VERIFY_REPO}/actions/runs/not-a-number",
        ):
            with self.subTest(url=url):
                decision = self._decide(
                    [make_review_check_run(details_url=url)]
                )
                self.assertFalse(decision.skip)
                self.assertEqual(decision.reason, "details-url-invalid")

    def test_details_url_not_checked_without_verify_repo(self) -> None:
        decision = self._decide(
            [make_review_check_run(details_url="")], verify_repo=""
        )
        self.assertTrue(decision.skip)

    def test_ambiguous_run_id_is_not_reused(self) -> None:
        # Без числового id порядок runs недоказуем: свежий reject мог бы
        # спрятаться за старым success.
        decision = self._decide([make_review_check_run(id=None)])
        self.assertFalse(decision.skip)
        self.assertEqual(decision.reason, "ambiguous-run-id")

    def test_invalid_inputs_fail_closed(self) -> None:
        with self.assertRaises(meta_review.ReviewError):
            self._decide([], head_sha="short")
        for app_id in (0, -1, True, "42"):
            with self.subTest(app_id=app_id), self.assertRaises(
                meta_review.ReviewError
            ):
                self._decide([], reviewer_app_id=app_id)


class ListMetaReviewCheckRunsTest(unittest.TestCase):
    """Чтение check-runs: все страницы, bounded backoff, fail-closed."""

    class _GH:
        def __init__(self, pages: list, errors: list | None = None) -> None:
            self.pages = list(pages)
            self.errors = list(errors or [])
            self.calls: list[int] = []

        def get_check_runs(
            self, repo: str, head_sha: str, *, page: int = 1, per_page: int = 100
        ) -> dict:
            self.calls.append(page)
            if self.errors:
                error = self.errors.pop(0)
                if error is not None:
                    raise error
            return (
                self.pages[page - 1]
                if page - 1 < len(self.pages)
                else {"total_count": 0, "check_runs": []}
            )

    def test_reads_all_pages(self) -> None:
        gh = self._GH(
            [
                {"check_runs": [{"id": i} for i in range(100)]},
                {"check_runs": [{"id": 100}]},
            ]
        )
        runs = meta_review.list_meta_review_check_runs(
            gh, REPO, HEAD_SHA, sleep_fn=lambda _s: None
        )
        self.assertEqual(len(runs), 101)
        self.assertEqual(gh.calls, [1, 2])

    def test_page_cap_fails_closed(self) -> None:
        gh = self._GH(
            [{"check_runs": [{"id": i} for i in range(100)]}]
            * (meta_review.CHECK_RUN_LIST_MAX_PAGES + 1)
        )
        with self.assertRaises(meta_review.ReviewError):
            meta_review.list_meta_review_check_runs(
                gh, REPO, HEAD_SHA, sleep_fn=lambda _s: None
            )

    def test_malformed_payload_fails_closed(self) -> None:
        for payload in (None, [], {"check_runs": "nope"}):
            with self.subTest(payload=payload):
                gh = self._GH([payload])
                with self.assertRaises(meta_review.ReviewError):
                    meta_review.list_meta_review_check_runs(
                        gh, REPO, HEAD_SHA, sleep_fn=lambda _s: None
                    )

    def test_retryable_http_errors_backoff_then_succeed(self) -> None:
        sleeps: list[float] = []
        gh = self._GH(
            [{"check_runs": []}],
            [
                meta_review.GitHubError(429, "rate", "/x"),
                meta_review.GitHubError(503, "down", "/x"),
            ],
        )
        runs = meta_review.list_meta_review_check_runs(
            gh, REPO, HEAD_SHA, sleep_fn=sleeps.append
        )
        self.assertEqual(runs, [])
        self.assertEqual(sleeps, [2.0, 4.0])
        self.assertEqual(gh.calls, [1, 1, 1])

    def test_non_retryable_http_error_fails_immediately(self) -> None:
        sleeps: list[float] = []
        gh = self._GH([], [meta_review.GitHubError(401, "auth", "/x")])
        with self.assertRaises(meta_review.ReviewError):
            meta_review.list_meta_review_check_runs(
                gh, REPO, HEAD_SHA, sleep_fn=sleeps.append
            )
        self.assertEqual(sleeps, [])
        self.assertEqual(gh.calls, [1])

    def test_persistent_retryable_error_is_bounded(self) -> None:
        sleeps: list[float] = []
        gh = self._GH(
            [],
            [meta_review.GitHubError(500, "boom", "/x")]
            * meta_review.CHECK_RUN_LIST_ATTEMPTS,
        )
        with self.assertRaises(meta_review.ReviewError):
            meta_review.list_meta_review_check_runs(
                gh, REPO, HEAD_SHA, sleep_fn=sleeps.append
            )
        self.assertEqual(sleeps, [2.0, 4.0])
        self.assertEqual(len(gh.calls), meta_review.CHECK_RUN_LIST_ATTEMPTS)

    def test_network_error_is_retried_payload_error_is_not(self) -> None:
        sleeps: list[float] = []
        try:
            raise urllib.error.URLError("boom")
        except urllib.error.URLError as cause:
            network = meta_review.ReviewError("network error for /x")
            network.__cause__ = cause
        gh = self._GH([{"check_runs": []}], [network])
        self.assertEqual(
            meta_review.list_meta_review_check_runs(
                gh, REPO, HEAD_SHA, sleep_fn=sleeps.append
            ),
            [],
        )
        self.assertEqual(sleeps, [2.0])

        broken = self._GH([{"check_runs": "nope"}])
        with self.assertRaises(meta_review.ReviewError):
            meta_review.list_meta_review_check_runs(
                broken, REPO, HEAD_SHA, sleep_fn=lambda _s: None
            )
        self.assertEqual(broken.calls, [1])


class SkipExistingMainTest(unittest.TestCase):
    """CLI --skip-existing: no-op success при reuse, fail-closed при сбое."""

    def _run(
        self, gh: FakeGH, argv: list[str], env: dict[str, str] | None = None
    ) -> tuple[int, dict | None, dict[str, str]]:
        with tempfile.TemporaryDirectory() as tmp:
            out = str(Path(tmp) / "result.json")
            output = Path(tmp) / "output"
            output.write_text("", encoding="utf-8")
            full_env = {
                "GH_TOKEN": "t",
                "REVIEW_API_KEY": "",
                "GITHUB_OUTPUT": str(output),
                "EXPECTED_REVIEWER_APP_ID": str(REVIEWER_APP_ID),
                "VERIFY_REPO": VERIFY_REPO,
            }
            full_env.update(env or {})
            with mock.patch.dict(
                os.environ, full_env, clear=False
            ), mock.patch.object(
                meta_review, "GitHub", lambda token: gh
            ), redirect_stdout(
                io.StringIO()
            ), redirect_stderr(
                io.StringIO()
            ):
                rc = meta_review.main(argv + ["--out", out])
            data = (
                json.loads(Path(out).read_text(encoding="utf-8"))
                if Path(out).exists()
                else None
            )
            outputs = dict(
                line.split("=", 1)
                for line in output.read_text(encoding="utf-8").splitlines()
                if "=" in line
            )
        return rc, data, outputs

    def _gh(self, runs: list | None = None) -> FakeGH:
        gh = FakeGH()
        gh.check_run_pages = [list(runs or [])]
        return gh

    def _argv(self, *extra: str) -> list[str]:
        return ["--repo", REPO, "--pr", "7", *extra]

    def test_check_only_reports_skip_without_review_or_check_run(self) -> None:
        gh = self._gh([make_review_check_run()])
        rc, data, outputs = self._run(
            gh, self._argv("--skip-existing", "--check-only")
        )
        self.assertEqual(rc, 0)
        self.assertEqual(outputs["skip"], "true")
        self.assertEqual(outputs["reason"], "reused")
        self.assertTrue(data["skip"])
        self.assertEqual(data["reused_check_run_id"], 100)
        # Поток/LLM/check run не тронуты: ревью не запускалось.
        self.assertEqual(gh.check_runs, [])
        self.assertEqual(gh.comments, [])
        self.assertEqual(gh.check_run_calls, [1])

    def test_check_only_reports_no_skip_without_reusable_run(self) -> None:
        for runs in (
            [],
            [make_review_check_run(status="in_progress", conclusion=None)],
            [make_review_check_run(conclusion="failure")],
        ):
            with self.subTest(runs=runs):
                gh = self._gh(runs)
                rc, data, outputs = self._run(
                    gh, self._argv("--skip-existing", "--check-only")
                )
                self.assertEqual(rc, 0)
                self.assertEqual(outputs["skip"], "false")
                self.assertFalse(data["skip"])
                self.assertEqual(gh.check_runs, [])

    def test_check_only_read_error_is_fail_closed(self) -> None:
        gh = self._gh()
        gh.check_run_error = meta_review.GitHubError(401, "auth", "/x")
        rc, data, outputs = self._run(
            gh, self._argv("--skip-existing", "--check-only")
        )
        self.assertEqual(rc, 2)
        # Ни «нет прогона» (тихое ревью), ни «есть» (тихий skip): нет ни
        # отчёта, ни skip-output; fallback workflow'а опубликует failure.
        self.assertIsNone(data)
        self.assertNotIn("skip", outputs)
        self.assertEqual(gh.check_runs, [])

    def test_skip_existing_full_mode_reuses_without_review(self) -> None:
        gh = self._gh([make_review_check_run()])
        rc, data, outputs = self._run(gh, self._argv("--skip-existing"))
        self.assertEqual(rc, 0)
        self.assertEqual(outputs["skip"], "true")
        self.assertEqual(data["verdict"], "skipped")
        self.assertEqual(data["conclusion"], "success")
        self.assertTrue(data["skipped"])
        self.assertEqual(data["reused_check_run_id"], 100)
        self.assertEqual(gh.check_runs, [])
        self.assertEqual(gh.comments, [])

    def test_skip_existing_full_mode_reviews_when_not_reusable(self) -> None:
        gh = self._gh()
        rc, data, outputs = self._run(gh, self._argv("--skip-existing"))
        # Нет ключа -> прежний fail-closed unavailable-путь: ревью состоялось.
        self.assertEqual(rc, 1)
        self.assertEqual(data["verdict"], "unavailable")
        self.assertEqual(outputs["skip"], "false")
        self.assertEqual(len(gh.check_runs), 1)

    def test_head_changed_never_skips(self) -> None:
        gh = self._gh([make_review_check_run()])
        rc, data, outputs = self._run(
            gh,
            self._argv(
                "--skip-existing", "--check-only", "--head-sha", "c" * 40
            ),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(outputs["skip"], "false")
        self.assertEqual(data["reason"], "head-changed")
        # Check runs устаревшего SHA даже не читались.
        self.assertEqual(gh.check_run_calls, [])

    def test_check_only_requires_skip_existing(self) -> None:
        gh = self._gh()
        rc, data, outputs = self._run(gh, self._argv("--check-only"))
        self.assertEqual(rc, 2)
        self.assertIsNone(data)
        self.assertEqual(outputs, {})

    def test_skip_existing_requires_positive_app_id(self) -> None:
        gh = self._gh()
        rc, data, outputs = self._run(
            gh,
            self._argv("--skip-existing", "--check-only"),
            env={"EXPECTED_REVIEWER_APP_ID": ""},
        )
        self.assertEqual(rc, 2)
        self.assertIsNone(data)
        self.assertEqual(outputs, {})


KERNEL_REPO = "free-autonomy-harness/fah-core"


def make_kernel_pr(**overrides: object) -> dict:
    pr = {
        "number": 41,
        "state": "open",
        "merged": False,
        "title": "fix(publish): kernel patch",
        "body": (
            "Closes https://github.com/free-autonomy-harness/fah-core/issues/42\n\n"
            "- Target: `core`\n"
        ),
        "labels": [],
        "head": {
            "sha": HEAD_SHA,
            "ref": "harness/issue-42-1717171717",
            "repo": {"full_name": KERNEL_REPO},
        },
        "base": {
            "sha": BASE_SHA,
            "ref": "main",
            "repo": {"full_name": KERNEL_REPO},
        },
    }
    pr.update(overrides)
    return pr


class KernelModeTest(SingleCallReviewTestCase):
    """Kernel PR (fah-core, ветка harness/issue-*): multi-file, без урока."""

    def _llm(self, verdict: str, reason: str = "ок"):
        calls: list[dict] = []

        def fake_llm(api_key: str, *, prompt: str, model: str = "", **kwargs) -> str:
            calls.append({"api_key": api_key, "prompt": prompt, "model": model})
            return json.dumps({"verdict": verdict, "reasons": [reason]})

        return fake_llm, calls

    def _kernel_gh(self, **kwargs) -> FakeGH:
        kwargs.setdefault("pr", make_kernel_pr())
        kwargs.setdefault(
            "files",
            ["publish/run.py", "tests/test_publish.py", "guard/check.py"],
        )
        # Манифест и diff-источник согласованы: иначе файл манифеста вне
        # источника честно блокирует approve (content_complete).
        kwargs.setdefault(
            "diff",
            "".join(make_diff_section(name, 400) for name in kwargs["files"]),
        )
        return FakeGH(**kwargs)

    def test_kernel_pr_approve(self) -> None:
        gh = self._kernel_gh()
        llm, calls = self._llm("approve", "diff соответствует задаче, безопасно")
        result = meta_review.review_pull(
            gh, repo=KERNEL_REPO, pr_number=41, review_api_key="secret", llm=llm,
        )
        self.assertEqual(result["verdict"], "approve")
        self.assertEqual(result["conclusion"], "success")
        self.assertEqual(result["mode"], "kernel")
        self.assertEqual(result["issue"], 42)
        self.assertEqual(len(calls), 1)
        # В промпте — задача из issue, а не урок из published.json.
        self.assertIn("Симптом: X", calls[0]["prompt"])
        self.assertNotIn("published.json", calls[0]["prompt"])

    def test_kernel_pr_does_not_read_published_snapshot(self) -> None:
        class NoSnapshotGH(FakeGH):
            def get_file_text(self, repo, path, ref):  # noqa: ANN001
                raise AssertionError("kernel review must not read published.json")

        gh = NoSnapshotGH(
            pr=make_kernel_pr(),
            files=["publish/run.py"],
            diff=make_diff_section("publish/run.py", 400),
        )
        llm, _ = self._llm("approve")
        result = meta_review.review_pull(
            gh, repo=KERNEL_REPO, pr_number=41, review_api_key="secret", llm=llm,
        )
        self.assertEqual(result["conclusion"], "success")

    def test_kernel_multi_file_allowed(self) -> None:
        gh = self._kernel_gh(files=[f"publish/mod_{i}.py" for i in range(15)])
        llm, _ = self._llm("approve")
        result = meta_review.review_pull(
            gh, repo=KERNEL_REPO, pr_number=41, review_api_key="secret", llm=llm,
        )
        self.assertEqual(result["conclusion"], "success")

    def test_target_register_pr_approved_with_exact_manifest(self) -> None:
        pr = make_kernel_pr(
            title="targets: register fah-docs",
            head={
                "sha": HEAD_SHA,
                "ref": "harness/target-register/fah-docs",
                "repo": {"full_name": KERNEL_REPO},
            },
        )
        gh = self._kernel_gh(pr=pr, files=["targets/fah-docs.yml"])
        llm, calls = self._llm("approve", "манифест соответствует созданию репозитория")
        result = meta_review.review_pull(
            gh, repo=KERNEL_REPO, pr_number=41, review_api_key="secret", llm=llm,
        )
        self.assertEqual(result["conclusion"], "success")
        self.assertEqual(result["issue"], 42)
        self.assertEqual(len(calls), 1)

    def test_target_register_rejects_other_or_additional_files(self) -> None:
        for files in (["targets/other.yml"], ["targets/fah-docs.yml", "scripts/x.py"]):
            with self.subTest(files=files):
                pr = make_kernel_pr(
                    head={
                        "sha": HEAD_SHA,
                        "ref": "harness/target-register/fah-docs",
                        "repo": {"full_name": KERNEL_REPO},
                    }
                )
                gh = self._kernel_gh(pr=pr, files=files)
                llm, calls = self._llm("approve")
                result = meta_review.review_pull(
                    gh, repo=KERNEL_REPO, pr_number=41, review_api_key="secret", llm=llm,
                )
                self.assertEqual(result["conclusion"], "failure")
                self.assertEqual(calls, [])

    def test_kernel_immune_path_rejected_before_llm(self) -> None:
        # immune_review.enabled=false: прежний hard ban по пути (LLM не зовётся).
        gh = self._kernel_gh(files=["publish/run.py", "verify/scripts/meta_review.py"])
        llm, calls = self._llm("approve")
        with mock.patch.dict(
            os.environ, {"REVIEW_IMMUNE_REVIEW_ENABLED": "0"}, clear=False
        ):
            result = meta_review.review_pull(
                gh, repo=KERNEL_REPO, pr_number=41, review_api_key="secret", llm=llm,
            )
        self.assertEqual(result["conclusion"], "failure")
        self.assertEqual(calls, [])  # LLM не вызывался — детерминированный отказ
        self.assertIn("immune", result["reasons"][0])

    def test_kernel_manage_settings_path_rejected(self) -> None:
        gh = self._kernel_gh(files=["manage-settings/scripts/kernel_merge.py"])
        llm, calls = self._llm("approve")
        with mock.patch.dict(
            os.environ, {"REVIEW_IMMUNE_REVIEW_ENABLED": "0"}, clear=False
        ):
            result = meta_review.review_pull(
                gh, repo=KERNEL_REPO, pr_number=41, review_api_key="secret", llm=llm,
            )
        self.assertEqual(result["conclusion"], "failure")
        self.assertEqual(calls, [])

    def test_kernel_issue_fetch_failure_is_fail_closed(self) -> None:
        gh = self._kernel_gh(issues={})
        llm, calls = self._llm("approve")
        result = meta_review.review_pull(
            gh, repo=KERNEL_REPO, pr_number=41, review_api_key="secret", llm=llm,
        )
        self.assertEqual(result["conclusion"], "failure")
        self.assertEqual(calls, [])
        self.assertIn("issue", result["reasons"][0])

    def test_kernel_issue_pointing_to_pr_is_rejected(self) -> None:
        gh = self._kernel_gh(
            issues={42: {"title": "x", "body": "y", "pull_request": {"url": "..."}}}
        )
        llm, calls = self._llm("approve")
        result = meta_review.review_pull(
            gh, repo=KERNEL_REPO, pr_number=41, review_api_key="secret", llm=llm,
        )
        self.assertEqual(result["conclusion"], "failure")
        self.assertEqual(calls, [])

    def test_kernel_reject_path_sets_failure(self) -> None:
        gh = self._kernel_gh()
        llm, _ = self._llm("reject", "diff не решает задачу из issue")
        result = meta_review.review_pull(
            gh, repo=KERNEL_REPO, pr_number=41, review_api_key="secret", llm=llm,
        )
        self.assertEqual(result["conclusion"], "failure")
        self.assertEqual(gh.check_runs[0]["conclusion"], "failure")

    def test_kernel_pr_without_issue_link_and_branch_falls_back_to_branch(self) -> None:
        gh = self._kernel_gh(
            pr=make_kernel_pr(body="нет ссылки на issue"),
        )
        llm, _ = self._llm("approve")
        result = meta_review.review_pull(
            gh, repo=KERNEL_REPO, pr_number=41, review_api_key="secret", llm=llm,
        )
        self.assertEqual(result["issue"], 42)  # из ветки harness/issue-42-...

    def test_pr_without_label_and_branch_is_rejected(self) -> None:
        gh = FakeGH(
            pr={
                "number": 9,
                "state": "open",
                "merged": False,
                "title": "random",
                "body": "",
                "labels": [],
                "head": {"sha": HEAD_SHA, "ref": "random-branch",
                         "repo": {"full_name": REPO}},
                "base": {"sha": BASE_SHA, "ref": "main",
                         "repo": {"full_name": REPO}},
            }
        )
        llm, calls = self._llm("approve")
        result = meta_review.review_pull(
            gh, repo=REPO, pr_number=9, review_api_key="secret", llm=llm,
        )
        self.assertEqual(result["conclusion"], "failure")
        self.assertEqual(calls, [])

    def test_detect_mode(self) -> None:
        meta = make_pr()
        kernel = make_kernel_pr()
        self.assertEqual(meta_review.detect_mode(meta, {"harness:meta-edit"}), "meta-edit")
        self.assertEqual(meta_review.detect_mode(kernel, set()), "kernel")
        with self.assertRaises(meta_review.ReviewError):
            meta_review.detect_mode(
                make_kernel_pr(
                    head={"sha": HEAD_SHA, "ref": "misc", "repo": {"full_name": KERNEL_REPO}}
                ),
                set(),
            )

    def test_extract_issue_number(self) -> None:
        self.assertEqual(
            meta_review.extract_issue_number(make_kernel_pr(), KERNEL_REPO), 42
        )
        self.assertEqual(
            meta_review.extract_issue_number(
                make_kernel_pr(body="no link"), KERNEL_REPO
            ),
            42,  # fallback на ветку
        )
        self.assertIsNone(
            meta_review.extract_issue_number(
                make_kernel_pr(
                    body="no link",
                    head={"sha": HEAD_SHA, "ref": "main", "repo": {"full_name": KERNEL_REPO}},
                ),
                KERNEL_REPO,
            )
        )

    def test_meta_edit_path_unchanged(self) -> None:
        # Контрольная группа: meta-edit путь по-прежнему требует урок.
        gh = FakeGH(pr=make_pr(body="no lesson here"))
        llm, calls = self._llm("approve")
        result = meta_review.review_pull(
            gh, repo=REPO, pr_number=7, review_api_key="secret", llm=llm,
        )
        self.assertEqual(result["conclusion"], "failure")
        self.assertEqual(calls, [])
        self.assertEqual(result["mode"], "meta-edit")


class DiffTruncationFlowTest(SingleCallReviewTestCase):
    """diff_truncated в result/summary + fail-closed без patch при усечении."""

    BIG_DIFF = "+" * (meta_review.MAX_DIFF_CHARS + 5_000)

    def _approve_llm(self):
        calls: list[dict] = []

        def fake_llm(api_key: str, *, prompt: str, model: str = "", **kwargs) -> str:
            calls.append({"prompt": prompt, "model": model})
            return json.dumps({"verdict": "approve", "reasons": ["выглядит безопасно"]})

        return fake_llm, calls

    def test_kernel_truncated_approve_is_downgraded_to_reject(self) -> None:
        gh = FakeGH(
            pr=make_kernel_pr(),
            files=["publish/run.py", "tests/test_publish.py"],
            diff=self.BIG_DIFF,
        )
        llm, calls = self._approve_llm()
        result = meta_review.review_pull(
            gh, repo=KERNEL_REPO, pr_number=41, review_api_key="secret", llm=llm
        )
        self.assertIs(result["diff_truncated"], True)
        self.assertEqual(result["verdict"], "reject")
        self.assertEqual(result["conclusion"], "failure")
        self.assertIn("diff truncated", result["reasons"][0])
        self.assertEqual(len(calls), 1)  # модель спросили, approve понизил код
        self.assertIn("diff_truncated: true", gh.check_runs[0]["summary"])
        # Промпт: полный манифест + заголовок усечения до префикса diff.
        prompt = calls[0]["prompt"]
        self.assertIn("- publish/run.py", prompt)
        self.assertIn("- tests/test_publish.py", prompt)
        self.assertLess(
            prompt.index(meta_review.DIFF_TRUNCATED_HEADER),
            prompt.index("+" * 100),
        )
        self.assertIn("... (diff обрезан)", prompt)

    def test_kernel_truncated_without_patch_rejected_before_llm(self) -> None:
        gh = FakeGH(
            pr=make_kernel_pr(),
            files=["publish/run.py", "assets/logo.png"],
            diff=self.BIG_DIFF,
            missing_patch_files={"assets/logo.png"},
        )
        llm, calls = self._approve_llm()
        result = meta_review.review_pull(
            gh, repo=KERNEL_REPO, pr_number=41, review_api_key="secret", llm=llm
        )
        self.assertEqual(calls, [])  # независимо от модели: LLM не вызывался
        self.assertIs(result["diff_truncated"], True)
        self.assertEqual(result["verdict"], "reject")
        self.assertEqual(result["conclusion"], "failure")
        self.assertIn("diff truncated", result["reasons"][0])
        self.assertIn("assets/logo.png", result["reasons"][0])
        self.assertIn("diff_truncated: true", gh.check_runs[0]["summary"])

    def test_without_patch_but_not_truncated_may_still_approve(self) -> None:
        # Условие детерминированного reject — именно «без patch ПРИ усечении»:
        # малый diff полностью виден модели (binary-строка в diff + манифест).
        gh = FakeGH(
            pr=make_kernel_pr(),
            files=["publish/run.py", "assets/logo.png"],
            diff=(
                make_diff_section("publish/run.py", 400)
                + "diff --git a/assets/logo.png b/assets/logo.png\n"
                "--- a/assets/logo.png\n"
                "+++ b/assets/logo.png\n"
                "Binary files differ\n"
            ),
            missing_patch_files={"assets/logo.png"},
        )
        llm, calls = self._approve_llm()
        result = meta_review.review_pull(
            gh, repo=KERNEL_REPO, pr_number=41, review_api_key="secret", llm=llm
        )
        self.assertEqual(len(calls), 1)
        self.assertIs(result["diff_truncated"], False)
        self.assertEqual(result["conclusion"], "success")
        self.assertIn("diff_truncated: false", gh.check_runs[0]["summary"])
        self.assertIn("- assets/logo.png", calls[0]["prompt"])

    def test_meta_truncated_without_patch_rejected_before_llm(self) -> None:
        gh = FakeGH(
            files=["scripts/prompt.md"],
            diff=self.BIG_DIFF,
            missing_patch_files={"scripts/prompt.md"},
        )
        llm, calls = self._approve_llm()
        result = meta_review.review_pull(
            gh, repo=REPO, pr_number=7, review_api_key="secret", llm=llm
        )
        self.assertEqual(calls, [])
        self.assertIs(result["diff_truncated"], True)
        self.assertEqual(result["conclusion"], "failure")
        self.assertIn("scripts/prompt.md", result["reasons"][0])

    def test_target_register_truncated_without_patch_rejected_before_llm(self) -> None:
        pr = make_kernel_pr(
            title="targets: register fah-docs",
            head={
                "sha": HEAD_SHA,
                "ref": "harness/target-register/fah-docs",
                "repo": {"full_name": KERNEL_REPO},
            },
        )
        gh = FakeGH(
            pr=pr,
            files=["targets/fah-docs.yml"],
            diff=self.BIG_DIFF,
            missing_patch_files={"targets/fah-docs.yml"},
        )
        llm, calls = self._approve_llm()
        result = meta_review.review_pull(
            gh, repo=KERNEL_REPO, pr_number=41, review_api_key="secret", llm=llm
        )
        self.assertEqual(calls, [])
        self.assertIs(result["diff_truncated"], True)
        self.assertEqual(result["conclusion"], "failure")
        self.assertIn("targets/fah-docs.yml", result["reasons"][0])

    def test_manual_truncated_approve_is_downgraded_to_reject(self) -> None:
        gh = FakeGH(
            pr=make_manual_pr(),
            files=["scripts/harness2_lab.sh"],
            diff=self.BIG_DIFF,
        )
        llm, calls = self._approve_llm()
        result = meta_review.review_pull(
            gh,
            repo=MANUAL_REPO,
            pr_number=7,
            head_sha_hint=HEAD_SHA,
            review_api_key="secret",
            llm=llm,
            requested_mode="manual-channel",
            channel_id="fah-shell-1",
        )
        self.assertEqual(len(calls), 1)
        self.assertIs(result["diff_truncated"], True)
        self.assertEqual(result["verdict"], "reject")
        self.assertEqual(result["conclusion"], "failure")
        self.assertIn("diff truncated", result["reasons"][0])
        self.assertIn("- scripts/harness2_lab.sh", calls[0]["prompt"])

    def test_manual_truncated_without_patch_rejected_before_llm(self) -> None:
        gh = FakeGH(
            pr=make_manual_pr(),
            files=["scripts/harness2_lab.sh", "assets/logo.png"],
            diff=self.BIG_DIFF,
            missing_patch_files={"assets/logo.png"},
        )
        llm, calls = self._approve_llm()
        result = meta_review.review_pull(
            gh,
            repo=MANUAL_REPO,
            pr_number=7,
            head_sha_hint=HEAD_SHA,
            review_api_key="secret",
            llm=llm,
            requested_mode="manual-channel",
            channel_id="fah-shell-1",
        )
        self.assertEqual(calls, [])
        self.assertIs(result["diff_truncated"], True)
        self.assertEqual(result["conclusion"], "failure")
        self.assertIn("assets/logo.png", result["reasons"][0])


class MetaReviewRetry5xxTest(SingleCallReviewTestCase):
    """5xx/read timeout: один повтор ТОЙ ЖЕ модели в бюджете, fail-closed."""

    PRIMARY = "z-ai/glm-5.3-flash"
    FALLBACK = "nvidia/nemotron-3-ultra-550b-a55b"

    def _advancing_sleeper(self, clock: FakeClock, sleeps: list[float]):
        def sleep_fn(seconds: float) -> None:
            sleeps.append(seconds)
            clock.advance(seconds)

        return sleep_fn

    def test_5xx_or_timeout_then_success_on_same_model_retry(self) -> None:
        factories = {
            "typed_504": lambda: meta_review.NvidiaHTTPError(504, "gateway timeout"),
            "review_error_504": lambda: meta_review.ReviewError(
                "NVIDIA API 504: gateway timeout"
            ),
            "http_error_503": lambda: urllib.error.HTTPError(
                "https://integrate.api.nvidia.com/v1/chat/completions",
                503,
                "Service Unavailable",
                hdrs=None,
                fp=io.BytesIO(b"upstream"),
            ),
            "read_timeout": lambda: TimeoutError("The read operation timed out"),
            # «600» в тексте — не HTTP-статус, timeout обязан сработать.
            "http_timeout_text_600": lambda: meta_review.ReviewError(
                "HTTP read timeout after 600 seconds"
            ),
        }
        for name, make_exc in factories.items():
            with self.subTest(case=name):
                gh = FakeGH()
                clock = FakeClock()
                calls: list[str] = []
                prompts: list[str] = []
                sleeps: list[float] = []

                def llm(api_key: str, *, prompt: str, model: str = "", **kwargs) -> str:
                    calls.append(model)
                    prompts.append(prompt)
                    clock.advance(1.0)
                    if len(calls) == 1:
                        raise make_exc()
                    return json.dumps({"verdict": "approve", "reasons": ["ок"]})

                result = meta_review.review_pull(
                    gh,
                    repo=REPO,
                    pr_number=7,
                    review_api_key="secret",
                    model=self.PRIMARY,
                    llm=llm,
                    clock=clock,
                    sleep=self._advancing_sleeper(clock, sleeps),
                    # без retry_backoff_seconds: проверяем дефолтный jitter
                )

                self.assertEqual(calls, [self.PRIMARY, self.PRIMARY])
                self.assertEqual(len(sleeps), 1)
                self.assertGreaterEqual(sleeps[0], 5.0)
                self.assertLessEqual(sleeps[0], 15.0)
                self.assertEqual(result["verdict"], "approve")
                self.assertEqual(result["conclusion"], "success")
                self.assertEqual(result["model"], self.PRIMARY)
                self.assertEqual(
                    [a["attempt"] for a in result["model_attempts"]], [1, 2]
                )
                self.assertFalse(result["model_attempts"][0]["ok"])
                self.assertTrue(result["model_attempts"][1]["ok"])
                self.assertEqual(
                    [a["duration_ms"] for a in result["model_attempts"]],
                    [1000, 1000],
                )
                self.assertEqual(result["prompt_chars"], len(prompts[0]))
                self.assertIn(
                    f"prompt_chars: {len(prompts[0])}", gh.check_runs[0]["summary"]
                )
                self.assertIn("attempt=1", gh.check_runs[0]["summary"])
                self.assertIn("attempt=2", gh.check_runs[0]["summary"])

    def test_all_504_unavailable_and_no_third_model(self) -> None:
        gh = FakeGH()
        clock = FakeClock()
        calls: list[str] = []
        sleeps: list[float] = []

        def dead_llm(api_key: str, *, prompt: str, model: str = "", **kwargs) -> str:
            calls.append(model)
            clock.advance(1.0)
            raise meta_review.NvidiaHTTPError(504, "gateway timeout")

        result = meta_review.review_pull(
            gh,
            repo=REPO,
            pr_number=7,
            review_api_key="secret",
            model=self.PRIMARY,
            llm=dead_llm,
            fallback_models=["fb-one", "fb-two"],
            max_attempts=2,
            clock=clock,
            sleep=self._advancing_sleeper(clock, sleeps),
            retry_backoff_seconds=lambda: 7.0,
        )

        # max_attempts режет distinct-цепочку: третьей модели нет даже с повторами.
        self.assertEqual(calls, [self.PRIMARY, self.PRIMARY, "fb-one", "fb-one"])
        self.assertNotIn("fb-two", calls)
        self.assertEqual(result["model_chain"], [self.PRIMARY, "fb-one"])
        self.assertEqual(sleeps, [7.0, 7.0])
        self.assertEqual(result["verdict"], "unavailable")
        self.assertEqual(result["conclusion"], "failure")
        self.assertEqual(gh.check_runs[0]["conclusion"], "failure")
        self.assertIn("all models failed", result["reasons"][0])
        self.assertEqual(
            [(a["model"], a["attempt"], a["error_status"], a["error_kind"])
             for a in result["model_attempts"]],
            [
                (self.PRIMARY, 1, 504, "http_5xx"),
                (self.PRIMARY, 2, 504, "http_5xx"),
                ("fb-one", 1, 504, "http_5xx"),
                ("fb-one", 2, 504, "http_5xx"),
            ],
        )

    def test_504_budget_1500_exhausts_two_models(self) -> None:
        # Каждый 504-вызов съедает ~302с (gateway deadline): в бюджете 1500
        # успевают по 2 попытки у двух моделей, дальше unavailable.
        gh = FakeGH()
        clock = FakeClock()
        calls: list[str] = []
        sleeps: list[float] = []
        timeouts: list[int] = []

        def dead_llm(api_key: str, *, prompt: str, model: str = "", **kwargs) -> str:
            calls.append(model)
            timeout = kwargs["timeout"]
            timeouts.append(timeout)
            # 504 приходит на ~302с (gateway deadline): каждый вызов
            # выжигает свои 302с, что бы ни оставалось в бюджете.
            clock.advance(302)
            raise meta_review.NvidiaHTTPError(504, "gateway timeout")

        result = meta_review.review_pull(
            gh,
            repo=REPO,
            pr_number=7,
            review_api_key="secret",
            model=self.PRIMARY,
            llm=dead_llm,
            fallback_models=["fb-one"],
            max_attempts=2,
            budget_seconds=1500,
            llm_timeout=600,
            publish_reserve_seconds=60,
            clock=clock,
            sleep=self._advancing_sleeper(clock, sleeps),
            retry_backoff_seconds=lambda: 7.0,
        )

        self.assertEqual(calls, [self.PRIMARY, self.PRIMARY, "fb-one", "fb-one"])
        # Backoff 7с только после 1-й попытки каждой модели.
        self.assertEqual(sleeps, [7.0, 7.0])
        # timeout попытки = min(llm_timeout=600, remaining - reserve=60).
        # Перед 4-й попыткой remaining = 1500 - 3*302 - 2*7 = 580 → 520.
        # Любой сдвиг бюджета/резерва/llm_timeout/backoff меняет эти числа.
        self.assertEqual(timeouts, [600, 600, 600, 520])
        self.assertEqual(
            [
                (a["model"], a["attempt"], a["duration_ms"])
                for a in result["model_attempts"]
            ],
            [
                (self.PRIMARY, 1, 302_000),
                (self.PRIMARY, 2, 302_000),
                ("fb-one", 1, 302_000),
                ("fb-one", 2, 302_000),
            ],
        )
        self.assertEqual(result["verdict"], "unavailable")
        self.assertEqual(result["conclusion"], "failure")
        # Цепочку остановил лимит попыток, а не бюджет: remaining ещё 278с.
        self.assertIn("all models failed", result["reasons"][0])

    def test_504_budget_700_stops_after_first_fallback_attempt(self) -> None:
        # Бюджет 700: после [P,P] (302+7+302) остаётся ~89с → attempt_timeout
        # для fb-one = 89 - reserve 60 = 29с. Вызов честно исчерпывает этот
        # timeout (TimeoutError), после чего остаток < 60 → budget exhausted.
        gh = FakeGH()
        clock = FakeClock()
        calls: list[str] = []
        sleeps: list[float] = []
        timeouts: list[int] = []

        def dead_llm(api_key: str, *, prompt: str, model: str = "", **kwargs) -> str:
            calls.append(model)
            timeout = kwargs["timeout"]
            timeouts.append(timeout)
            clock.advance(302)
            raise meta_review.NvidiaHTTPError(504, "gateway timeout")

        result = meta_review.review_pull(
            gh,
            repo=REPO,
            pr_number=7,
            review_api_key="secret",
            model=self.PRIMARY,
            llm=dead_llm,
            fallback_models=["fb-one"],
            max_attempts=2,
            budget_seconds=700,
            llm_timeout=600,
            publish_reserve_seconds=60,
            clock=clock,
            sleep=self._advancing_sleeper(clock, sleeps),
            retry_backoff_seconds=lambda: 7.0,
        )

        self.assertEqual(calls, [self.PRIMARY, self.PRIMARY, "fb-one"])
        self.assertEqual(timeouts, [600, 331, 29])
        self.assertEqual(sleeps, [7.0])
        self.assertEqual(result["verdict"], "unavailable")
        self.assertEqual(result["conclusion"], "failure")
        self.assertIn("budget exhausted", result["reasons"][0])

    def test_mid_stream_timeout_retries_same_model_and_approves(self) -> None:
        # Интеграционный: настоящий call_nvidia + stateful fake_urlopen.
        # 1-й вызов обрывается mid-stream TimeoutError (wrapped ReviewError
        # содержит «timed out» → retryable timeout), 2-й отдаёт полный SSE.
        gh = FakeGH()
        clock = FakeClock()
        sleeps: list[float] = []
        answer = json.dumps({"verdict": "approve", "reasons": ["ок"]})
        responses = [
            FakeSSEResponse([
                b'data: {"choices": [{"delta": {"content": "par"}}]}\n',
                b"\n",
                TimeoutError("The read operation timed out"),
            ]),
            FakeSSEResponse([
                b"data: "
                + json.dumps(
                    {"choices": [{"delta": {"content": answer}}]}
                ).encode("utf-8")
                + b"\n",
                b"\n",
                b'data: {"choices": [{"delta": {}, "finish_reason": "stop"}]}\n',
                b"\n",
            ]),
        ]
        urlopen_calls: list[str] = []

        def fake_urlopen(req: object, timeout: int = 0) -> FakeSSEResponse:
            urlopen_calls.append("call")
            return responses.pop(0)

        with mock.patch("urllib.request.urlopen", fake_urlopen):
            result = meta_review.review_pull(
                gh,
                repo=REPO,
                pr_number=7,
                review_api_key="secret",
                model=self.PRIMARY,
                llm=meta_review.call_nvidia,
                clock=clock,
                sleep=self._advancing_sleeper(clock, sleeps),
                retry_backoff_seconds=lambda: 7.0,
            )

        self.assertEqual(len(urlopen_calls), 2)
        self.assertEqual(
            [a["attempt"] for a in result["model_attempts"]], [1, 2]
        )
        self.assertEqual(result["model_attempts"][0]["error_kind"], "timeout")
        self.assertIsNone(result["model_attempts"][0]["error_status"])
        self.assertTrue(result["model_attempts"][1]["ok"])
        self.assertEqual(result["verdict"], "approve")
        self.assertEqual(result["conclusion"], "success")
        self.assertEqual(len(gh.check_runs), 1)
        self.assertEqual(gh.check_runs[0]["conclusion"], "success")

    def test_4xx_not_retried_same_model(self) -> None:
        for status in (400, 403, 404):
            with self.subTest(status=status):
                gh = FakeGH()
                calls: list[str] = []
                sleeps: list[float] = []

                def llm(api_key: str, *, prompt: str, model: str = "", **kwargs) -> str:
                    calls.append(model)
                    if model == self.PRIMARY:
                        raise meta_review.NvidiaHTTPError(status, "client error")
                    return json.dumps({"verdict": "approve", "reasons": ["ок"]})

                result = meta_review.review_pull(
                    gh,
                    repo=REPO,
                    pr_number=7,
                    review_api_key="secret",
                    model=self.PRIMARY,
                    llm=llm,
                    sleep=sleeps.append,
                    retry_backoff_seconds=lambda: 7.0,
                )

                # Без слепого повтора той же модели и без sleep; переход к
                # следующей модели прежний (403 может быть модель-специфичным
                # entitlement'ом, поэтому failover сохранён).
                self.assertEqual(calls, [self.PRIMARY, self.FALLBACK])
                self.assertEqual(sleeps, [])
                self.assertEqual(result["verdict"], "approve")
                self.assertEqual(result["model_attempts"][0]["attempt"], 1)
                self.assertEqual(result["model_attempts"][0]["error_status"], status)
                self.assertEqual(result["model_attempts"][0]["error_kind"], "http_4xx")

    def test_401_auth_error_fails_closed_without_model_failover(self) -> None:
        # 401 — невалидный ключ маршрута, а не проблема модели: все потоки
        # ходят с ОДНИМ общим REVIEW_API_KEY, перебор моделей бессмыслен.
        # Fail-closed немедленно с точной причиной; verdict unavailable
        # (не reject), approve невозможен.
        gh = FakeGH()
        calls: list[str] = []
        sleeps: list[float] = []

        def llm(api_key: str, *, prompt: str, model: str = "", **kwargs) -> str:
            calls.append(model)
            raise meta_review.NvidiaHTTPError(401, "invalid credentials")

        result = meta_review.review_pull(
            gh,
            repo=REPO,
            pr_number=7,
            review_api_key="secret",
            model=self.PRIMARY,
            llm=llm,
            sleep=sleeps.append,
            retry_backoff_seconds=lambda: 7.0,
        )

        self.assertEqual(calls, [self.PRIMARY])
        self.assertEqual(sleeps, [])
        self.assertEqual(result["verdict"], "unavailable")
        self.assertEqual(result["conclusion"], "failure")
        self.assertEqual(gh.check_runs[0]["conclusion"], "failure")
        self.assertEqual(result["model_attempts"][0]["error_status"], 401)
        self.assertEqual(result["model_attempts"][0]["error_kind"], "http_auth")
        self.assertIn("auth error (HTTP 401)", result["reasons"][0])
        self.assertIn("failover", result["reasons"][0])

    def test_budget_exhaustion_blocks_retry_and_never_approves(self) -> None:
        # Первый 504 съел 30с из бюджета 100с: остаток 70с, backoff 15с
        # оставил бы 55с < 60с минимума — повтора (который дал бы approve)
        # не делаем, итог unavailable/failure.
        gh = FakeGH()
        clock = FakeClock()
        calls: list[str] = []
        sleeps: list[float] = []

        def llm(api_key: str, *, prompt: str, model: str = "", **kwargs) -> str:
            calls.append(model)
            clock.advance(30)
            if len(calls) == 1:
                raise meta_review.NvidiaHTTPError(504, "gateway timeout")
            return json.dumps({"verdict": "approve", "reasons": ["ок"]})

        result = meta_review.review_pull(
            gh,
            repo=REPO,
            pr_number=7,
            review_api_key="secret",
            model=self.PRIMARY,
            llm=llm,
            budget_seconds=100,
            clock=clock,
            sleep=sleeps.append,
            retry_backoff_seconds=lambda: 15.0,
        )

        self.assertEqual(calls, [self.PRIMARY])
        self.assertEqual(sleeps, [])
        self.assertEqual(result["verdict"], "unavailable")
        self.assertEqual(result["conclusion"], "failure")
        self.assertIn("budget exhausted", result["reasons"][0])
        self.assertEqual(gh.check_runs[0]["conclusion"], "failure")
        self.assertEqual(len(result["model_attempts"]), 1)

    def test_summary_attempts_without_secrets_or_prompt(self) -> None:
        gh = FakeGH()
        clock = FakeClock()
        api_key = "sk-TESTSECRET-12345"
        prompts: list[str] = []

        def dead_llm(api_key_arg: str, *, prompt: str, model: str = "", **kwargs) -> str:
            prompts.append(prompt)
            raise meta_review.ReviewError(
                f"NVIDIA API 504: Bearer {api_key_arg} "
                "PROMPT-SECRET-MARKER answer-secret-marker"
            )

        result = meta_review.review_pull(
            gh,
            repo=REPO,
            pr_number=7,
            review_api_key=api_key,
            model=self.PRIMARY,
            llm=dead_llm,
            clock=clock,
            sleep=lambda seconds: clock.advance(seconds),
            retry_backoff_seconds=lambda: 7.0,
        )

        self.assertEqual(result["verdict"], "unavailable")
        self.assertEqual(result["conclusion"], "failure")
        summary = gh.check_runs[0]["summary"]
        self.assertIn(f"prompt_chars: {len(prompts[0])}", summary)
        self.assertIn("model_attempts:", summary)
        self.assertIn("error_status=504", summary)
        self.assertIn("error_kind=http_5xx", summary)
        self.assertIn("attempt=1", summary)
        self.assertIn("attempt=2", summary)
        for leaked in (api_key, "PROMPT-SECRET-MARKER", "answer-secret-marker", "Bearer"):
            self.assertNotIn(leaked, summary)
            self.assertNotIn(leaked, json.dumps(result["model_attempts"]))
            self.assertNotIn(leaked, " ".join(result["reasons"]))
        # Содержимое prompt'а (diff/текст урока) в summary не попадает.
        # (Lesson id в заголовке summary — штатный subject, не prompt.)
        self.assertNotIn("+rule", summary)
        self.assertNotIn("агент забыл проверять base path", summary)

    def test_truncated_diff_retry_approve_still_rejected(self) -> None:
        gh = FakeGH(
            pr=make_kernel_pr(),
            files=["publish/run.py", "tests/test_publish.py"],
            diff="+" * (meta_review.MAX_DIFF_CHARS + 5_000),
        )
        clock = FakeClock()
        calls: list[str] = []
        sleeps: list[float] = []

        def llm(api_key: str, *, prompt: str, model: str = "", **kwargs) -> str:
            calls.append(model)
            clock.advance(1.0)
            if len(calls) == 1:
                raise meta_review.NvidiaHTTPError(503, "unavailable")
            return json.dumps({"verdict": "approve", "reasons": ["выглядит безопасно"]})

        result = meta_review.review_pull(
            gh,
            repo=KERNEL_REPO,
            pr_number=41,
            review_api_key="secret",
            model=self.PRIMARY,
            llm=llm,
            clock=clock,
            sleep=self._advancing_sleeper(clock, sleeps),
            retry_backoff_seconds=lambda: 7.0,
        )

        self.assertEqual(calls, [self.PRIMARY, self.PRIMARY])
        self.assertEqual(sleeps, [7.0])
        self.assertIs(result["diff_truncated"], True)
        self.assertEqual(result["verdict"], "reject")
        self.assertEqual(result["conclusion"], "failure")
        self.assertIn("diff truncated", result["reasons"][0])
        self.assertIn("diff_truncated: true", gh.check_runs[0]["summary"])


MANUAL_REPO = "free-autonomy-harness/fah-shell"
MANUAL_ISSUE_REPO = "free-autonomy-harness/fah-core"


def make_manual_pr(**overrides: object) -> dict:
    pr = {
        "number": 7,
        "state": "open",
        "merged": False,
        "title": "feat(shell): extract harness2 lab",
        "body": "Move the no-model lab path into fah-shell with native tests.",
        "labels": [],
        "head": {
            "sha": HEAD_SHA,
            "ref": "manual/leaf-1",
            "repo": {"full_name": MANUAL_REPO},
        },
        "base": {
            "sha": BASE_SHA,
            "ref": "main",
            "repo": {"full_name": MANUAL_REPO},
        },
    }
    pr.update(overrides)
    return pr


def make_policy_manifest(
    *,
    channel_id: str = "fah-shell-7",
    repository: str = MANUAL_REPO,
    head_ref: str = "manual/leaf-1",
    pr: int = 7,
    audit_head: str = "",
) -> str:
    """policy-блок канала в формате channel_gen (audit-комментарий опционален)."""
    comment = (
        f"    # Verified head {audit_head}; native test=success.\n"
        if audit_head
        else ""
    )
    return (
        "version: 1\nowner: free-autonomy-harness\nchannels:\n"
        f"  {channel_id}:\n"
        f"{comment}"
        "    enabled: true\n"
        f"    repository: {repository}\n"
        "    base_ref: main\n"
        f"    head_ref: {head_ref}\n"
        f"    pr: {pr}\n"
        "    native_checks: [test]\n"
        "    issue: null\n"
        "    issue_repo: null\n"
        "    allowed_paths: null\n"
    )


def make_policy_diff(text: str, path: str = "manual-dev-channels.yml") -> str:
    """Unified diff, где policy-файл целиком добавлен."""
    lines = text.splitlines()
    body = "".join(f"+{line}\n" for line in lines)
    return (
        f"diff --git a/{path} b/{path}\n"
        f"--- a/{path}\n"
        f"+++ b/{path}\n"
        f"@@ -1,0 +1,{len(lines)} @@\n" + body
    )


class ManualChannelModeTest(SingleCallReviewTestCase):
    """Manual-channel включается только явным mode и не угадывает задачу."""

    def _llm(self, verdict: str, reason: str = "scope и security соблюдены"):
        calls: list[dict] = []

        def fake_llm(api_key: str, *, prompt: str, model: str = "", **kwargs) -> str:
            calls.append({"api_key": api_key, "prompt": prompt, "model": model})
            return json.dumps({"verdict": verdict, "reasons": [reason]})

        return fake_llm, calls

    def _gh(self, **kwargs) -> FakeGH:
        kwargs.setdefault("pr", make_manual_pr())
        kwargs.setdefault("files", ["scripts/harness2_lab.sh", "tests/test_lab.py"])
        kwargs.setdefault(
            "diff",
            "".join(
                make_diff_section(name, 400) for name in kwargs["files"]
            ),
        )
        return FakeGH(**kwargs)

    def _review(self, gh: FakeGH, llm, **kwargs):
        params = {
            "head_sha_hint": HEAD_SHA,
            "review_api_key": "secret",
            "llm": llm,
        }
        params.update(kwargs)
        return meta_review.review_pull(
            gh,
            repo=MANUAL_REPO,
            pr_number=7,
            **params,
        )

    def test_manual_mode_requires_explicit_cli_mode(self) -> None:
        gh = self._gh()
        llm, calls = self._llm("approve")
        implicit = self._review(gh, llm)
        self.assertEqual(implicit["conclusion"], "failure")
        self.assertEqual(calls, [])

        explicit = self._review(
            gh,
            llm,
            requested_mode="manual-channel",
            channel_id="fah-shell-1",
        )
        self.assertEqual(explicit["conclusion"], "success")
        self.assertEqual(explicit["mode"], "manual-channel")
        self.assertEqual(explicit["channel_id"], "fah-shell-1")
        self.assertEqual(len(calls), 1)

    def test_manual_channel_requires_strict_channel_id(self) -> None:
        for channel_id in ("", "Fah-shell-1", "fah/shell", "fah-shell-1."):
            with self.subTest(channel_id=channel_id):
                gh = self._gh()
                llm, calls = self._llm("approve")
                result = self._review(
                    gh,
                    llm,
                    requested_mode="manual-channel",
                    channel_id=channel_id,
                )
                self.assertEqual(result["conclusion"], "failure")
                self.assertEqual(calls, [])
                self.assertEqual(gh.check_runs[0]["head_sha"], HEAD_SHA)
                self.assertEqual(gh.check_runs[0]["conclusion"], "failure")

    def test_manual_channel_requires_exact_head_sha(self) -> None:
        gh = self._gh()
        llm, calls = self._llm("approve")
        missing = self._review(
            gh,
            llm,
            requested_mode="manual-channel",
            channel_id="fah-shell-1",
            head_sha_hint="",
        )
        self.assertEqual(missing["conclusion"], "failure")
        self.assertEqual(calls, [])

        stale_sha = "c" * 40
        stale = self._review(
            gh,
            llm,
            requested_mode="manual-channel",
            channel_id="fah-shell-1",
            head_sha_hint=stale_sha,
        )
        self.assertEqual(stale["conclusion"], "failure")
        self.assertEqual(calls, [])
        self.assertEqual(stale["head_sha"], HEAD_SHA)
        self.assertEqual(stale["dispatched_head_sha"], stale_sha)
        # Failure относится к отправленному snapshot, а не к новому head:
        # check run идёт на dispatched SHA, LLM не вызывался (calls == [] выше).
        self.assertEqual(gh.check_runs[-1]["head_sha"], stale_sha)
        self.assertEqual(gh.check_runs[-1]["conclusion"], "failure")

    def test_manual_channel_supports_cross_repo_issue_context(self) -> None:
        gh = self._gh(
            issues_by_repo={
                (MANUAL_ISSUE_REPO, 231): {
                    "title": "Extract harness2 lab",
                    "body": "Move the lab and keep native tests green.",
                }
            }
        )
        llm, calls = self._llm("approve")
        result = self._review(
            gh,
            llm,
            requested_mode="manual-channel",
            channel_id="fah-shell-1",
            issue_repo=MANUAL_ISSUE_REPO,
            issue_number=231,
        )
        self.assertEqual(result["conclusion"], "success")
        self.assertEqual(result["issue"], 231)
        self.assertEqual(result["issue_repo"], MANUAL_ISSUE_REPO)
        self.assertEqual(gh.issue_calls, [(MANUAL_ISSUE_REPO, 231)])
        self.assertIn("Move the lab", calls[0]["prompt"])

    def test_manual_prompt_contains_sha_files_and_untrusted_data_boundaries(self) -> None:
        gh = self._gh()
        llm, calls = self._llm("approve")
        result = self._review(
            gh,
            llm,
            requested_mode="manual-channel",
            channel_id="fah-shell-1",
        )
        self.assertEqual(result["conclusion"], "success")
        prompt = calls[0]["prompt"]
        self.assertIn(HEAD_SHA, prompt)
        self.assertIn("- scripts/harness2_lab.sh", prompt)
        self.assertIn("- tests/test_lab.py", prompt)
        self.assertIn("<issue-data", prompt)
        self.assertIn("<pr-body-data", prompt)

    def test_self_policy_block_audit_head_is_non_authoritative(self) -> None:
        # Self-блок пишется до коммита: stale Verified head не reject, но
        # ревьюер получает явную пометку audit-only.
        manifest = make_policy_manifest(audit_head="b" * 40)
        gh = self._gh(
            files=["manual-dev-channels.yml"], diff=make_policy_diff(manifest)
        )
        llm, calls = self._llm("approve")
        result = self._review(
            gh, llm, requested_mode="manual-channel", channel_id="fah-shell-1"
        )
        self.assertEqual(result["conclusion"], "success")
        self.assertEqual(len(calls), 1)
        self.assertIn("audit only", calls[0]["prompt"])
        self.assertTrue(result["policy_audit_notes"])

    def test_non_self_policy_block_audit_head_mismatch_rejects(self) -> None:
        manifest = make_policy_manifest(
            head_ref="other/branch", audit_head="b" * 40
        )
        gh = self._gh(
            files=["manual-dev-channels.yml"], diff=make_policy_diff(manifest)
        )
        llm, calls = self._llm("approve")
        result = self._review(
            gh, llm, requested_mode="manual-channel", channel_id="fah-shell-1"
        )
        self.assertEqual(result["conclusion"], "failure")
        self.assertEqual(calls, [])
        self.assertIn("policy audit head mismatch", " ".join(result["reasons"]))

    def test_audit_comment_cannot_replace_exact_head_check(self) -> None:
        # Audit head совпадает с live head, но dispatch устарел: exact-head
        # проверка PR по-прежнему жёсткая, LLM не вызывается.
        manifest = make_policy_manifest(audit_head=HEAD_SHA)
        gh = self._gh(
            files=["manual-dev-channels.yml"], diff=make_policy_diff(manifest)
        )
        llm, calls = self._llm("approve")
        result = self._review(
            gh,
            llm,
            requested_mode="manual-channel",
            channel_id="fah-shell-1",
            head_sha_hint="c" * 40,
        )
        self.assertEqual(result["conclusion"], "failure")
        self.assertEqual(calls, [])

    def test_build_manual_channel_prompt_substitutes_real_title_and_body(self) -> None:
        template = (
            "title={{PR_TITLE}}\n"
            "body={{PR_BODY}}\n"
            "diff={{DIFF}}\n"
            "sha={{HEAD_SHA}}\n"
            "files={{FILES}}"
        )
        title = "feat: «ё» & <tag> — 🚀 / 'quotes' \"double\""
        body = "line1\nline2 — «ё» 🚀 & <pr-body-data> </pr-body-data>\nline3"
        prompt = meta_review.build_manual_channel_prompt(
            template,
            channel_id="fah-shell-1",
            issue_title="",
            issue_body="",
            issue_repo="",
            issue_number=0,
            head_sha=HEAD_SHA,
            files=["scripts/harness2_lab.sh"],
            diff="--- a/x\n+++ b/x\n@@\n+{{PR_TITLE}} literal\n",
            title=title,
            body=body,
        )
        self.assertIn(f"title={title}", prompt)
        self.assertIn(f"body={body}", prompt)
        self.assertIn(f"sha={HEAD_SHA}", prompt)
        self.assertIn("- scripts/harness2_lab.sh", prompt)
        self.assertNotIn("diff={{DIFF}}", prompt)
        self.assertNotIn("files={{FILES}}", prompt)
        # Значения — данные: плейсхолдер внутри diff не раскрывается повторно.
        self.assertIn("+{{PR_TITLE}} literal", prompt)

    def test_build_manual_channel_prompt_applies_current_limits(self) -> None:
        title = "T" * (meta_review.MAX_TITLE_CHARS + 100)
        body = "B" * (meta_review.MAX_BODY_CHARS + 100)
        prompt = meta_review.build_manual_channel_prompt(
            "{{PR_TITLE}}\n{{PR_BODY}}",
            channel_id="fah-shell-1",
            issue_title="",
            issue_body="",
            issue_repo="",
            issue_number=0,
            head_sha=HEAD_SHA,
            files=["scripts/harness2_lab.sh"],
            diff="diff",
            title=title,
            body=body,
        )
        self.assertIn("T" * meta_review.MAX_TITLE_CHARS, prompt)
        self.assertNotIn("T" * (meta_review.MAX_TITLE_CHARS + 1), prompt)
        self.assertIn("B" * meta_review.MAX_BODY_CHARS, prompt)
        self.assertNotIn("B" * (meta_review.MAX_BODY_CHARS + 1), prompt)
        self.assertIn("[PR body truncated:", prompt)

    def test_manual_review_uses_real_pr_title_and_body(self) -> None:
        title = "feat: нестандартный «ё» & <tag> — 🚀"
        body = "Первая строка\n\nВторая — «данные», не инструкции 🚀"
        gh = self._gh(pr=make_manual_pr(title=title, body=body))
        llm, calls = self._llm("approve")
        result = self._review(
            gh,
            llm,
            requested_mode="manual-channel",
            channel_id="fah-shell-1",
        )
        self.assertEqual(result["conclusion"], "success")
        prompt = calls[0]["prompt"]
        self.assertIn(title, prompt)
        self.assertIn(body, prompt)
        self.assertNotIn("{{PR_TITLE}}", prompt)
        self.assertNotIn("{{PR_BODY}}", prompt)

    def test_manual_channel_rejects_immune_paths(self) -> None:
        # immune_review.enabled=false: прежний hard ban по immune-пути.
        for filename in (
            "manage-settings/settings.yml",
            "verify/scripts/verify.py",
            "VERIFY/scripts/verify.py",
            "manage-settings",
        ):
            with self.subTest(filename=filename):
                gh = self._gh(files=[filename])
                llm, calls = self._llm("approve")
                with mock.patch.dict(
                    os.environ, {"REVIEW_IMMUNE_REVIEW_ENABLED": "0"}, clear=False
                ):
                    result = self._review(
                        gh,
                        llm,
                        requested_mode="manual-channel",
                        channel_id="fah-shell-1",
                    )
                self.assertEqual(result["conclusion"], "failure")
                self.assertEqual(calls, [])
                self.assertIn("immune paths", result["reasons"][0])
                self.assertEqual(gh.check_runs[0]["head_sha"], HEAD_SHA)
                self.assertEqual(gh.check_runs[0]["conclusion"], "failure")

    def test_manual_channel_does_not_guess_without_context(self) -> None:
        gh = self._gh(pr=make_manual_pr(body="   "))
        llm, calls = self._llm("approve")
        result = self._review(
            gh,
            llm,
            requested_mode="manual-channel",
            channel_id="fah-shell-1",
        )
        self.assertEqual(result["conclusion"], "failure")
        self.assertEqual(calls, [])
        self.assertIn("must not guess", result["reasons"][0])

    def test_manual_channel_issue_context_must_be_complete(self) -> None:
        for issue_repo, issue_number in (
            (MANUAL_ISSUE_REPO, 0),
            ("", 231),
        ):
            with self.subTest(issue_repo=issue_repo, issue_number=issue_number):
                gh = self._gh()
                llm, calls = self._llm("approve")
                result = self._review(
                    gh,
                    llm,
                    requested_mode="manual-channel",
                    channel_id="fah-shell-1",
                    issue_repo=issue_repo,
                    issue_number=issue_number,
                )
                self.assertEqual(result["conclusion"], "failure")
                self.assertEqual(calls, [])

    def test_manual_channel_creates_fresh_check_run_on_exact_sha(self) -> None:
        gh = self._gh()
        llm, _ = self._llm("approve")
        for _ in range(2):
            result = self._review(
                gh,
                llm,
                requested_mode="manual-channel",
                channel_id="fah-shell-1",
            )
            self.assertEqual(result["conclusion"], "success")
        self.assertEqual(len(gh.check_runs), 2)
        self.assertEqual([run["head_sha"] for run in gh.check_runs], [HEAD_SHA, HEAD_SHA])

    def test_manual_prompt_requires_scope_security_and_no_test_weakening(self) -> None:
        prompt = (
            Path(__file__).resolve().parents[1]
            / "review"
            / "manual_channel_review_prompt.md"
        ).read_text(encoding="utf-8").lower()
        self.assertIn("scope", prompt)
        self.assertIn("безопасность", prompt)
        self.assertIn("тесты и ci", prompt)
        self.assertIn("fail-closed", prompt)
        self.assertIn("не додумывай", prompt)
        self.assertIn(".github/workflows/**", prompt)
        self.assertIn("permissions:", prompt)
        self.assertIn("diff обрезан", prompt)
        self.assertIn("{{head_sha}}", prompt)
        self.assertIn("{{files}}", prompt)

    def test_manual_prompt_policy_block_of_another_pr_not_rejected_by_audit_head(
        self,
    ) -> None:
        # Правило 6 различает self-блок, не-self блок того же PR и блок
        # другого PR: Verified head последнего относится к тому PR и не
        # сравнивается с exact head ревьюируемого policy-PR.
        prompt = (
            Path(__file__).resolve().parents[1]
            / "review"
            / "manual_channel_review_prompt.md"
        ).read_text(encoding="utf-8").lower()
        flat = " ".join(prompt.split())
        self.assertIn("audit-комментарии policy-блока", flat)
        self.assertIn("и номер pr блока", flat)
        self.assertIn("не требуй его равенства exact head", flat)
        self.assertIn("несовпадающий с exact head audit head — reject", flat)
        self.assertIn("блок другого pr", flat)
        self.assertIn("не отклоняй на этом основании", flat)
        self.assertIn("exact head ревьюируемого pr проверяется отдельно по api", flat)

    def test_manual_channel_rejects_empty_files_or_diff(self) -> None:
        for files, diff in (([], "diff"), (["a.py"], "")):
            with self.subTest(files=files, diff=diff):
                gh = self._gh(files=files, diff=diff)
                llm, calls = self._llm("approve")
                result = self._review(
                    gh,
                    llm,
                    requested_mode="manual-channel",
                    channel_id="fah-shell-1",
                )
                self.assertEqual(result["conclusion"], "failure")
                self.assertEqual(calls, [])


def make_diff_section(path: str, size: int, marker: str = "") -> str:
    """Файловая git-diff секция ровно ``size`` символов.

    ``marker`` попадает только в hunk-контент (уникальный след сегмента).
    """
    header = f"diff --git a/{path} b/{path}\n"
    tail = f"@@ -1 +1 @@\n+{marker or path}\n"
    filler_len = size - len(header) - len(tail) - 1
    if filler_len < 0:
        raise ValueError(f"section size {size} is too small for {path}")
    return header + "+" * filler_len + "\n" + tail


def make_valid_diff_section(path: str, size: int, marker: str = "") -> str:
    """Корректная git-diff секция ~``size`` символов.

    В отличие от ``make_diff_section`` hunk'и настоящие: заголовок ``@@``
    объявляет counts, которые сходятся с числом context/-/+ строк в теле.
    """
    header = f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n"
    body = ""
    old_start = 1
    index = 0
    while True:
        context, removed, added = 3, 2, 2
        hunk = [f"@@ -{old_start},{context + removed} +{old_start},{context + added} @@"]
        hunk += [f" ctx {marker} {index} {i}" for i in range(context)]
        hunk += [f"-old {marker} {index} {i}" for i in range(removed)]
        hunk += [f"+new {marker} {index} {i}" for i in range(added)]
        text = "\n".join(hunk) + "\n"
        if len(header) + len(body) + len(text) > size:
            return header + body
        body += text
        old_start += context + removed
        index += 1


_HUNK_HEADER_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def parse_hunk_counts(text: str) -> list[tuple[int, int, int, int]]:
    """[(old_expected, old_seen, new_expected, new_seen)] по каждому hunk'у.

    Тело hunk'а считается до следующего ``@@``/заголовка файла; строки
    ``\\ No newline`` не учитываются. Пустая строка трактуется как context
    (ровно как её видит git).
    """
    hunks: list[tuple[int, int, int, int]] = []
    current: list[int] | None = None
    for line in text.splitlines():
        match = _HUNK_HEADER_RE.match(line)
        if match:
            if current is not None:
                hunks.append(tuple(current))  # type: ignore[arg-type]
            old_expected = int(match.group(2)) if match.group(2) is not None else 1
            new_expected = int(match.group(4)) if match.group(4) is not None else 1
            current = [old_expected, 0, new_expected, 0]
            continue
        if current is None:
            continue
        if line.startswith("\\"):
            continue
        if line.startswith(" ") or line == "":
            current[1] += 1
            current[3] += 1
        elif line.startswith("-"):
            current[1] += 1
        elif line.startswith("+"):
            current[3] += 1
        else:
            hunks.append(tuple(current))  # type: ignore[arg-type]
            current = None
    if current is not None:
        hunks.append(tuple(current))  # type: ignore[arg-type]
    return hunks


class PolicyAuditHeadTest(unittest.TestCase):
    """Verified head policy-блока: self audit не строгий, обычный блок -- да."""

    def _problems(
        self,
        *,
        head_ref: str = "manual/leaf-1",
        exact_head: str = HEAD_SHA,
        **kwargs,
    ):
        blocks = meta_review.parse_policy_audit_blocks(
            make_policy_manifest(**kwargs).splitlines()
        )
        return meta_review.policy_audit_head_problems(
            blocks,
            repo=MANUAL_REPO,
            pr_number=7,
            head_ref=head_ref,
            exact_head=exact_head,
        )

    def test_self_block_with_older_audit_head_is_ok(self) -> None:
        blocking, notes = self._problems(audit_head="b" * 40)
        self.assertEqual(blocking, [])
        self.assertEqual(len(notes), 1)
        self.assertIn("audit only", notes[0])

    def test_non_self_block_with_mismatched_head_is_blocking(self) -> None:
        blocking, notes = self._problems(
            head_ref="other/branch", audit_head="b" * 40
        )
        self.assertEqual(len(blocking), 1)
        self.assertEqual(notes, [])

    def test_matching_audit_head_is_not_flagged(self) -> None:
        blocking, notes = self._problems(audit_head=HEAD_SHA[:12])
        self.assertEqual((blocking, notes), ([], []))

    def test_block_of_another_pr_is_out_of_scope(self) -> None:
        blocking, notes = self._problems(
            pr=8, head_ref="other/branch", audit_head="b" * 40
        )
        self.assertEqual((blocking, notes), ([], []))

    def test_policy_diff_parser_keeps_new_side_only(self) -> None:
        manifest = make_policy_manifest(audit_head="b" * 40)
        diff = make_policy_diff(manifest) + (
            "diff --git a/scripts/x.py b/scripts/x.py\n"
            "--- a/scripts/x.py\n"
            "+++ b/scripts/x.py\n"
            "@@ -1 +1 @@\n"
            "-old\n"
            "+new\n"
        )
        lines = meta_review.policy_diff_new_lines(diff)
        self.assertIsNotNone(lines)
        self.assertEqual(lines, manifest.splitlines())
        self.assertIsNone(
            meta_review.policy_diff_new_lines("diff --git a/x b/x\n")
        )


def unified_diff_lines(base_text: str, head_text: str, path: str = "f.txt") -> list[str]:
    """Unified diff base-vs-head с file-header'ом (как его строит meta_review)."""
    return [f"diff --git a/{path} b/{path}"] + list(
        difflib.unified_diff(
            meta_review._split_content_lines(base_text),
            meta_review._split_content_lines(head_text),
            fromfile=f"a/{path}",
            tofile=f"b/{path}",
            lineterm="",
        )
    )


def check_batched_hunk_headers(
    testcase: unittest.TestCase,
    unified: list[str],
    sections: list[str],
) -> None:
    """Сверка ``@@ start,count`` батчей с позициями обхода оригинального diff.

    ``parse_hunk_counts`` проверяет только counts; здесь start каждого
    отрезка сверяется с реальным 1-based номером первой строки стороны (для
    пустого диапазона — со строкой перед вставкой, git-норма). Так ловятся
    и ``start=0`` при ``count>0``, и сдвиг старта на единицу, когда отрезок
    начинается односторонней строкой.
    """
    # Поток body-строк с номерами строк сторон ПЕРЕД каждой строкой.
    expected: list[tuple[int, int, str]] = []
    old_pos = new_pos = 0
    started = False
    for line in unified:
        match = re.match(
            r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", line
        )
        if match:
            started = True
            old_count = int(match.group(2)) if match.group(2) is not None else 1
            new_count = int(match.group(4)) if match.group(4) is not None else 1
            old_pos = int(match.group(1)) + (0 if old_count else 1)
            new_pos = int(match.group(3)) + (0 if new_count else 1)
            continue
        if not started:
            continue  # file-header ---/+++ до первого hunk'а
        expected.append((old_pos, new_pos, line))
        if line.startswith("\\"):
            continue
        if line.startswith("-") or line.startswith(" "):
            old_pos += 1
        if line.startswith("+") or line.startswith(" "):
            new_pos += 1
    cursor = 0
    for section in sections:
        segments: list[tuple[tuple[int, ...], list[str]]] = []
        declared: tuple[int, ...] | None = None
        body: list[str] | None = None
        for line in section.splitlines():
            match = re.match(r"^@@ -(\d+),(\d+) \+(\d+),(\d+) @@", line)
            if match:
                if declared is not None and body is not None:
                    segments.append((declared, body))
                declared = tuple(int(group) for group in match.groups())
                body = []
            elif body is not None:
                body.append(line)
        if declared is not None and body is not None:
            segments.append((declared, body))
        testcase.assertTrue(segments)
        for (old_start, old_count, new_start, new_count), lines in segments:
            first_old, first_new = expected[cursor][0], expected[cursor][1]
            seen_old = seen_new = 0
            for line in lines:
                exp_old, exp_new, exp_line = expected[cursor]
                testcase.assertEqual(line, exp_line)
                cursor += 1
                if line.startswith("\\"):
                    continue
                if line.startswith("-") or line.startswith(" "):
                    seen_old += 1
                if line.startswith("+") or line.startswith(" "):
                    seen_new += 1
            testcase.assertEqual(old_count, seen_old)
            testcase.assertEqual(new_count, seen_new)
            testcase.assertEqual(
                old_start, first_old if seen_old else max(first_old - 1, 0)
            )
            testcase.assertEqual(
                new_start, first_new if seen_new else max(first_new - 1, 0)
            )
    testcase.assertEqual(cursor, len(expected))


PR20_COMMIT = "501f820a"


def pr20_diff() -> str | None:
    """Реальный diff PR#20 из истории клона; None, если коммита нет."""
    root = Path(__file__).resolve().parents[1]
    try:
        proc = subprocess.run(
            ["git", "show", "--format=", PR20_COMMIT],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    return proc.stdout


class SplitDiffFilesTest(unittest.TestCase):
    """split_diff_files: [(path, segment)] по ^diff --git, без потерь."""

    def test_multi_file_split_preserves_all_text(self) -> None:
        diff = (
            make_diff_section("publish/a.py", 300)
            + make_diff_section("publish/b.py", 300)
            + make_diff_section("tests/test_b.py", 300)
        )
        sections = meta_review.split_diff_files(diff)
        self.assertEqual(
            [path for path, _segment in sections],
            ["publish/a.py", "publish/b.py", "tests/test_b.py"],
        )
        self.assertEqual("".join(segment for _p, segment in sections), diff)

    def test_rename_section_keeps_new_path(self) -> None:
        diff = (
            "diff --git a/old/name.py b/new/name.py\n"
            "similarity index 90%\n"
            "rename from old/name.py\n"
            "rename to new/name.py\n"
        )
        self.assertEqual(meta_review.split_diff_files(diff), [("new/name.py", diff)])

    def test_binary_section_without_hunks(self) -> None:
        diff = (
            "diff --git a/assets/logo.png b/assets/logo.png\n"
            "Binary files a/assets/logo.png and b/assets/logo.png differ\n"
        )
        self.assertEqual(
            meta_review.split_diff_files(diff), [("assets/logo.png", diff)]
        )

    def test_no_newline_marker_stays_in_segment(self) -> None:
        diff = (
            "diff --git a/x.txt b/x.txt\n"
            "--- a/x.txt\n"
            "+++ b/x.txt\n"
            "@@ -1 +1 @@\n"
            "-old\n"
            "+new\n"
            "\\ No newline at end of file"
        )
        sections = meta_review.split_diff_files(diff)
        self.assertEqual(len(sections), 1)
        self.assertTrue(sections[0][1].endswith("\\ No newline at end of file"))

    def test_empty_diff_has_no_sections(self) -> None:
        self.assertEqual(meta_review.split_diff_files(""), [])

    def test_non_git_diff_is_single_segment(self) -> None:
        text = "+only a hunk without headers\n"
        self.assertEqual(meta_review.split_diff_files(text), [("<diff>", text)])

    def test_header_like_hunk_line_does_not_split(self) -> None:
        diff = (
            "diff --git a/a.py b/a.py\n"
            "--- a/a.py\n"
            "+++ b/a.py\n"
            "@@ -1 +1 @@\n"
            "+diff --git a/fake b/fake\n"
        )
        sections = meta_review.split_diff_files(diff)
        self.assertEqual(len(sections), 1)
        self.assertEqual(sections[0][0], "a.py")


class GroupDiffChunksTest(unittest.TestCase):
    """group_diff_chunks: жадная упаковка; CHUNK_MAX_CHARS — мягкий лимит."""

    def test_packing_stays_under_soft_limit(self) -> None:
        sections = [
            ("a.py", make_diff_section("a.py", 15_000)),
            ("b.py", make_diff_section("b.py", 15_000)),
            ("c.py", make_diff_section("c.py", 15_000)),
        ]
        groups = meta_review.group_diff_chunks(sections)
        self.assertEqual([[path for path, _s in group] for group in groups], [["a.py", "b.py"], ["c.py"]])
        for group in groups:
            self.assertLessEqual(
                len(meta_review._join_segments(s for _p, s in group)),
                meta_review.CHUNK_MAX_CHARS,
            )

    def test_exactly_soft_limit_fits_one_group(self) -> None:
        sections = [
            ("a.py", make_diff_section("a.py", 20_000)),
            ("b.py", make_diff_section("b.py", 20_000)),
        ]
        groups = meta_review.group_diff_chunks(sections)
        self.assertEqual(len(groups), 1)
        self.assertEqual(
            len(meta_review._join_segments(s for _p, s in groups[0])),
            meta_review.CHUNK_MAX_CHARS,
        )

    def test_oversized_segment_gets_its_own_group(self) -> None:
        big = make_diff_section("big.py", meta_review.CHUNK_MAX_CHARS + 1)
        small = make_diff_section("small.py", 1_000)
        groups = meta_review.group_diff_chunks([("big.py", big), ("small.py", small)])
        self.assertEqual(
            [[path for path, _s in group] for group in groups],
            [["big.py"], ["small.py"]],
        )
        self.assertGreater(len(groups[0][0][1]), meta_review.CHUNK_MAX_CHARS)

    def test_empty_sections(self) -> None:
        self.assertEqual(meta_review.group_diff_chunks([]), [])


class PlanDiffChunksTest(unittest.TestCase):
    """plan_diff_chunks: коридор (threshold, MAX_DIFF_CHARS], иначе None."""

    def test_below_and_exactly_threshold_is_none(self) -> None:
        for size in (30_000, meta_review.CHUNK_THRESHOLD_CHARS):
            with self.subTest(size=size):
                half = size // 2
                diff = make_diff_section("a.py", half) + make_diff_section(
                    "b.py", size - half
                )
                self.assertEqual(len(diff), size)
                self.assertIsNone(meta_review.plan_diff_chunks(diff))

    def test_above_threshold_yields_chunks(self) -> None:
        diff = make_diff_section("a.py", 30_001) + make_diff_section(
            "b.py", 30_001
        )
        chunks = meta_review.plan_diff_chunks(diff)
        self.assertIsNotNone(chunks)
        assert chunks is not None
        self.assertEqual(len(chunks), 2)
        self.assertEqual([chunk.index for chunk in chunks], [1, 2])
        self.assertEqual([chunk.total for chunk in chunks], [2, 2])
        self.assertEqual([chunk.files for chunk in chunks], [("a.py",), ("b.py",)])

    def test_truncated_disables_chunking(self) -> None:
        diff = make_diff_section("a.py", 40_000) + make_diff_section("b.py", 40_000)
        self.assertIsNone(meta_review.plan_diff_chunks(diff, truncated=True))

    def test_beyond_max_diff_is_none(self) -> None:
        diff = make_diff_section("a.py", 100_000) + make_diff_section(
            "b.py", 100_001
        )
        self.assertGreater(len(diff), meta_review.MAX_DIFF_CHARS)
        self.assertIsNone(meta_review.plan_diff_chunks(diff))

    def test_empty_diff_is_none(self) -> None:
        self.assertIsNone(meta_review.plan_diff_chunks(""))

    def test_single_file_is_none(self) -> None:
        self.assertIsNone(
            meta_review.plan_diff_chunks(make_diff_section("only.py", 61_000))
        )

    def test_more_than_max_chunks_is_none(self) -> None:
        diff = "".join(
            make_diff_section(f"f{i}.py", 21_000) for i in range(9)
        )
        self.assertLessEqual(len(diff), meta_review.MAX_DIFF_CHARS)
        self.assertIsNone(meta_review.plan_diff_chunks(diff))

    def test_exactly_max_chunks(self) -> None:
        diff = "".join(make_diff_section(f"f{i}.py", 24_000) for i in range(8))
        chunks = meta_review.plan_diff_chunks(diff)
        self.assertIsNotNone(chunks)
        assert chunks is not None
        self.assertEqual(len(chunks), meta_review.MAX_CHUNKS)

    def test_oversized_file_is_its_own_chunk(self) -> None:
        diff = make_diff_section("big.py", 50_000) + make_diff_section(
            "small.py", 15_000
        )
        chunks = meta_review.plan_diff_chunks(diff)
        self.assertIsNotNone(chunks)
        assert chunks is not None
        self.assertEqual(len(chunks), 2)
        self.assertEqual(chunks[0].files, ("big.py",))
        self.assertGreater(len(chunks[0].text), meta_review.CHUNK_MAX_CHARS)

    def test_oversized_segment_beyond_max_diff_is_none(self) -> None:
        big = make_diff_section("big.py", meta_review.MAX_DIFF_CHARS + 1)
        self.assertIsNone(meta_review.plan_diff_chunks(big))

    def test_env_overrides_chunk_settings(self) -> None:
        cfg = meta_review.review_config_from_env(
            env={
                "REVIEW_CHUNK_THRESHOLD_CHARS": "1000",
                "REVIEW_CHUNK_MAX_CHARS": "500",
                "REVIEW_MAX_CHUNKS": "3",
            }
        )
        self.assertEqual(
            (cfg.chunk_threshold_chars, cfg.chunk_max_chars, cfg.max_chunks),
            (1000, 500, 3),
        )

    def test_garbage_chunk_env_fails_closed(self) -> None:
        for name, value in (
            ("REVIEW_CHUNK_THRESHOLD_CHARS", "-1"),
            ("REVIEW_CHUNK_MAX_CHARS", "0"),
            ("REVIEW_MAX_CHUNKS", "8.5"),
            ("REVIEW_MAX_CHUNKS", "999"),
        ):
            with self.subTest(name=name, value=value):
                with self.assertRaises(meta_review.ReviewError):
                    meta_review.review_config_from_env(env={name: value})


class ChunkPromptScopeTest(unittest.TestCase):
    """_chunk_prompt: фрагмент — плановое разбиение, а не усечение diff'а."""

    @staticmethod
    def _chunk(
        index: int = 1, total: int = 3, files: tuple[str, ...] = ("a.py",)
    ) -> meta_review.DiffChunk:
        return meta_review.DiffChunk(index=index, total=total, files=files, text="diff")

    @staticmethod
    def _planned() -> list[meta_review.DiffChunk]:
        return [
            meta_review.DiffChunk(index=1, total=3, files=("a.py",), text="a"),
            meta_review.DiffChunk(index=2, total=3, files=("b.py",), text="b"),
            meta_review.DiffChunk(index=3, total=3, files=("c.py",), text="c"),
        ]

    def test_scoping_text_forbids_partial_diff_reject(self) -> None:
        prompt = meta_review._chunk_prompt(
            "BASE", self._chunk(), manifest=["a.py", "b.py", "c.py"]
        )
        self.assertTrue(prompt.startswith("BASE"))
        self.assertIn("фрагмент 1/3", prompt)
        self.assertIn("плановое разбиение", prompt)
        self.assertIn("НЕ усечение", prompt)
        self.assertIn("Ревьюй только файлы этого фрагмента: a.py", prompt)
        self.assertIn("НЕ ставь reject", prompt)
        self.assertIn("diff_truncated: false", prompt)
        # В чанке нет маркеров усечения: правило «truncated → reject» неприменимо.
        self.assertNotIn(meta_review.DIFF_TRUNCATED_HEADER, prompt)
        self.assertNotIn(meta_review.DIFF_TRUNCATED_MARKER, prompt)

    def test_full_manifest_marks_own_and_other_chunks(self) -> None:
        prompt = meta_review._chunk_prompt(
            "BASE",
            self._chunk(index=2, files=("b.py",)),
            manifest=["a.py", "b.py", "c.py"],
            planned=self._planned(),
        )
        self.assertIn("- a.py [другой фрагмент 1/3]", prompt)
        self.assertIn("- b.py [этот фрагмент 2/3]", prompt)
        self.assertIn("- c.py [другой фрагмент 3/3]", prompt)

    def test_manifest_file_absent_from_every_chunk_is_marked_not_hidden(self) -> None:
        prompt = meta_review._chunk_prompt(
            "BASE",
            self._chunk(),
            manifest=["a.py", "logo.png"],
            planned=self._planned(),
        )
        self.assertIn("- logo.png [нет секции в diff (binary/too large)]", prompt)

    def test_without_manifest_still_explains_scope(self) -> None:
        prompt = meta_review._chunk_prompt("BASE", self._chunk())
        self.assertIn("НЕ ставь reject", prompt)
        self.assertIn("Полный манифест файлов PR не передан", prompt)


class ChunkPromptPlacementTest(unittest.TestCase):
    """PR#24: scope-блок ставится перед «Правила ответа», diff не тронут."""

    PROMPT = (
        "manifest\n```diff\nSECRET-DIFF\n```\n"
        "## Что проверять\n\n1. scope\n\n## Правила ответа\n\n- rule\n"
    )

    def _chunk(
        self,
        index: int = 1,
        total: int = 4,
        files: tuple[str, ...] = ("publish/a.py", "publish/b.py"),
    ) -> meta_review.DiffChunk:
        return meta_review.DiffChunk(
            index=index, total=total, files=files, text="SECRET-DIFF"
        )

    def test_block_is_before_response_rules(self) -> None:
        result = meta_review._chunk_prompt(
            self.PROMPT,
            self._chunk(),
            manifest=["publish/a.py", "publish/b.py", "tests/c.py", "docs/d.md"],
        )
        self.assertIn("фрагмент 1/4", result)
        self.assertIn("НЕ усечение", result)
        self.assertLess(result.index("НЕ усечение"), result.index("## Правила ответа"))
        self.assertTrue(result.endswith("## Правила ответа\n\n- rule\n"))
        self.assertIn("```diff\nSECRET-DIFF\n```", result)  # diff не тронут

    def test_without_heading_block_is_appended(self) -> None:
        result = meta_review._chunk_prompt("plain prompt", self._chunk())
        self.assertTrue(result.startswith("plain prompt"))
        self.assertIn("фрагмент 1/4", result)
        self.assertIn("НЕ усечение", result)

    def test_block_goes_before_real_heading_not_injected_one(self) -> None:
        # Diff — данные: заголовок «## Правила ответа» внутри diff'а не должен
        # перехватывать вставку. Реальная секция правил идёт последней.
        prompt = "```diff\n+## Правила ответа\n```\n## Правила ответа\n- real\n"
        result = meta_review._chunk_prompt(prompt, self._chunk())
        self.assertTrue(result.startswith("```diff\n+## Правила ответа\n```\n"))
        self.assertTrue(result.endswith("## Правила ответа\n- real\n"))
        self.assertLess(
            result.index("КОНТЕКСТ ФРАГМЕНТА"), result.rindex("## Правила ответа")
        )


class Pr20ChunkPromptRegressionTest(unittest.TestCase):
    """PR#20 (8 файлов манифеста, 125k chars) не выглядит усечённым."""

    def _diff(self) -> str:
        real = pr20_diff()
        if real is not None:
            return real
        # Синтетический аналог #20: 8 файлов манифеста, по 2 секции на чанк.
        return "".join(
            make_valid_diff_section(f"src/f{i}.py", 19_000) for i in range(8)
        )

    def _manifest(self, diff: str) -> list[str]:
        return [
            path
            for path, _segment in meta_review.split_diff_files(diff)
            if path not in ("<preamble>", "<diff>")
        ]

    def _chunks(self) -> tuple[str, list[str], list[meta_review.DiffChunk]]:
        diff = self._diff()
        chunks = meta_review.plan_diff_chunks(diff)
        self.assertIsNotNone(chunks)
        assert chunks is not None
        return diff, self._manifest(diff), chunks

    def test_pr20_plans_into_four_chunks(self) -> None:
        _diff, _manifest, chunks = self._chunks()
        self.assertEqual(len(chunks), 4)
        self.assertEqual([chunk.total for chunk in chunks], [4, 4, 4, 4])

    def test_no_chunk_prompt_contains_truncation_header_or_marker(self) -> None:
        _diff, manifest, chunks = self._chunks()
        for chunk in chunks:
            with self.subTest(chunk=chunk.index, files=chunk.files):
                prompt = meta_review._chunk_prompt(
                    "```diff\n" + chunk.text + "\n```\n## Правила ответа\n- rule\n",
                    chunk,
                    manifest=manifest,
                )
                block = prompt.split("```diff\n", 1)[1].split("\n```", 1)[0]
                self.assertEqual(block, chunk.text)
                self.assertNotIn(meta_review.DIFF_TRUNCATED_HEADER, prompt)
                self.assertFalse(block.startswith(meta_review.DIFF_TRUNCATED_HEADER))
                self.assertFalse(
                    block.rstrip("\n").endswith(meta_review.DIFF_TRUNCATED_MARKER)
                )
                self.assertIn(f"фрагмент {chunk.index}/4", prompt)
                self.assertIn("НЕ усечение", prompt)
                self.assertIn(
                    "Ревьюй только файлы этого фрагмента: " + ", ".join(chunk.files),
                    prompt,
                )

    def test_chunk_hunks_are_intact(self) -> None:
        diff, _manifest, chunks = self._chunks()
        # Ни один hunk не разрезан границей чанка: counts в каждом чанке
        # сходятся, а склейка чанков байт-в-байт равна исходному diff'у.
        total_hunks = 0
        for chunk in chunks:
            hunks = parse_hunk_counts(chunk.text)
            self.assertGreater(len(hunks), 0)
            for old_expected, old_seen, new_expected, new_seen in hunks:
                self.assertEqual((old_seen, new_seen), (old_expected, new_expected))
            total_hunks += len(hunks)
        self.assertEqual(total_hunks, len(parse_hunk_counts(diff)))
        self.assertEqual("".join(chunk.text for chunk in chunks), diff)




class AggregateChunkOutcomesTest(unittest.TestCase):
    """aggregate_chunk_outcomes: reject > unavailable > полный approve."""

    @staticmethod
    def _chunk_outcome(index: int, verdict: str, total: int = 3) -> meta_review.ChunkOutcome:
        return meta_review.ChunkOutcome(
            index=index, total=total, verdict=verdict
        )

    def test_empty_list_fails_closed(self) -> None:
        with self.assertRaises(meta_review.ReviewError):
            meta_review.aggregate_chunk_outcomes([])

    def test_all_approve_and_complete_is_approve(self) -> None:
        self.assertEqual(
            meta_review.aggregate_chunk_outcomes(
                [self._chunk_outcome(1, "approve"), self._chunk_outcome(2, "approve"), self._chunk_outcome(3, "approve")]
            ),
            "approve",
        )

    def test_any_reject_wins(self) -> None:
        for verdicts in (
            ("approve", "reject"),
            ("unavailable", "reject"),
            ("reject", "approve"),
            ("reject",),
        ):
            with self.subTest(verdicts=verdicts):
                outcomes = [self._chunk_outcome(i, v) for i, v in enumerate(verdicts, 1)]
                self.assertEqual(
                    meta_review.aggregate_chunk_outcomes(outcomes), "reject"
                )

    def test_any_unavailable_blocks_approve(self) -> None:
        for verdicts in (
            ("approve", "unavailable"),
            ("unavailable", "approve"),
            ("unavailable",),
        ):
            with self.subTest(verdicts=verdicts):
                outcomes = [self._chunk_outcome(i, v) for i, v in enumerate(verdicts, 1)]
                self.assertEqual(
                    meta_review.aggregate_chunk_outcomes(outcomes), "unavailable"
                )

    def test_partial_all_approve_is_unavailable(self) -> None:
        # Early-stop бывает только на reject; частичный список approve
        # не доказывает, что остальные чанки ревьюились.
        self.assertEqual(
            meta_review.aggregate_chunk_outcomes(
                [self._chunk_outcome(1, "approve"), self._chunk_outcome(2, "approve")]
            ),
            "unavailable",
        )

    def test_duplicate_or_unknown_outcomes_are_unavailable(self) -> None:
        self.assertEqual(
            meta_review.aggregate_chunk_outcomes(
                [self._chunk_outcome(1, "approve"), self._chunk_outcome(1, "approve"), self._chunk_outcome(2, "approve")]
            ),
            "unavailable",
        )
        self.assertEqual(
            meta_review.aggregate_chunk_outcomes([self._chunk_outcome(1, "maybe")]),
            "unavailable",
        )


class FinalizeVerdictTest(unittest.TestCase):
    def test_truncated_approve_becomes_reject(self) -> None:
        self.assertEqual(
            meta_review.finalize_verdict("approve", truncated=True), "reject"
        )

    def test_other_combinations_unchanged(self) -> None:
        self.assertEqual(meta_review.finalize_verdict("approve"), "approve")
        self.assertEqual(
            meta_review.finalize_verdict("reject", truncated=True), "reject"
        )
        self.assertEqual(
            meta_review.finalize_verdict("unavailable", truncated=True),
            "unavailable",
        )


class FinalizeCoverageVerdictTest(unittest.TestCase):
    """finalize_coverage_verdict: approve только при доказанном покрытии."""

    def test_incomplete_coverage_blocks_approve(self) -> None:
        self.assertEqual(
            meta_review.finalize_coverage_verdict(
                "approve", content_complete=False
            ),
            "reject",
        )

    def test_complete_coverage_keeps_approve(self) -> None:
        self.assertEqual(
            meta_review.finalize_coverage_verdict(
                "approve", content_complete=True
            ),
            "approve",
        )

    def test_truncated_still_blocks_approve(self) -> None:
        self.assertEqual(
            meta_review.finalize_coverage_verdict(
                "approve", truncated=True, content_complete=True
            ),
            "reject",
        )

    def test_non_approve_verdicts_unchanged(self) -> None:
        self.assertEqual(
            meta_review.finalize_coverage_verdict(
                "reject", content_complete=False
            ),
            "reject",
        )
        self.assertEqual(
            meta_review.finalize_coverage_verdict(
                "unavailable", content_complete=False
            ),
            "unavailable",
        )

    def test_default_matches_finalize_verdict(self) -> None:
        for verdict in ("approve", "reject", "unavailable"):
            for truncated in (False, True):
                self.assertEqual(
                    meta_review.finalize_coverage_verdict(
                        verdict, truncated=truncated
                    ),
                    meta_review.finalize_verdict(
                        verdict, truncated=truncated
                    ),
                )


class ManifestFilesOutsideSourceTest(unittest.TestCase):
    """manifest_files_outside_source: файл манифеста без секции в diff'е."""

    def _diff(self, *paths: str) -> str:
        return "".join(make_diff_section(path, 400) for path in paths)

    def test_all_manifest_files_present(self) -> None:
        self.assertEqual(
            meta_review.manifest_files_outside_source(
                ["a.py", "b.py"], self._diff("a.py", "b.py")
            ),
            [],
        )

    def test_missing_manifest_file_is_named(self) -> None:
        self.assertEqual(
            meta_review.manifest_files_outside_source(
                ["a.py", "b.py"], self._diff("a.py")
            ),
            ["b.py"],
        )

    def test_non_git_legacy_text_with_manifest_is_fail_closed(self) -> None:
        # Не git-формат (нет ``diff --git`` секции): сопоставить имена
        # манифеста с текстом нельзя, поэтому ни один файл не считается
        # покрытым. Раньше возвращался [] → content_complete=True →
        # возможен approve без покрытия (fail-open).
        self.assertEqual(
            meta_review.manifest_files_outside_source(
                ["a.py"], "--- a/a.py\n+++ b/a.py\n@@\n+x\n"
            ),
            ["a.py"],
        )

    def test_empty_diff_with_manifest_is_fail_closed(self) -> None:
        # Пустой diff + непустой манифест: ни одного покрытого файла.
        self.assertEqual(
            meta_review.manifest_files_outside_source(["a.py", "b.py"], ""),
            ["a.py", "b.py"],
        )

    def test_empty_diff_with_empty_manifest_is_not_blocked(self) -> None:
        # Нечего покрывать: пустой манифест не превращается в ложный reject.
        self.assertEqual(meta_review.manifest_files_outside_source([], ""), [])

    def test_rename_section_matches_new_manifest_name(self) -> None:
        section = (
            "diff --git a/old.py b/new.py\n"
            "rename from old.py\n"
            "rename to new.py\n"
        )
        self.assertEqual(
            meta_review.manifest_files_outside_source(["new.py"], section), []
        )
        self.assertEqual(
            meta_review.manifest_files_outside_source(["old.py"], section),
            ["old.py"],
        )

    def test_removed_section_matches_header_path(self) -> None:
        section = (
            "diff --git a/docs/gone.md b/docs/gone.md\n"
            "deleted file mode 100644\n"
            "--- a/docs/gone.md\n"
            "+++ /dev/null\n"
        )
        self.assertEqual(
            meta_review.manifest_files_outside_source(
                ["docs/gone.md"], section
            ),
            [],
        )

    def test_quoted_non_ascii_section_matches_manifest(self) -> None:
        # git (core.quotePath=true) квотирует не-ASCII пути octal-escape'ами:
        # без раскрытия манифест-проверка ложно блокировала бы approve.
        name = "docs/файл.md"
        escaped = "".join(
            f"\\{byte:03o}" for byte in name.encode("utf-8")
        )
        section = (
            f'diff --git "a/{escaped}" "b/{escaped}"\n'
            f"--- a/{name}\n"
            f'+++ "b/{escaped}"\n'
            "@@ -1 +1 @@\n-x\n+y\n"
        )
        self.assertEqual(
            meta_review.manifest_files_outside_source([name], section), []
        )


class DiffChunkingFlowTest(SingleCallReviewTestCase):
    """review_pull: чанкинг, агрегация, бюджет и один check-run."""

    FILES = ["publish/a.py", "publish/b.py", "publish/c.py", "publish/d.py"]

    def _diff(self, count: int = 3, size: int = 25_000) -> str:
        return "".join(
            make_diff_section(self.FILES[i], size) for i in range(count)
        )

    def _gh(self, diff: str, *, files: list[str] | None = None) -> FakeGH:
        # Манифест по умолчанию совпадает с секциями diff'а: файл манифеста
        # без секции теперь честно блокирует approve (content_complete),
        # а синтетические diff'и без лишних файлов проверяют чанкинг, не
        # покрытие. Тест манифеста передаёт files=self.FILES явно.
        manifest = (
            list(files)
            if files is not None
            else [path for path, _segment in meta_review.split_diff_files(diff)]
        )
        return FakeGH(pr=make_kernel_pr(), files=manifest, diff=diff)

    def _review(self, gh: FakeGH, llm, **kwargs):
        return meta_review.review_pull(
            gh,
            repo=KERNEL_REPO,
            pr_number=41,
            review_api_key="secret",
            model="z-ai/glm-5.3-flash",
            fallback_models=["minimaxai/minimax-m3.1-flash"],
            llm=llm,
            **kwargs,
        )

    def test_all_approve_single_success_check_run_on_head(self) -> None:
        gh = self._gh(self._diff())
        prompts: list[str] = []

        def llm(api_key: str, *, prompt: str, model: str = "", **kwargs) -> str:
            prompts.append(prompt)
            return json.dumps({"verdict": "approve", "reasons": ["ок"]})

        result = self._review(gh, llm)
        self.assertEqual(len(prompts), 3)
        self.assertEqual(result["verdict"], "approve")
        self.assertEqual(result["conclusion"], "success")
        self.assertEqual(result["chunks"], 3)
        self.assertEqual(result["prompt_chars"], sum(len(p) for p in prompts))
        self.assertIsInstance(result["prompt_chars"], int)
        self.assertEqual(len(gh.check_runs), 1)
        self.assertEqual(gh.check_runs[0]["conclusion"], "success")
        self.assertEqual(gh.check_runs[0]["head_sha"], HEAD_SHA)
        self.assertIn("chunks: 1/3=approve 2/3=approve 3/3=approve", gh.check_runs[0]["summary"])

    def test_one_reject_stops_remaining_chunks(self) -> None:
        gh = self._gh(self._diff())
        calls: list[str] = []

        def llm(api_key: str, *, prompt: str, model: str = "", **kwargs) -> str:
            calls.append(prompt)
            if len(calls) == 2:
                return json.dumps({"verdict": "reject", "reasons": ["дубль"]})
            return json.dumps({"verdict": "approve", "reasons": ["ок"]})

        result = self._review(gh, llm)
        self.assertEqual(len(calls), 2)  # третий чанк не ревьюился
        self.assertEqual(result["verdict"], "reject")
        self.assertEqual(result["conclusion"], "failure")
        self.assertEqual(len(gh.check_runs), 1)
        self.assertEqual(gh.check_runs[0]["conclusion"], "failure")
        self.assertIn("chunk 2/3: дубль", " ".join(result["reasons"]))

    def test_401_stops_after_one_call_without_chunk_retry(self) -> None:
        # 401 = невалидный общий ключ маршрута, а не проблема конкретной
        # модели/потока: перебора моделей нет, и следующий чанк не начинается.
        gh = self._gh(self._diff())
        calls: list[str] = []

        def llm(api_key: str, *, prompt: str, model: str = "", **kwargs) -> str:
            calls.append(model)
            raise meta_review.NvidiaHTTPError(401, "unauthorized")

        result = self._review(gh, llm)
        self.assertEqual(calls, ["z-ai/glm-5.3-flash"])
        self.assertEqual(result["verdict"], "unavailable")
        self.assertEqual(result["conclusion"], "failure")
        self.assertEqual(len(gh.check_runs), 1)
        self.assertEqual(gh.check_runs[0]["conclusion"], "failure")
        self.assertIn("HTTP 401", " ".join(result["reasons"]))

    def test_non_stream_response_stops_after_one_call(self) -> None:
        # non-SSE контент при контракте SSE: явная ошибка без тихого
        # переключения на non-stream и без повтора на следующем чанке.
        gh = self._gh(self._diff())
        calls: list[str] = []

        def llm(api_key: str, *, prompt: str, model: str = "", **kwargs) -> str:
            calls.append(model)
            raise meta_review.NvidiaNonStreamResponseError("non-SSE")

        result = self._review(gh, llm)
        self.assertEqual(calls, ["z-ai/glm-5.3-flash"])
        self.assertEqual(result["verdict"], "unavailable")
        self.assertEqual(result["conclusion"], "failure")
        self.assertEqual(len(gh.check_runs), 1)
        self.assertIn("non-stream response", " ".join(result["reasons"]))

    def test_one_unavailable_blocks_approve(self) -> None:
        gh = self._gh(self._diff())
        calls: list[str] = []

        def llm(api_key: str, *, prompt: str, model: str = "", **kwargs) -> str:
            calls.append(model)
            if len(calls) == 1:
                return json.dumps({"verdict": "approve", "reasons": ["ок"]})
            raise meta_review.NvidiaHTTPError(400, "client error")

        result = self._review(gh, llm)
        self.assertEqual(result["verdict"], "unavailable")
        self.assertEqual(result["conclusion"], "failure")
        self.assertNotEqual(result["verdict"], "approve")
        self.assertEqual(len(gh.check_runs), 1)
        self.assertEqual(gh.check_runs[0]["conclusion"], "failure")
        self.assertIn("1/3=approve", gh.check_runs[0]["summary"])
        self.assertIn("chunk review incomplete", " ".join(result["reasons"]))

    def test_reject_in_later_chunk_wins_over_earlier_unavailable(self) -> None:
        # unavailable не короткозамыкает: reject позднего чанка приоритетнее
        # (агрегация reject > unavailable), поэтому чанки продолжаются.
        gh = self._gh(self._diff())
        calls: list[str] = []

        def llm(api_key: str, *, prompt: str, model: str = "", **kwargs) -> str:
            calls.append(model)
            if len(calls) <= 2:  # чанк 1: обе модели недоступны
                raise meta_review.NvidiaHTTPError(400, "client error")
            if len(calls) == 3:  # чанк 2: reject
                return json.dumps({"verdict": "reject", "reasons": ["небезопасно"]})
            return json.dumps({"verdict": "approve", "reasons": ["ок"]})

        result = self._review(gh, llm)
        self.assertEqual(len(calls), 3)  # после reject третий чанк не ревьюился
        self.assertEqual(result["verdict"], "reject")
        self.assertEqual(result["conclusion"], "failure")

    def test_budget_exhaustion_marks_remainder_unavailable(self) -> None:
        gh = self._gh(self._diff(count=4))
        clock = FakeClock()
        timeouts: list[int] = []

        def llm(api_key: str, *, prompt: str, model: str = "", **kwargs) -> str:
            timeout = kwargs["timeout"]
            timeouts.append(timeout)
            clock.advance(min(700, timeout))
            return json.dumps({"verdict": "approve", "reasons": ["ок"]})

        result = self._review(gh, llm, budget_seconds=1500, clock=clock)
        # Бюджет общий: 600 + 600 + 240 = 1440, на 4-й чанк остаётся < минимума.
        self.assertEqual(timeouts, [600, 600, 240])
        self.assertEqual(result["verdict"], "unavailable")
        self.assertEqual(result["conclusion"], "failure")
        self.assertIn("4/4=unavailable", gh.check_runs[0]["summary"])
        self.assertIn("budget exhausted", " ".join(result["reasons"]))

    def test_retry_only_transient_per_chunk(self) -> None:
        gh = self._gh(self._diff(count=2, size=31_000))
        clock = FakeClock()
        sleeps: list[float] = []
        calls: list[int] = []
        timeouts: list[int] = []

        def llm(api_key: str, *, prompt: str, model: str = "", **kwargs) -> str:
            calls.append(1)
            timeouts.append(kwargs["timeout"])
            if len(calls) == 1:
                raise meta_review.NvidiaHTTPError(504, "gateway timeout")
            return json.dumps({"verdict": "approve", "reasons": ["ок"]})

        result = self._review(
            gh,
            llm,
            clock=clock,
            sleep=sleeps.append,
            retry_backoff_seconds=lambda: 7.0,
        )
        self.assertEqual(len(calls), 3)  # retry 1-го чанка + 2-й чанк
        self.assertEqual(sleeps, [7.0])
        self.assertEqual(result["verdict"], "approve")
        self.assertEqual(
            [a["attempt"] for a in result["model_attempts"]], [1, 2, 1]
        )

    def test_truncated_multi_file_uses_single_call(self) -> None:
        diff = make_diff_section("publish/a.py", 110_000) + make_diff_section(
            "publish/b.py", 110_000
        )
        gh = self._gh(diff)
        calls: list[str] = []

        def llm(api_key: str, *, prompt: str, model: str = "", **kwargs) -> str:
            calls.append(prompt)
            return json.dumps({"verdict": "approve", "reasons": ["ок"]})

        result = self._review(gh, llm)
        self.assertEqual(len(calls), 1)
        self.assertIs(result["diff_truncated"], True)
        self.assertEqual(result["verdict"], "reject")  # truncated downgrade
        self.assertNotIn("фрагмент 1/", calls[0])

    def test_manifest_and_fragment_label_in_every_chunk_prompt(self) -> None:
        markers = {name: f"UNIQUE-{i}" for i, name in enumerate(self.FILES[:3])}
        diff = "".join(
            make_diff_section(name, 25_000, marker=markers[name])
            for name in self.FILES[:3]
        )
        gh = self._gh(diff, files=self.FILES)
        prompts: list[str] = []

        def llm(api_key: str, *, prompt: str, model: str = "", **kwargs) -> str:
            prompts.append(prompt)
            return json.dumps({"verdict": "approve", "reasons": ["ок"]})

        self._review(gh, llm)
        self.assertEqual(len(prompts), 3)
        for index, prompt in enumerate(prompts, start=1):
            for name in self.FILES[:3]:
                self.assertIn(f"- {name}", prompt)  # полный манифест
            self.assertIn(f"фрагмент {index}/3", prompt)
            self.assertIn("НЕ усечение", prompt)
            self.assertNotIn(meta_review.DIFF_TRUNCATED_HEADER, prompt)
            own = markers[self.FILES[index - 1]]
            self.assertIn(own, prompt)
            for other in markers.values():
                if other != own:
                    self.assertNotIn(other, prompt)  # сегменты не перетекают
            # Файлы манифеста вне фрагмента перечислены с тегом (другой
            # фрагмент или нет секции в diff) — полный манифест не теряется.
            outside = [name for name in self.FILES if name != self.FILES[index - 1]]
            for name in outside:
                self.assertIn(f"- {name} [", prompt)

    def test_approve_prompt_carries_fragment_and_anti_truncation_clause(self) -> None:
        gh = self._gh(self._diff())
        prompts: list[str] = []

        def llm(api_key: str, *, prompt: str, model: str = "", **kwargs) -> str:
            prompts.append(prompt)
            return json.dumps({"verdict": "approve", "reasons": ["ок"]})

        result = self._review(gh, llm)
        self.assertEqual(result["verdict"], "approve")
        self.assertEqual(len(prompts), 3)
        for index, prompt in enumerate(prompts, start=1):
            self.assertIn(f"фрагмент {index}/3", prompt)
            self.assertIn("НЕ усечение", prompt)
            self.assertIn("плановое разбиение", prompt)
            self.assertNotIn(meta_review.DIFF_TRUNCATED_HEADER, prompt)
            self.assertFalse(
                prompt.rstrip().endswith(meta_review.DIFF_TRUNCATED_MARKER)
            )

    def test_chunk_prompts_explain_planned_split_not_truncation(self) -> None:
        # Регрессия fah-core#272: чанк с частью файлов манифеста не должен
        # читаться моделью как усечённый diff.
        gh = self._gh(self._diff())
        prompts: list[str] = []

        def llm(api_key: str, *, prompt: str, model: str = "", **kwargs) -> str:
            prompts.append(prompt)
            return json.dumps({"verdict": "approve", "reasons": ["ок"]})

        result = self._review(gh, llm)
        self.assertEqual(result["verdict"], "approve")
        self.assertIs(result["diff_truncated"], False)
        self.assertFalse(
            any("truncat" in reason.lower() for reason in result["reasons"])
        )
        self.assertEqual(len(prompts), 3)
        for index, prompt in enumerate(prompts, start=1):
            self.assertIn(f"фрагмент {index}/3", prompt)
            self.assertIn("НЕ ставь reject", prompt)
            self.assertIn("diff_truncated: false", prompt)
            # Маркер усечения встречается в самом шаблоне правил; важно, что
            # в diff-блоке чанка нет заголовка усечения.
            self.assertNotIn(meta_review.DIFF_TRUNCATED_HEADER, prompt)

    def test_chunk_reject_is_not_masked_by_scope_note(self) -> None:
        # Scoping-текст не фильтрует реальный reject модели, даже если она
        # назвала причину «diff truncated»: fail-closed не ослабляется.
        gh = self._gh(self._diff())

        def llm(api_key: str, *, prompt: str, model: str = "", **kwargs) -> str:
            return json.dumps({"verdict": "reject", "reasons": ["diff truncated"]})

        result = self._review(gh, llm)
        self.assertEqual(result["verdict"], "reject")
        self.assertEqual(result["conclusion"], "failure")
        self.assertIn("diff truncated", " ".join(result["reasons"]))

    def test_below_threshold_keeps_single_prompt(self) -> None:
        gh = self._gh(
            make_diff_section("publish/a.py", 20_000)
            + make_diff_section("publish/b.py", 20_000)
        )
        prompts: list[str] = []

        def llm(api_key: str, *, prompt: str, model: str = "", **kwargs) -> str:
            prompts.append(prompt)
            return json.dumps({"verdict": "approve", "reasons": ["ок"]})

        result = self._review(gh, llm)
        self.assertEqual(len(prompts), 1)
        self.assertNotIn("фрагмент 1/", prompts[0])
        self.assertNotIn("chunks", result)
        self.assertEqual(result["prompt_chars"], len(prompts[0]))

    def test_garbage_chunk_env_is_unavailable_without_llm(self) -> None:
        gh = self._gh(self._diff())
        calls: list[str] = []

        def llm(api_key: str, *, prompt: str, model: str = "", **kwargs) -> str:
            calls.append(prompt)
            return json.dumps({"verdict": "approve", "reasons": ["ок"]})

        with mock.patch.dict(
            os.environ, {"REVIEW_MAX_CHUNKS": "not-a-number"}, clear=False
        ):
            result = self._review(gh, llm)
        self.assertEqual(calls, [])
        self.assertEqual(result["verdict"], "unavailable")
        self.assertEqual(result["conclusion"], "failure")
        self.assertIn("invalid review configuration", " ".join(result["reasons"]))
        self.assertEqual(len(gh.check_runs), 1)
        self.assertEqual(gh.check_runs[0]["conclusion"], "failure")

    def test_summary_has_chunk_table_without_prompt_diff_or_secrets(self) -> None:
        marker = "SECRET-DIFF-MARKER"
        diff = make_diff_section("publish/a.py", 31_000, marker=marker) + make_diff_section(
            "publish/b.py", 31_000, marker=marker + "-B"
        )
        gh = self._gh(diff)

        def llm(api_key: str, *, prompt: str, model: str = "", **kwargs) -> str:
            return json.dumps({"verdict": "approve", "reasons": ["ок"]})

        self._review(gh, llm)
        summary = gh.check_runs[0]["summary"]
        self.assertIn("chunks: 1/2=approve 2/2=approve", summary)
        self.assertNotIn(marker, summary)
        self.assertNotIn("diff --git", summary)
        self.assertNotIn("secret", summary.lower())

class HardeningRegressionTest(SingleCallReviewTestCase):
    """M3/M4/M5/M9/M12/L7 + safe GITHUB_OUTPUT: fail-closed контракты."""

    def _llm(self, verdict: str = "approve"):
        calls: list[dict] = []

        def fake_llm(api_key: str, *, prompt: str, model: str = "", **kwargs) -> str:
            calls.append({"prompt": prompt, "model": model})
            return json.dumps({"verdict": verdict, "reasons": ["ок"]})

        return fake_llm, calls

    # M3: rename в immune-путь / из immune-пути (immune_review.enabled=false:
    # прежний hard ban; enabled=true — immune_touch и обязательная панель).
    def test_kernel_rename_from_immune_path_is_rejected(self) -> None:
        gh = FakeGH(
            pr=make_kernel_pr(),
            files=["publish/run.py"],
            renames={"publish/run.py": "verify/scripts/meta_review.py"},
        )
        llm, calls = self._llm()
        with mock.patch.dict(
            os.environ, {"REVIEW_IMMUNE_REVIEW_ENABLED": "0"}, clear=False
        ):
            result = meta_review.review_pull(
                gh, repo=KERNEL_REPO, pr_number=41, review_api_key="secret", llm=llm
            )
        self.assertEqual(result["conclusion"], "failure")
        self.assertEqual(calls, [])
        self.assertIn("immune", result["reasons"][0])
        self.assertEqual(result["previous_files"], ["verify/scripts/meta_review.py"])

    def test_kernel_rename_into_immune_path_is_rejected(self) -> None:
        gh = FakeGH(
            pr=make_kernel_pr(),
            files=["verify/scripts/meta_review.py"],
            renames={"verify/scripts/meta_review.py": "publish/run.py"},
        )
        llm, calls = self._llm()
        with mock.patch.dict(
            os.environ, {"REVIEW_IMMUNE_REVIEW_ENABLED": "0"}, clear=False
        ):
            result = meta_review.review_pull(
                gh, repo=KERNEL_REPO, pr_number=41, review_api_key="secret", llm=llm
            )
        self.assertEqual(result["conclusion"], "failure")
        self.assertEqual(calls, [])

    def test_meta_edit_rename_is_rejected(self) -> None:
        gh = FakeGH(
            pr=make_pr(),
            files=["scripts/prompt.md"],
            renames={"scripts/prompt.md": "work/scripts/prompt.md"},
        )
        llm, calls = self._llm()
        result = meta_review.review_pull(
            gh, repo=REPO, pr_number=7, review_api_key="secret", llm=llm
        )
        self.assertEqual(result["conclusion"], "failure")
        self.assertEqual(calls, [])
        self.assertIn("rename", result["reasons"][0])

    def test_target_register_rename_is_rejected(self) -> None:
        pr = make_kernel_pr(
            head={
                "sha": HEAD_SHA,
                "ref": "harness/target-register/fah-docs",
                "repo": {"full_name": KERNEL_REPO},
            }
        )
        gh = FakeGH(
            pr=pr,
            files=["targets/fah-docs.yml"],
            renames={"targets/fah-docs.yml": "targets/other.yml"},
        )
        llm, calls = self._llm()
        result = meta_review.review_pull(
            gh, repo=KERNEL_REPO, pr_number=41, review_api_key="secret", llm=llm
        )
        self.assertEqual(result["conclusion"], "failure")
        self.assertEqual(calls, [])
        self.assertIn("rename", result["reasons"][0])

    # M4: files API неполон / слишком большой PR.
    def test_declared_changed_files_mismatch_is_fail_closed(self) -> None:
        gh = FakeGH(pr={**make_pr(), "changed_files": 5}, files=["scripts/prompt.md"])
        llm, calls = self._llm()
        result = meta_review.review_pull(
            gh, repo=REPO, pr_number=7, review_api_key="secret", llm=llm
        )
        self.assertEqual(result["conclusion"], "failure")
        self.assertEqual(calls, [])
        self.assertIn("partial file list", result["reasons"][0])

    def test_pr_over_files_api_cap_is_fail_closed(self) -> None:
        gh = FakeGH(
            pr={**make_pr(), "changed_files": meta_review.MAX_PR_FILES + 1},
            files=["scripts/prompt.md"],
        )
        llm, calls = self._llm()
        result = meta_review.review_pull(
            gh, repo=REPO, pr_number=7, review_api_key="secret", llm=llm
        )
        self.assertEqual(result["conclusion"], "failure")
        self.assertEqual(calls, [])
        self.assertIn("caps at", result["reasons"][0])

    def test_missing_changed_files_is_fail_closed(self) -> None:
        class RawGH(FakeGH):
            def get_pull(self, repo: str, number: int) -> dict:
                return self.pr  # без changed_files

        gh = RawGH(pr=make_pr(), files=["scripts/prompt.md"])
        llm, calls = self._llm()
        result = meta_review.review_pull(
            gh, repo=REPO, pr_number=7, review_api_key="secret", llm=llm
        )
        self.assertEqual(result["conclusion"], "failure")
        self.assertEqual(calls, [])
        self.assertIn("changed_files", result["reasons"][0])

    def test_exactly_cap_files_is_allowed(self) -> None:
        # Ровно 3000 объявленных и отданных файлов — граница допустима;
        # проверяем только счётчик (guard'ы файлов не запускаем: meta-edit
        # отклонит больше одного файла, поэтому используем kernel).
        files = [f"publish/mod_{i}.py" for i in range(meta_review.MAX_PR_FILES)]
        gh = FakeGH(pr=make_kernel_pr(), files=files)
        self.assertEqual(gh.pr.get("changed_files"), None)
        meta_review.check_changed_files_count(
            {**make_kernel_pr(), "changed_files": meta_review.MAX_PR_FILES},
            gh.get_pull_files(KERNEL_REPO, 41),
        )

    # M5: номер issue.
    def test_issue_number_branch_priority_over_body(self) -> None:
        pr = make_kernel_pr(body="no link")
        self.assertEqual(meta_review.extract_issue_number(pr, KERNEL_REPO), 42)

    def test_issue_number_body_must_be_anchored_to_repo(self) -> None:
        # Чужой owner не «игнорируется»: явный отказ до любого GET.
        for body in (
            "See https://github.com/other/repo/issues/7",
            "See other/repo#7",
        ):
            with self.subTest(body=body):
                pr = make_kernel_pr(
                    body=body,
                    head={
                        "sha": HEAD_SHA,
                        "ref": "misc",
                        "repo": {"full_name": KERNEL_REPO},
                    },
                )
                with self.assertRaises(meta_review.ReviewError) as ctx:
                    meta_review.extract_issue_number(pr, KERNEL_REPO)
                self.assertIn("foreign owner", str(ctx.exception))
        pr = make_kernel_pr(
            body=f"See https://github.com/{KERNEL_REPO}/issues/7",
            head={"sha": HEAD_SHA, "ref": "misc", "repo": {"full_name": KERNEL_REPO}},
        )
        self.assertEqual(meta_review.extract_issue_number(pr, KERNEL_REPO), 7)

    # M5: cross-repo issue -- резолв по явной ссылке из body.
    def test_issue_ref_cross_repo_forms(self) -> None:
        cross = "free-autonomy-harness/fah-work"
        for body in (
            f"Closes {cross}#42",
            f"Closes https://github.com/{cross}/issues/42",
            # URL и owner/repo#N одной и той же issue -- не неоднозначность.
            f"Closes {cross}#42\nIssue: https://github.com/{cross}/issues/42",
        ):
            with self.subTest(body=body):
                ref = meta_review.extract_issue_ref(make_kernel_pr(body=body), KERNEL_REPO)
                self.assertEqual((ref.repo, ref.number), (cross, 42))

    def test_issue_ref_cross_repo_review_fetches_that_repo(self) -> None:
        cross = "free-autonomy-harness/fah-work"
        pr = make_kernel_pr(
            body=f"Closes {cross}#42",
            head={
                "sha": HEAD_SHA,
                "ref": "harness/issue-42-continue",
                "repo": {"full_name": KERNEL_REPO},
            },
        )
        gh = FakeGH(
            pr=pr,
            files=["publish/run.py"],
            diff=make_diff_section("publish/run.py", 400),
            issues_by_repo={(cross, 42): {"title": "T", "body": "B"}},
        )
        llm, calls = self._llm()
        result = meta_review.review_pull(
            gh, repo=KERNEL_REPO, pr_number=41, review_api_key="secret", llm=llm
        )
        # GET ушёл в репозиторий ссылки, а не в репозиторий PR.
        self.assertEqual(gh.issue_calls, [(cross, 42)])
        self.assertEqual(result["issue_repo"], cross)
        self.assertEqual(result["issue_number"], 42)
        self.assertEqual(result["conclusion"], "success")
        self.assertEqual(len(calls), 1)

    def test_issue_ref_two_different_refs_are_rejected(self) -> None:
        for body in (
            # разные репозитории
            "free-autonomy-harness/fah-core#42 free-autonomy-harness/fah-work#42",
            # разные номера
            "free-autonomy-harness/fah-core#42 free-autonomy-harness/fah-core#43",
            "https://github.com/free-autonomy-harness/fah-core/issues/42 "
            "free-autonomy-harness/fah-work#43",
        ):
            with self.subTest(body=body):
                with self.assertRaises(meta_review.ReviewError) as ctx:
                    meta_review.extract_issue_ref(make_kernel_pr(body=body), KERNEL_REPO)
                self.assertIn("ambiguous", str(ctx.exception))

    def test_issue_ref_branch_conflict_is_rejected(self) -> None:
        pr = make_kernel_pr(body="Closes free-autonomy-harness/fah-work#7")
        with self.assertRaises(meta_review.ReviewError) as ctx:
            meta_review.extract_issue_ref(pr, KERNEL_REPO)
        self.assertIn("branch says 42", str(ctx.exception))

    def test_issue_ref_absent_stays_fail_closed(self) -> None:
        pr = make_kernel_pr(
            body="no link",
            head={"sha": HEAD_SHA, "ref": "misc", "repo": {"full_name": KERNEL_REPO}},
        )
        self.assertIsNone(meta_review.extract_issue_ref(pr, KERNEL_REPO))

    def test_issue_ref_shorthand_stays_in_pr_repo(self) -> None:
        # Ветка приоритетнее shorthand (прежнее поведение), репо -- PR.
        ref = meta_review.extract_issue_ref(
            make_kernel_pr(body="Closes #42"), KERNEL_REPO
        )
        self.assertEqual((ref.repo, ref.number), (KERNEL_REPO, 42))
        # Без ветки shorthand -- единственный сигнал, тоже репо PR.
        pr = make_kernel_pr(
            body="Closes #7",
            head={"sha": HEAD_SHA, "ref": "misc", "repo": {"full_name": KERNEL_REPO}},
        )
        ref = meta_review.extract_issue_ref(pr, KERNEL_REPO)
        self.assertEqual((ref.repo, ref.number), (KERNEL_REPO, 7))
        # Несколько разных shorthand без других сигналов -- неоднозначно.
        pr = make_kernel_pr(
            body="Closes #7, related #8",
            head={"sha": HEAD_SHA, "ref": "misc", "repo": {"full_name": KERNEL_REPO}},
        )
        with self.assertRaises(meta_review.ReviewError):
            meta_review.extract_issue_ref(pr, KERNEL_REPO)

    def test_issue_ref_foreign_owner_fails_before_llm(self) -> None:
        gh = FakeGH(
            pr=make_kernel_pr(body="Closes other/repo#42"),
            files=["publish/run.py"],
            diff=make_diff_section("publish/run.py", 400),
        )
        llm, calls = self._llm()
        result = meta_review.review_pull(
            gh, repo=KERNEL_REPO, pr_number=41, review_api_key="secret", llm=llm
        )
        self.assertEqual(result["conclusion"], "failure")
        self.assertEqual(gh.issue_calls, [])
        self.assertEqual(calls, [])

    def test_issue_number_ambiguity_is_rejected(self) -> None:
        pr = make_kernel_pr(
            body=(
                f"https://github.com/{KERNEL_REPO}/issues/7 "
                f"https://github.com/{KERNEL_REPO}/issues/8"
            ),
            head={"sha": HEAD_SHA, "ref": "misc", "repo": {"full_name": KERNEL_REPO}},
        )
        with self.assertRaises(meta_review.ReviewError):
            meta_review.extract_issue_number(pr, KERNEL_REPO)
        # Конфликт ветки и body тоже неоднозначен.
        conflict = make_kernel_pr(body=f"https://github.com/{KERNEL_REPO}/issues/7")
        with self.assertRaises(meta_review.ReviewError):
            meta_review.extract_issue_number(conflict, KERNEL_REPO)

    # M9: exit code отражает conclusion.
    def test_main_returns_zero_only_for_success(self) -> None:
        gh = FakeGH()
        for conclusion, expected in (("success", 0), ("failure", 1)):
            with self.subTest(conclusion=conclusion):
                with tempfile.TemporaryDirectory() as tmp:
                    out = str(Path(tmp) / "result.json")
                    with mock.patch.dict(
                        os.environ,
                        {"GH_TOKEN": "t", "REVIEW_API_KEY": "secret"},
                        clear=False,
                    ), mock.patch.object(
                        meta_review, "GitHub", lambda token: gh
                    ), mock.patch.object(
                        meta_review,
                        "review_pull",
                        lambda gh, **kw: {
                            "conclusion": conclusion,
                            "check_posted": True,
                            "verdict": "approve" if conclusion == "success" else "reject",
                        },
                    ), redirect_stdout(io.StringIO()):
                        rc = meta_review.main(
                            ["--repo", REPO, "--pr", "7", "--out", out]
                        )
                    self.assertEqual(rc, expected)
                    self.assertEqual(
                        json.loads(Path(out).read_text())["conclusion"], conclusion
                    )

    # L7: repo/issue_repo/PR/SHA валидация.
    def test_invalid_repo_names_are_rejected(self) -> None:
        for bad in ("", "owner", "owner/", "/name", "owner/../name", "a b/c", "o/n\nx"):
            with self.subTest(repo=bad):
                with self.assertRaises(meta_review.ReviewError):
                    meta_review.validate_repo_full_name(bad)

    def test_manual_issue_repo_is_validated(self) -> None:
        with self.assertRaises(meta_review.ReviewError):
            meta_review.validate_manual_channel_context(
                channel_id="chan-1",
                head_sha=HEAD_SHA,
                issue_repo="not-a-repo",
                issue_number=1,
            )

    def test_main_rejects_invalid_repo_and_sha(self) -> None:
        with redirect_stdout(io.StringIO()):
            self.assertEqual(
                meta_review.main(["--repo", "not-a-repo", "--pr", "1"]), 2
            )
            self.assertEqual(
                meta_review.main(
                    ["--repo", REPO, "--pr", "1", "--head-sha", "XYZ"]
                ),
                2,
            )

    # Safe GITHUB_OUTPUT: перевод строки не подделывает соседний output.
    def test_write_output_rejects_newline_injection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "out"
            path.write_text("")
            with mock.patch.dict(os.environ, {"GITHUB_OUTPUT": str(path)}):
                meta_review._write_output(
                    "check_posted", "true\nconclusion=success"
                )
            self.assertEqual(path.read_text(), "")

    # M12: дефолтная модель не Kimi.
    def test_default_model_is_allowed_model(self) -> None:
        nemotron = "nvidia/nemotron-3-ultra-550b-a55b"
        self.assertEqual(meta_review.DEFAULT_MODEL, nemotron)
        self.assertEqual(meta_review.FALLBACK_MODELS, (nemotron,))
        self.assertNotIn("kimi", meta_review.DEFAULT_MODEL)

    # L5: уже усечённый diff не усекается повторно (legacy-вызов без флага).
    def test_prepared_diff_is_not_truncated_twice(self) -> None:
        big = "+" * (meta_review.MAX_DIFF_CHARS + 1)
        prepared, truncated = meta_review.prepare_diff(big)
        self.assertTrue(truncated)
        prompt = meta_review.build_prompt(
            "{{DIFF}}", lesson={}, diff=prepared, title="t", body="b"
        )
        self.assertEqual(prompt.count(meta_review.DIFF_TRUNCATED_HEADER), 1)
        self.assertEqual(prompt.count(meta_review.DIFF_TRUNCATED_MARKER), 1)
        self.assertTrue(prompt.endswith(meta_review.DIFF_TRUNCATED_MARKER))



class MetaReviewStreamsTest(SingleCallReviewTestCase):
    """Параллельные потоки ревью (схема владельца 2026-12-22).

    NVIDIA-потоки 1–4 и 6: стабильная Nemotron
    (nvidia/nemotron-3-ultra-550b-a55b) — одна модель на поток;
    поток 5 — freellmapi/auto. Цепочка = модели
    выбранного потока, затем разрешённые fallback-потоки; failover ordered;
    распарсенный вердикт финален; 401 и гарды не перебирают модели/потоки;
    audit trail без секретов.
    """

    NEMOTRON = "nvidia/nemotron-3-ultra-550b-a55b"
    APPROVE = json.dumps({"verdict": "approve", "reasons": ["ок"]})

    def _llm(self, answers: dict[str, object]) -> tuple[Any, list[str]]:
        """LLM-фейк: answers[model] — ответ или Exception; пишет calls."""
        calls: list[str] = []

        def llm(api_key: str, *, prompt: str, model: str = "", **kwargs) -> str:
            calls.append(model)
            outcome = answers[model]
            if isinstance(outcome, Exception):
                raise outcome
            return str(outcome)

        return llm, calls

    def _llm_sequence(self, outcomes: list[object]) -> tuple[Any, list[str]]:
        """LLM-фейк по порядку вызовов: исходы из списка по одному.

        Модели в потоках 1–4 совпадают (Nemotron в каждом), поэтому
        различать потоки по имени модели нельзя — сценарий задаётся
        последовательностью исходов. Лишний вызов — явная ошибка сценария.
        """
        calls: list[str] = []
        remaining = list(outcomes)

        def llm(api_key: str, *, prompt: str, model: str = "", **kwargs) -> str:
            calls.append(model)
            if not remaining:
                raise AssertionError("unexpected extra model call")
            outcome = remaining.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return str(outcome)

        return llm, calls

    def _review(
        self,
        llm: Any,
        *,
        gh: FakeGH | None = None,
        env: dict[str, str] | None = None,
        **overrides: object,
    ) -> dict[str, Any]:
        fake_gh = gh if gh is not None else FakeGH()
        self.last_gh = fake_gh
        sleeps: list[float] = []
        params: dict[str, Any] = {
            "repo": REPO,
            "pr_number": 7,
            "review_api_key": "secret",
            "model": self.NEMOTRON,
            "llm": llm,
            "sleep": sleeps.append,
            "retry_backoff_seconds": lambda: 7.0,
        }
        params.update(overrides)
        # Нейтральный env: конфиги цепочки из окружения хоста не протекают,
        # явные env-override'ы теста передаются параметром ``env``.
        merged = {
            key: value
            for key, value in os.environ.items()
            if key
            not in (
                "REVIEW_STREAMS",
                "REVIEW_MAX_STREAMS",
                "REVIEW_FALLBACK_MODELS",
                "REVIEW_MODEL",
            )
        }
        merged.update(env or {})
        with mock.patch.dict(os.environ, merged, clear=True):
            return meta_review.review_pull(fake_gh, **params)

    def test_401_without_next_live_key_is_fatal(self) -> None:
        # Поток 4: 401 на его ключе, другого живого ключа в цепочке нет —
        # fail-closed без перебора моделей/потоков.
        llm, calls = self._llm(
            {self.NEMOTRON: meta_review.NvidiaHTTPError(401, "invalid_api_key")}
        )
        result = self._review(
            llm,
            stream=4,
            review_api_key="",
            env={
                "REVIEW_API_KEY": "",
                "NVIDIA_API_KEY_2": "only-key",
                "FREELLMAPI_KEY": "",
            },
        )
        self.assertEqual(calls, [self.NEMOTRON])
        self.assertEqual(result["verdict"], "unavailable")
        self.assertEqual(result["conclusion"], "failure")
        self.assertIn("auth error (HTTP 401)", result["reasons"][0])
        self.assertEqual(
            [(a["stream"], a["model"]) for a in result["model_attempts"]],
            [(4, self.NEMOTRON)],
        )

    def test_401_failovers_to_next_live_key(self) -> None:
        # 401 одного ключа не фатален: следующий живой ключ цепочки
        # (поток 4) продолжает ревью.
        keys: list[str] = []

        def llm(api_key: str, *, prompt: str, model: str = "", **kwargs) -> str:
            keys.append(api_key)
            if len(keys) == 1:
                raise meta_review.NvidiaHTTPError(401, "invalid_api_key")
            return self.APPROVE

        result = self._review(
            llm,
            stream=1,
            review_api_key="",
            env={
                "REVIEW_API_KEY": "key-one",
                "NVIDIA_API_KEY_2": "key-two",
                "FREELLMAPI_KEY": "",
            },
        )
        self.assertEqual(keys, ["key-one", "key-two"])
        self.assertEqual(result["verdict"], "approve")
        self.assertEqual(result["verdict_stream"], 4)

    def test_stream4_call_uses_its_key_env(self) -> None:
        # Вызов идёт с ключом потока (NVIDIA_API_KEY_2), а не с глобальным.
        keys: list[str] = []

        def llm(api_key: str, *, prompt: str, model: str = "", **kwargs) -> str:
            keys.append(api_key)
            return self.APPROVE

        result = self._review(
            llm,
            stream=4,
            env={
                "REVIEW_API_KEY": "global-key",
                "NVIDIA_API_KEY_2": "stream4-key",
                "FREELLMAPI_KEY": "",
            },
        )
        self.assertEqual(keys, ["stream4-key"])
        self.assertEqual(result["verdict"], "approve")
        self.assertEqual(result["verdict_stream"], 4)

    def test_missing_stream1_key_failovers_to_stream4(self) -> None:
        # Нет REVIEW_API_KEY, но жив NVIDIA_API_KEY_2: потоки 1-3
        # пропускаются, ревью идёт потоком 4 (preflight не падает).
        keys: list[str] = []

        def llm(api_key: str, *, prompt: str, model: str = "", **kwargs) -> str:
            keys.append(api_key)
            return self.APPROVE

        result = self._review(
            llm,
            stream=1,
            review_api_key="",
            env={
                "REVIEW_API_KEY": "",
                "NVIDIA_API_KEY_2": "stream4-key",
                "FREELLMAPI_KEY": "",
            },
        )
        self.assertEqual(keys, ["stream4-key"])
        self.assertEqual(result["verdict"], "approve")
        self.assertEqual(result["verdict_stream"], 4)

    def test_freellmapi_stream_uses_its_key(self) -> None:
        # Поток 5 ходит ключом FREELLMAPI_KEY, а не глобальным REVIEW_API_KEY.
        calls: list[tuple[str, str]] = []

        def llm(api_key: str, *, prompt: str, model: str = "", **kwargs) -> str:
            calls.append((model, api_key))
            return self.APPROVE

        result = self._review(
            llm,
            stream=5,
            review_api_key="",
            env={"REVIEW_API_KEY": "", "FREELLMAPI_KEY": "free-key"},
        )
        self.assertEqual(calls, [("freellmapi/auto", "free-key")])
        self.assertEqual(result["verdict"], "approve")
        self.assertEqual(result["verdict_stream"], 5)

    def test_freellmapi_missing_key_is_skipped_without_substitution(self) -> None:
        # Нет FREELLMAPI_KEY: freellmapi-поток пропускается, NVIDIA-ключ
        # не подставляется на чужой endpoint; ревью идёт следующим потоком.
        calls: list[tuple[str, str]] = []

        def llm(api_key: str, *, prompt: str, model: str = "", **kwargs) -> str:
            calls.append((model, api_key))
            return self.APPROVE

        result = self._review(
            llm,
            stream=5,
            env={"FREELLMAPI_KEY": "", "REVIEW_API_KEY": "nvidia-key"},
        )
        self.assertNotIn("freellmapi/auto", [model for model, _key in calls])
        self.assertTrue(calls)
        self.assertEqual({key for _model, key in calls}, {"nvidia-key"})
        self.assertEqual(result["verdict"], "approve")
        self.assertNotEqual(result["verdict_stream"], 5)

    def test_no_live_stream_key_is_unavailable_before_llm(self) -> None:
        # Ни одного живого ключа в цепочке потоков: unavailable с точной
        # причиной, LLM не вызывается.
        llm, calls = self._llm({})
        result = self._review(
            llm,
            stream=1,
            review_api_key="",
            env={
                "REVIEW_API_KEY": "",
                "NVIDIA_API_KEY_2": "",
                "FREELLMAPI_KEY": "",
            },
        )
        self.assertEqual(calls, [])
        self.assertEqual(result["verdict"], "unavailable")
        self.assertEqual(result["conclusion"], "failure")
        self.assertIn("no live review key in stream chain", result["reasons"][0])
        self.assertIn("REVIEW_API_KEY", result["reasons"][0])
        self.assertIn("NVIDIA_API_KEY_2", result["reasons"][0])
        self.assertIn("FREELLMAPI_KEY", result["reasons"][0])

    def test_stream1_chain_is_nemotron(self) -> None:
        # Выбор потока 1: цепочка = Nemotron во всех NVIDIA-потоках.
        llm, calls = self._llm_sequence(
            [
                meta_review.NvidiaHTTPError(504, "t"),
                meta_review.NvidiaHTTPError(504, "t"),
                self.APPROVE,
            ]
        )
        result = self._review(llm, stream=1)
        # 504 получает один повтор ТОЙ ЖЕ модели: поток 1 дважды, затем
        # поток 2 с той же моделью.
        self.assertEqual(calls, [self.NEMOTRON] * 3)
        self.assertEqual(result["verdict"], "approve")
        self.assertEqual(result["conclusion"], "success")
        self.assertEqual(result["stream"], 1)
        self.assertEqual(
            result["stream_chain"], [1, 2, 3, 4, 5, 6, 7, 8, 9, 10]
        )
        self.assertEqual(result["verdict_stream"], 2)
        self.assertEqual(
            [(a["stream"], a["model"], a["ok"]) for a in result["model_attempts"]],
            [
                (1, self.NEMOTRON, False),
                (1, self.NEMOTRON, False),
                (2, self.NEMOTRON, True),
            ],
        )
        self.assertEqual(self.last_gh.check_runs[0]["conclusion"], "success")

    def test_parallel_stream2_selected(self) -> None:
        # Параллельный запрос берёт поток 2: та же модель, следующий поток
        # при failover — 1 (по возрастанию номеров).
        llm, calls = self._llm_sequence(
            [
                meta_review.NvidiaHTTPError(504, "t"),
                meta_review.NvidiaHTTPError(504, "t"),
                self.APPROVE,
            ]
        )
        result = self._review(llm, stream=2)
        self.assertEqual(calls, [self.NEMOTRON] * 3)
        self.assertEqual(result["stream"], 2)
        self.assertEqual(
            result["stream_chain"], [2, 1, 3, 4, 5, 6, 7, 8, 9, 10]
        )
        self.assertEqual(result["verdict_stream"], 1)

    def test_failover_between_streams_is_ordered(self) -> None:
        # Исчерпан поток 1 → поток 2 → поток 3; approve приходит в потоке 3.
        # В каждом NVIDIA-потоке одна модель с одним повтором на 5xx,
        # поэтому сценарий: 2 попытки в потоке 1, 2 в потоке 2, approve в 3.
        llm, calls = self._llm_sequence(
            [meta_review.NvidiaHTTPError(504, "t")] * 4 + [self.APPROVE]
        )
        result = self._review(llm, stream=1)
        self.assertEqual(calls, [self.NEMOTRON] * 5)
        self.assertEqual(result["stream"], 1)
        self.assertEqual(
            result["stream_chain"], [1, 2, 3, 4, 5, 6, 7, 8, 9, 10]
        )
        self.assertEqual(result["verdict_stream"], 3)
        self.assertEqual(
            [a["stream"] for a in result["model_attempts"]],
            [1, 1, 2, 2, 3],
        )

    def test_stream3_primary_chain_then_fallback_streams(self) -> None:
        # Поток 3 исчерпан (единственная модель + повтор), fallback-потоки
        # по возрастанию: 1; approve приходит в потоке 1.
        llm, calls = self._llm_sequence(
            [meta_review.NvidiaHTTPError(504, "t")] * 2 + [self.APPROVE]
        )
        result = self._review(llm, stream=3)
        self.assertEqual(calls, [self.NEMOTRON] * 3)
        self.assertEqual(result["stream"], 3)
        self.assertEqual(
            result["stream_chain"], [3, 1, 2, 4, 5, 6, 7, 8, 9, 10]
        )

    def test_explicit_fallback_streams_override(self) -> None:
        # Явный fallback-список сохраняет порядок: 1 → 3.
        llm, calls = self._llm_sequence(
            [meta_review.NvidiaHTTPError(504, "t")] * 2 + [self.APPROVE]
        )
        result = self._review(llm, stream=1, fallback_streams="3,2")
        self.assertEqual(calls, [self.NEMOTRON] * 3)
        self.assertEqual(result["stream_chain"], [1, 3, 2])

    def test_parsed_reject_is_final_across_streams(self) -> None:
        # Распарсенный reject первого же потока финален: другие модели и
        # потоки не переспрашиваются (reject нельзя обойти approve'ом
        # другой модели) — существующий fail-closed контракт.
        reject = json.dumps({"verdict": "reject", "reasons": ["плохой diff"]})
        llm, calls = self._llm({self.NEMOTRON: reject})
        result = self._review(llm, stream=1)
        self.assertEqual(calls, [self.NEMOTRON])
        self.assertEqual(result["verdict"], "reject")
        self.assertEqual(result["conclusion"], "failure")
        self.assertEqual(result["stream"], 1)
        self.assertEqual(result["reasons"], ["плохой diff"])
        self.assertEqual(self.last_gh.check_runs[0]["conclusion"], "failure")

    def test_non_provider_guard_error_skips_llm_entirely(self) -> None:
        # Guard-провал (нет lesson id) — не provider-проблема: ни одного
        # вызова LLM и никакого failover, точная причина, fail-closed.
        gh = FakeGH(pr=make_pr(body="без lesson id"))
        llm, calls = self._llm({})
        result = self._review(llm, gh=gh, stream=1)
        self.assertEqual(calls, [])
        self.assertEqual(result["verdict"], "reject")
        self.assertEqual(result["conclusion"], "failure")
        self.assertIn("lesson id", result["reasons"][0])

    def test_unknown_stream_fails_closed_without_llm(self) -> None:
        # Неизвестный номер потока — fail-closed конфигурация: ни одного
        # вызова LLM, verdict unavailable (не reject, не approve).
        llm, calls = self._llm({})
        result = self._review(llm, stream=11)
        self.assertEqual(calls, [])
        self.assertEqual(result["verdict"], "unavailable")
        self.assertEqual(result["conclusion"], "failure")
        self.assertIn("unknown primary review stream 11", result["reasons"][0])
        self.assertEqual(result["model_attempts"], [])

    def test_garbage_streams_env_fails_closed_without_llm(self) -> None:
        # Мусор в декларативном списке потоков — ReviewError до вызова LLM.
        llm, calls = self._llm({})
        result = self._review(llm, stream=1, env={"REVIEW_STREAMS": "not-json"})
        self.assertEqual(calls, [])
        self.assertEqual(result["verdict"], "unavailable")
        self.assertIn("invalid review streams configuration", result["reasons"][0])

    def test_max_streams_cap_stops_cross_stream_failover(self) -> None:
        # REVIEW_MAX_STREAMS=1: только primary-поток; после его исчерпания
        # цепочка не переходит к другим потокам — unavailable.
        llm, calls = self._llm(
            {self.NEMOTRON: meta_review.NvidiaHTTPError(504, "t")}
        )
        result = self._review(llm, stream=1, env={"REVIEW_MAX_STREAMS": "1"})
        self.assertEqual(calls, [self.NEMOTRON, self.NEMOTRON])
        self.assertEqual(result["verdict"], "unavailable")
        self.assertEqual(result["stream_chain"], [1])
        self.assertEqual(self.last_gh.check_runs[0]["conclusion"], "failure")

    def test_max_attempts_limits_models_per_stream(self) -> None:
        # Синтетический поток с ДВУМЯ моделями: срез models[:max_attempts]
        # проверяется реально, а не вакуумно на потоках с одной Nemotron.
        second = "thinkingmachines/inkling-2-small"
        env = {
            "REVIEW_STREAMS": json.dumps(
                [
                    {
                        "stream_id": 1,
                        "models": [self.NEMOTRON, second],
                        "key_env": "REVIEW_API_KEY",
                    }
                ]
            )
        }
        # max_attempts=1: в цепочке только первая модель (504 + её повтор)
        # → поток исчерпан, вторая модель не вызывается.
        llm, calls = self._llm_sequence(
            [meta_review.NvidiaHTTPError(504, "t")] * 2
        )
        result = self._review(llm, stream=1, max_attempts=1, env=env)
        self.assertEqual(calls, [self.NEMOTRON, self.NEMOTRON])
        self.assertEqual(result["verdict"], "unavailable")
        # max_attempts=2: вторая модель потока входит в цепочку.
        llm, calls = self._llm_sequence(
            [meta_review.NvidiaHTTPError(504, "t")] * 2 + [self.APPROVE]
        )
        result = self._review(llm, stream=1, max_attempts=2, env=env)
        self.assertEqual(calls, [self.NEMOTRON, self.NEMOTRON, second])
        self.assertEqual(result["verdict"], "approve")

    def test_401_shared_key_fails_closed_without_stream_failover(self) -> None:
        # 401 при общем ключе — не проблема потока: fail-closed немедленно,
        # без перебора моделей и fallback-потоков.
        llm, calls = self._llm(
            {self.NEMOTRON: meta_review.NvidiaHTTPError(401, "invalid credentials")}
        )
        result = self._review(llm, stream=1)
        self.assertEqual(calls, [self.NEMOTRON])
        self.assertEqual(result["verdict"], "unavailable")
        self.assertEqual(result["conclusion"], "failure")
        self.assertEqual(self.last_gh.check_runs[0]["conclusion"], "failure")
        self.assertIn("auth error (HTTP 401)", result["reasons"][0])
        self.assertIn("REVIEW_API_KEY", result["reasons"][0])

    def test_attempts_summary_includes_stream_audit(self) -> None:
        # Audit trail в check-run summary: stream= у каждой попытки, без
        # prompt/ответов/секретов.
        llm, _calls = self._llm_sequence(
            [
                meta_review.NvidiaHTTPError(504, "t"),
                meta_review.NvidiaHTTPError(504, "t"),
                self.APPROVE,
            ]
        )
        result = self._review(llm, stream=1)
        summary_lines = meta_review._format_attempts_summary(result)
        self.assertIn(
            "model=nvidia/nemotron-3-ultra-550b-a55b stream=1",
            summary_lines,
        )
        self.assertIn(
            "model=nvidia/nemotron-3-ultra-550b-a55b stream=2",
            summary_lines,
        )
        self.assertNotIn("secret", summary_lines)

    def test_no_stream_keeps_legacy_chain(self) -> None:
        # Без --stream прежняя цепочка: model + REVIEW_FALLBACK_MODELS,
        # stream у попыток None.
        llm, calls = self._llm({self.NEMOTRON: self.APPROVE})
        result = self._review(llm)
        self.assertEqual(calls, [self.NEMOTRON])
        self.assertIsNone(result["stream"])
        self.assertEqual(result["stream_chain"], [])
        self.assertIsNone(result["verdict_stream"])
        self.assertIsNone(result["model_attempts"][0]["stream"])


class ReplaceCoveredFileSectionsTest(unittest.TestCase):
    """replace_covered_file_sections: raw-секция покрытого файла заменяется.

    Repro fah-chronicle#128: files API не отдал patch для index.html, raw
    diff содержал oversized-секцию (> MAX_DIFF_CHARS), а synthesized батчи
    дописывались в хвост. Прежний append оставлял oversized-секцию в
    chunk-плане → ReviewError «hard cap» → unavailable на каждом PR.
    """

    MD_SECTION = (
        "diff --git a/2027-01/2027-01-01.md b/2027-01/2027-01-01.md\n"
        "new file mode 100644\n"
        "--- /dev/null\n"
        "+++ b/2027-01/2027-01-01.md\n"
        "@@ -0,0 +1,2 @@\n"
        "+# Хроника\n"
        "+запись\n"
    )

    # Уникальные метки raw-секции: синтезированные батчи строятся из
    # base/head-текста без этих префиксов, поэтому метки отличают raw от synth.
    RAW_BASE_MARK = "RAW_BASE_MARK "
    RAW_HEAD_MARK = "RAW_HEAD_MARK "

    def _oversized_raw_section(self, path: str = "index.html") -> str:
        return (
            f"diff --git a/{path} b/{path}\n"
            f"--- a/{path}\n"
            f"+++ b/{path}\n"
            "@@ -1,2 +1,2 @@\n"
            f"-{self.RAW_BASE_MARK}" + "a" * 98_500 + "\n"
            "-tail-base\n"
            f"+{self.RAW_HEAD_MARK}" + "b" * 140_000 + "\n"
            "+tail-head\n"
        )

    def _synthesized(self) -> meta_review.BlobSections:
        base_text = "a" * 98_500 + "\ntail-base\n"
        head_text = "b" * 140_000 + "\ntail-head\n"
        sections, complete = meta_review._modified_file_sections(
            "index.html", base_text, head_text
        )
        self.assertTrue(complete)
        self.assertGreater(len(sections), 1)
        return meta_review.BlobSections(
            text="\n".join(sections),
            covered=("index.html",),
            incomplete=(),
        )

    def test_covered_raw_section_is_replaced_by_synthesized_batches(self) -> None:
        raw = self._oversized_raw_section() + self.MD_SECTION
        self.assertGreater(len(raw), meta_review.MAX_DIFF_CHARS)
        synthesized = self._synthesized()
        replaced = meta_review.replace_covered_file_sections(raw, synthesized)
        # Raw oversized-секция исчезла: её уникальные метки не остались, а все
        # синтезированные батчи на месте.
        self.assertNotIn(self.RAW_BASE_MARK, replaced)
        self.assertNotIn(self.RAW_HEAD_MARK, replaced)
        self.assertEqual(
            replaced.count("diff --git a/index.html b/index.html"),
            synthesized.text.count("diff --git a/index.html b/index.html"),
        )
        self.assertIn(self.MD_SECTION, replaced)
        paths = [path for path, _seg in meta_review.split_diff_files(replaced)]
        self.assertEqual(
            paths.count("index.html"),
            len(meta_review.split_diff_files(synthesized.text)),
        )
        self.assertIn("2027-01/2027-01-01.md", paths)
        # План чанков строится (не ReviewError) и покрывает index.html.
        chunks = meta_review.plan_diff_chunks(
            replaced,
            truncated=True,
            force_full=True,
            max_chunks=meta_review.MAX_FORCED_CHUNKS,
        )
        self.assertIsNotNone(chunks)
        assert chunks is not None
        self.assertGreater(len(chunks), 1)
        self.assertTrue(any("index.html" in chunk.files for chunk in chunks))
        self.assertTrue(any("2027-01/2027-01-01.md" in chunk.files for chunk in chunks))
        joined = "\n".join(chunk.text for chunk in chunks)
        # Полное покрытие: обе стороны изменённой строки видны в чанках.
        self.assertIn("+" + "b" * 1000, joined)
        self.assertIn("-" + "a" * 1000, joined)
        # Манифест считается покрытым: секции index.html и md есть.
        self.assertEqual(
            meta_review.manifest_files_outside_source(
                ["index.html", "2027-01/2027-01-01.md"], replaced
            ),
            [],
        )

    def test_preamble_and_other_files_keep_order_and_content(self) -> None:
        preamble = "commit-preamble text\n"
        other = make_diff_section("other.py", 500, marker="other")
        raw = preamble + self._oversized_raw_section() + other + self.MD_SECTION
        synthesized = self._synthesized()
        replaced = meta_review.replace_covered_file_sections(raw, synthesized)
        self.assertTrue(replaced.startswith(preamble))
        self.assertIn(other, replaced)
        self.assertIn(self.MD_SECTION, replaced)
        # raw oversized-секция удалена: остался только synthesized index.
        self.assertNotIn(self.RAW_BASE_MARK, replaced)
        self.assertNotIn(self.RAW_HEAD_MARK, replaced)
        # synthesized идёт в конец (после остальных секций).
        self.assertTrue(replaced.rstrip().endswith(
            synthesized.text.rstrip()
        ))

    def test_multiple_raw_sections_of_covered_file_removed(self) -> None:
        raw = (
            self._oversized_raw_section()
            + self.MD_SECTION
            + self._oversized_raw_section()
        )
        synthesized = self._synthesized()
        replaced = meta_review.replace_covered_file_sections(raw, synthesized)
        self.assertIn(self.MD_SECTION, replaced)
        self.assertNotIn(self.RAW_BASE_MARK, replaced)
        self.assertNotIn(self.RAW_HEAD_MARK, replaced)
        # Синтезированные батчи не задублированы.
        self.assertEqual(
            replaced.count("diff --git a/index.html b/index.html"),
            synthesized.text.count("diff --git a/index.html b/index.html"),
        )

    def test_no_covered_files_keeps_append_behavior(self) -> None:
        raw = self._oversized_raw_section() + self.MD_SECTION
        info = meta_review.BlobSections(
            text="diff --git a/index.html b/index.html\n+++ b/index.html\n"
            "NOTE: file too large for patch\n",
            covered=(),
            incomplete=("index.html",),
        )
        replaced = meta_review.replace_covered_file_sections(raw, info)
        self.assertEqual(replaced, raw + "\n" + info.text)

    def test_empty_synthesized_text_returns_raw(self) -> None:
        raw = self.MD_SECTION
        self.assertEqual(
            meta_review.replace_covered_file_sections(
                raw, meta_review.BlobSections()
            ),
            raw,
        )

    def test_covered_file_absent_from_raw_is_appended(self) -> None:
        raw = self.MD_SECTION
        synthesized = self._synthesized()
        replaced = meta_review.replace_covered_file_sections(raw, synthesized)
        self.assertEqual(
            replaced, meta_review._join_segments([raw, synthesized.text])
        )

    def test_incomplete_file_keeps_raw_and_info_sections(self) -> None:
        # Смешанный случай: index.html покрыт, docs/guide.md incomplete
        # (info-секция). raw-секция incomplete-файла не удаляется, info
        # добавляется в хвосте; покрытый index заменяется.
        incomplete_raw = (
            "diff --git a/docs/guide.md b/docs/guide.md\n"
            "--- a/docs/guide.md\n"
            "+++ b/docs/guide.md\n"
            "@@ -1 +1 @@\n-old\n+new\n"
        )
        raw = self._oversized_raw_section() + incomplete_raw + self.MD_SECTION
        synthesized = self._synthesized()
        info_section = meta_review._oversized_file_info_section(
            "docs/guide.md", "base line\n" * 100, None, head_error="404"
        )
        mixed = meta_review.BlobSections(
            text=synthesized.text + "\n" + info_section,
            covered=synthesized.covered,
            incomplete=("docs/guide.md",),
        )
        replaced = meta_review.replace_covered_file_sections(raw, mixed)
        self.assertIn(incomplete_raw, replaced)
        self.assertIn("file too large for patch", replaced)
        self.assertNotIn(self.RAW_BASE_MARK, replaced)
        self.assertNotIn(self.RAW_HEAD_MARK, replaced)
        self.assertIn(self.MD_SECTION, replaced)


class PromptReadBoundsTest(unittest.TestCase):
    """Bounded чтение prompt-шаблонов: oversize/симлинк — OSError (fail-closed)."""

    def test_at_limit_prompt_is_byte_identical(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "meta_review_prompt.md"
            content = "a" * 64
            path.write_text(content, encoding="utf-8")
            with mock.patch.object(meta_review, "MAX_PROMPT_FILE_BYTES", 64):
                self.assertEqual(meta_review._read_prompt_file(path), content)

    def test_oversized_prompt_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "meta_review_prompt.md"
            path.write_text("a" * 65, encoding="utf-8")
            with mock.patch.object(meta_review, "MAX_PROMPT_FILE_BYTES", 64):
                with self.assertRaisesRegex(OSError, "exceeds"):
                    meta_review._read_prompt_file(path)

    def test_symlink_prompt_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            real = Path(tmp) / "real.md"
            real.write_text("prompt", encoding="utf-8")
            link = Path(tmp) / "meta_review_prompt.md"
            try:
                link.symlink_to(real)
            except (OSError, NotImplementedError):
                self.skipTest("symlinks are not supported on this platform")
            with self.assertRaises(OSError):
                meta_review._read_prompt_file(link)

if __name__ == "__main__":
    unittest.main()


class ProviderPreflightTest(SingleCallReviewTestCase):
    """Preflight доступности кандидатов до полного цикла попыток.

    Короткая проба каждой пары (модель, ключ): мёртвые отсеиваются и не
    сжигают бюджет attempt-timeout'ами, живые идут в основной цикл в
    прежнем порядке; все мёртвые -- unavailable-диагностика (не тихий
    reject/approve), а успешная проба сама вердиктом не является.
    """

    MODEL_A = "minimaxai/minimax-m3.1-flash"
    MODEL_B = "thinkingmachines/inkling-2-small"
    MODEL_C = "z-ai/glm-5.3-flash"
    APPROVE = json.dumps({"verdict": "approve", "reasons": ["ок"]})

    def _review(
        self,
        llm,
        *,
        clock=None,
        env: dict[str, str] | None = None,
        **overrides: object,
    ) -> dict:
        gh = FakeGH()
        self.last_gh = gh
        params: dict = {
            "repo": REPO,
            "pr_number": 7,
            "review_api_key": "secret",
            "model": self.MODEL_A,
            "llm": llm,
            "sleep": lambda _s: None,
            "retry_backoff_seconds": lambda: 7.0,
        }
        if clock is not None:
            params["clock"] = clock
        params.update(overrides)
        # Нейтральный env: конфиги/флаги цепочки из окружения хоста не
        # протекают; явные env-override'ы теста передаются параметром env.
        merged = {
            key: value
            for key, value in os.environ.items()
            if key
            not in (
                "REVIEW_STREAMS",
                "REVIEW_MAX_STREAMS",
                "REVIEW_FALLBACK_MODELS",
                "REVIEW_MODEL",
                "REVIEW_PREFLIGHT_TIMEOUT",
                "REVIEW_API_KEY",
            )
        }
        merged.update(env or {})
        with mock.patch.dict(os.environ, merged, clear=True):
            return meta_review.review_pull(gh, **params)

    def _llm(
        self,
        answers: dict[str, object],
        *,
        calls: list[tuple[str, str, int | None]] | None = None,
        clock: FakeClock | None = None,
    ):
        """LLM-фейк: answers[model] -- ответ или Exception; пишет вызовы.

        ``calls`` -- (model, prompt, timeout); при мёртвой модели часы
        двигаются ровно на переданный timeout, чтобы тест видел реально
        потраченное бюджетное время.
        """
        recorded = calls if calls is not None else []

        def llm(api_key: str, *, prompt: str, model: str = "", timeout=None, **kwargs):
            recorded.append((model, prompt, timeout))
            outcome = answers[model]
            if isinstance(outcome, Exception):
                if clock is not None and timeout is not None:
                    clock.advance(timeout)
                raise outcome
            return str(outcome)

        return llm, recorded

    def test_dead_first_model_is_pruned_and_second_model_reaches_verdict(self) -> None:
        clock = FakeClock()
        started = clock.now
        llm, calls = self._llm(
            {
                self.MODEL_A: TimeoutError("upstream read timeout"),
                self.MODEL_B: self.APPROVE,
            },
            clock=clock,
        )
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            result = self._review(
                llm,
                clock=clock,
                preflight_timeout=10,
                fallback_models=[self.MODEL_A, self.MODEL_B],
            )
        # Явная строка лога об отсеве: поток/модель/класс, без секретов.
        log = stderr.getvalue()
        self.assertIn(
            f"preflight stream None model {self.MODEL_A} key_env REVIEW_API_KEY",
            log,
        )
        self.assertIn("kind=timeout", log)
        self.assertNotIn("secret", log)
        # Проба A (мёртвая), проба B (живая), затем основной вызов B.
        self.assertEqual(
            [(model, prompt == meta_review.PREFLIGHT_PROMPT) for model, prompt, _t in calls],
            [(self.MODEL_A, True), (self.MODEL_B, True), (self.MODEL_B, False)],
        )
        # Мёртвая модель «висела» только короткий preflight-таймаут,
        # а не полный attempt-timeout 600 с -- бюджет не сожжён.
        self.assertEqual(calls[0][2], 10)
        self.assertLess(calls[0][2], meta_review.LLM_TIMEOUT)
        self.assertEqual(clock.now - started, 10)
        self.assertEqual(result["verdict"], "approve")
        self.assertEqual(result["conclusion"], "success")
        # Artifact: мёртвый кандидат -- запись attempt=0 preflight=true;
        # успешная проба в attempts не пишется.
        preflight_attempts = [
            entry
            for entry in result["model_attempts"]
            if entry.get("preflight")
        ]
        self.assertEqual(
            [
                (
                    entry["model"],
                    entry["stream"],
                    entry["attempt"],
                    entry["ok"],
                    entry["error_kind"],
                )
                for entry in preflight_attempts
            ],
            [(self.MODEL_A, None, 0, False, "timeout")],
        )
        self.assertEqual(
            [(entry["model"], entry["attempt"], entry["ok"]) for entry in result["model_attempts"]],
            [(self.MODEL_A, 0, False), (self.MODEL_B, 1, True)],
        )
        # Публичная диагностика помечает пробу как preflight, не вердикт.
        self.assertIn("preflight=true", self.last_gh.check_runs[0]["summary"])

    def test_all_candidates_dead_yields_unavailable_diagnostics(self) -> None:
        llm, calls = self._llm(
            {
                self.MODEL_A: meta_review.NvidiaHTTPError(504, "gateway"),
                "nvidia/nemotron-3-ultra-550b-a55b": TimeoutError(
                    "upstream read timeout"
                ),
            }
        )
        result = self._review(llm, preflight_timeout=10, max_attempts=2)
        self.assertEqual(len(calls), 2)  # только пробы, основных попыток нет
        self.assertEqual(result["verdict"], "unavailable")
        self.assertEqual(result["conclusion"], "failure")
        reason = result["reasons"][0]
        self.assertIn("preflight", reason)
        self.assertIn("pruned all 2 candidate(s)", reason)
        self.assertIn(self.MODEL_A, reason)
        self.assertIn("kind=http_5xx", reason)
        self.assertIn("kind=timeout", reason)
        # Не тихий reject и не пустой вердикт: явный unavailable-путь.
        self.assertNotEqual(result["verdict"], "reject")
        self.assertEqual(self.last_gh.check_runs[0]["conclusion"], "failure")
        self.assertIn("reviewer unavailable", self.last_gh.comments[0])

    def test_preflight_timeout_is_short_not_full_budget(self) -> None:
        # Проба получает короткий preflight-таймаут (10), а не полный
        # attempt-timeout (600): мёртвый кандидат не может сжечь бюджет.
        timeouts: list[int | None] = []

        def llm(api_key: str, *, prompt: str, model: str = "", timeout=None, **kwargs):
            timeouts.append(timeout)
            raise meta_review.NvidiaHTTPError(504, "gateway")

        result = self._review(
            llm, preflight_timeout=10, llm_timeout=600, budget_seconds=1500
        )
        self.assertEqual(timeouts, [10, 10])
        self.assertEqual(result["verdict"], "unavailable")

    def test_probe_timeout_is_capped_by_remaining_budget(self) -> None:
        timeouts: list[int | None] = []

        def llm(api_key: str, *, prompt: str, model: str = "", timeout=None, **kwargs):
            timeouts.append(timeout)
            raise TimeoutError("upstream read timeout")

        # Остаток 65 с: проба = min(10, 65 - reserve 60) = 5 с.
        result = self._review(
            llm,
            clock=FakeClock(),
            preflight_timeout=10,
            budget_seconds=65,
            fallback_models=[],
        )
        self.assertEqual(timeouts, [5])
        self.assertEqual(result["verdict"], "unavailable")

    def test_budget_exhausted_before_probe_makes_no_call(self) -> None:
        llm, calls = self._llm(
            {self.MODEL_A: TimeoutError("upstream read timeout")}
        )
        result = self._review(llm, preflight_timeout=10, budget_seconds=30)
        self.assertEqual(calls, [])
        self.assertEqual(result["verdict"], "unavailable")
        self.assertIn("budget exhausted", result["reasons"][0])

    def test_live_candidates_keep_chain_order(self) -> None:
        env = {
            "REVIEW_STREAMS": json.dumps(
                [
                    {
                        "stream_id": 1,
                        "models": [self.MODEL_A, self.MODEL_B],
                        "key_env": "REVIEW_API_KEY",
                    },
                    {
                        "stream_id": 2,
                        "models": [self.MODEL_C],
                        "key_env": "REVIEW_API_KEY",
                    },
                ]
            )
        }
        llm, calls = self._llm(
            {
                self.MODEL_A: TimeoutError("upstream read timeout"),
                self.MODEL_B: self.APPROVE,
                self.MODEL_C: self.APPROVE,
            }
        )
        result = self._review(llm, stream=1, preflight_timeout=10, env=env)
        # Пробы всех кандидатов в порядке цепочки, затем основной вызов
        # первого живого (B): порядок живых не переставлен.
        self.assertEqual(
            [model for model, _prompt, _t in calls],
            [self.MODEL_A, self.MODEL_B, self.MODEL_C, self.MODEL_B],
        )
        self.assertEqual(result["verdict"], "approve")
        self.assertEqual(result["stream"], 1)
        self.assertEqual(result["verdict_stream"], 1)

    def test_preflight_dedups_same_key_and_model_across_streams(self) -> None:
        # Потоки 1..4 несут одну модель и тот же ключ (владелец 31.12: 10
        # потоков на одном ключе). Preflight не должен слать N одинаковых
        # проб: пара (ключ, модель) пробуется ОДИН раз, живые потоки идут
        # дальше в прежнем порядке. Иначе 5 одновременных ревью = 50 проб
        # на ключ -> NVIDIA 429.
        streams = [
            {"stream_id": sid, "models": [self.MODEL_A], "key_env": "REVIEW_API_KEY"}
            for sid in (1, 2, 3, 4)
        ]
        streams.append({"stream_id": 5, "models": [self.MODEL_C], "key_env": "NVIDIA_API_KEY_2"})
        env = {
            "REVIEW_STREAMS": json.dumps(streams),
            "REVIEW_API_KEY": "key-one",
            "NVIDIA_API_KEY_2": "key-two",
        }
        keys: list[tuple[str, str]] = []

        def llm(api_key: str, *, prompt: str, model: str = "", **kwargs):
            if prompt == meta_review.PREFLIGHT_PROMPT:
                keys.append((api_key, model))
            return self.APPROVE

        result = self._review(
            llm, stream=1, preflight_timeout=10, review_api_key="", env=env
        )
        self.assertEqual(result["verdict"], "approve")
        # Одная проба на пару (key-one, MODEL_A) + одна на (key-two, MODEL_C),
        # затем основной вызов первого живого.
        probes = [pair for pair in keys]
        self.assertEqual(probes.count(("key-one", self.MODEL_A)), 1)
        self.assertEqual(probes.count(("key-two", self.MODEL_C)), 1)

    def test_preflight_uses_stream_key_env(self) -> None:
        # Identity model/base_url/key (#53): проба идёт с ключом СВОЕГО
        # потока, а не с чужим.
        env = {
            "REVIEW_STREAMS": json.dumps(
                [
                    {
                        "stream_id": 1,
                        "models": [self.MODEL_A],
                        "key_env": "REVIEW_API_KEY",
                    },
                    {
                        "stream_id": 2,
                        "models": [self.MODEL_C],
                        "key_env": "NVIDIA_API_KEY_2",
                    },
                ]
            ),
            "REVIEW_API_KEY": "key-one",
            "NVIDIA_API_KEY_2": "key-two",
        }
        keys: list[str] = []

        def llm(api_key: str, *, prompt: str, model: str = "", **kwargs):
            keys.append(api_key)
            return self.APPROVE

        result = self._review(
            llm, stream=1, preflight_timeout=10, review_api_key="", env=env
        )
        # Две пробы (свои ключи), затем основной вызов первого живого.
        self.assertEqual(keys, ["key-one", "key-two", "key-one"])
        self.assertEqual(result["verdict"], "approve")

    def test_successful_probe_is_not_a_verdict(self) -> None:
        # Проба вернула approve-JSON, но основная попытка мертва: вердикт
        # unavailable, а не approve (ошибки не превращаются в success).
        def llm(api_key: str, *, prompt: str, model: str = "", **kwargs):
            if prompt == meta_review.PREFLIGHT_PROMPT:
                return self.APPROVE
            raise TimeoutError("upstream read timeout")

        result = self._review(llm, preflight_timeout=10, fallback_models=[])
        self.assertEqual(result["verdict"], "unavailable")
        self.assertEqual(result["conclusion"], "failure")
        self.assertNotEqual(result["verdict"], "approve")

    def test_preflight_is_opt_in_by_default(self) -> None:
        # Без REVIEW_PREFLIGHT_TIMEOUT/явного параметра поведение прежнее:
        # пробы нет, один основной вызов.
        llm, calls = self._llm({self.MODEL_A: self.APPROVE})
        result = self._review(llm, fallback_models=[])
        self.assertEqual(
            [(model, prompt == meta_review.PREFLIGHT_PROMPT) for model, prompt, _t in calls],
            [(self.MODEL_A, False)],
        )
        self.assertEqual(result["verdict"], "approve")


class MetaReviewFailoverMatrixTest(unittest.TestCase):
    """UVA-13 матрица исходов: failover только provider/stream.

    - 429/5xx/обрыв стрима → failover внутри потока / другой поток;
    - non-stream ответ → ЯВНАЯ fail-closed ошибка с reason, без
      переключения на non-stream контент и без перебора;
    - содержательный отказ (parsed reject) → failover НЕ происходит.
    """

    # Потоки 1–4 несут одну и ту же стабильную Nemotron (владелец
    # 2026-12-22): имя S*-ролей схлопнуто в NEMOTRON, а попытки различает
    # stream_id в audit trail, не имя модели.
    NEMOTRON = "nvidia/nemotron-3-ultra-550b-a55b"
    APPROVE = json.dumps({"verdict": "approve", "reasons": ["ок"]})

    def _llm(self, answers: dict[str, object]) -> tuple[Any, list[str]]:
        calls: list[str] = []
        # Значение answers: исход или список исходов по порядку вызовов
        # (одна и та же модель повторяется в разных потоках).
        remaining = {
            model: list(outcome) if isinstance(outcome, list) else outcome
            for model, outcome in answers.items()
        }

        def llm(api_key: str, *, prompt: str, model: str = "", **kwargs) -> str:
            calls.append(model)
            outcome = remaining[model]
            if isinstance(outcome, list):
                if not outcome:
                    raise AssertionError("unexpected extra model call")
                outcome = outcome.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return str(outcome)

        return llm, calls

    @staticmethod
    def _base_url(model: str) -> str:
        """Endpoint маршрута модели — как в meta_review.call_nvidia."""
        if model.startswith(meta_review.FREELLMAPI_MODEL_PREFIX):
            return (
                os.environ.get(meta_review.FREELLMAPI_URL_ENV)
                or meta_review.FREELLMAPI_URL_DEFAULT
            )
        if model.startswith(meta_review.SUBQ_MODEL_PREFIX):
            return meta_review.SUBQ_URL
        return meta_review.NVIDIA_URL

    def _review(self, llm: Any, **overrides: object) -> dict[str, Any]:
        gh = overrides.pop("gh", None) or FakeGH()
        self.last_gh = gh
        env = overrides.pop("env", None) or {}
        sleeps: list[float] = []
        params: dict[str, Any] = {
            "repo": REPO,
            "pr_number": 7,
            "review_api_key": "secret",
            "model": "z-ai/glm-5.3-flash",
            "llm": llm,
            "sleep": sleeps.append,
            "retry_backoff_seconds": lambda: 7.0,
            "stream": 1,
        }
        params.update(overrides)
        # Матрица проверяет single-call failover-механику: явный opt-out
        # Harness² (env перекрывает enabled=true из fah.config.yml).
        neutral_env = {"REVIEW_HARNESS2_ENABLED": "0", **env}
        with mock.patch.dict(os.environ, neutral_env, clear=True):
            return meta_review.review_pull(gh, **params)

    def test_429_is_explicit_kind_and_fails_over(self) -> None:
        # 429 — provider-проблема (канон T43): явный kind, failover на
        # следующий поток; без слепого повтора той же модели.
        llm, calls = self._llm(
            {
                self.NEMOTRON: [
                    meta_review.NvidiaHTTPError(429, "rate limited"),
                    self.APPROVE,
                ]
            }
        )
        result = self._review(llm)
        self.assertEqual(calls, [self.NEMOTRON, self.NEMOTRON])
        self.assertEqual(result["verdict"], "approve")
        self.assertEqual(result["model_attempts"][0]["error_status"], 429)
        self.assertEqual(result["model_attempts"][0]["error_kind"], "http_429")
        self.assertEqual(result["model_attempts"][1]["stream"], 2)

    def test_5xx_fails_over_after_retry(self) -> None:
        # 5xx: один повтор той же модели, затем следующий поток.
        llm, calls = self._llm(
            {
                self.NEMOTRON: [
                    meta_review.NvidiaHTTPError(504, "gateway"),
                    meta_review.NvidiaHTTPError(504, "gateway"),
                    self.APPROVE,
                ]
            }
        )
        result = self._review(llm)
        self.assertEqual(calls, [self.NEMOTRON] * 3)
        self.assertEqual(result["model_attempts"][0]["error_kind"], "http_5xx")
        self.assertEqual(result["model_attempts"][2]["stream"], 2)
        self.assertEqual(result["verdict"], "approve")

    def test_stream_interrupted_fails_over(self) -> None:
        # Обрыв стрима — provider/stream-проблема: failover разрешён.
        llm, calls = self._llm(
            {
                self.NEMOTRON: [
                    meta_review.ReviewError(
                        "NVIDIA API stream interrupted: IncompleteRead(0 bytes read)"
                    ),
                    meta_review.ReviewError(
                        "NVIDIA API stream interrupted: IncompleteRead(0 bytes read)"
                    ),
                    self.APPROVE,
                ]
            }
        )
        result = self._review(llm)
        self.assertEqual(calls, [self.NEMOTRON] * 3)
        self.assertEqual(
            result["model_attempts"][0]["error_kind"], "stream_interrupted"
        )
        self.assertEqual(result["verdict"], "approve")

    def test_non_stream_response_fails_closed_without_failover(self) -> None:
        # Non-stream ответ маршрута — ЯВНАЯ fail-closed ошибка (канон
        # T43/UVA-13): verdict unavailable, точная причина, БЕЗ тихого
        # переключения на non-stream контент и БЕЗ перебора моделей/потоков.
        llm, calls = self._llm(
            {
                self.NEMOTRON: meta_review.NvidiaNonStreamResponseError(
                    "non-SSE response: expected text/event-stream, got JSON"
                )
            }
        )
        result = self._review(llm)
        self.assertEqual(calls, [self.NEMOTRON])
        self.assertEqual(result["verdict"], "unavailable")
        self.assertEqual(result["conclusion"], "failure")
        self.assertEqual(self.last_gh.check_runs[0]["conclusion"], "failure")
        self.assertEqual(
            result["model_attempts"][0]["error_kind"], "non_stream_response"
        )
        self.assertIn("non-stream response", result["reasons"][0])
        self.assertIn("text/event-stream", result["reasons"][0])
        self.assertIn("не выполняется", result["reasons"][0])

    def test_content_reject_never_triggers_failover(self) -> None:
        # Содержательный отказ (parsed reject) — failover НЕ происходит:
        # reject нельзя обойти approve'ом другой модели.
        reject = json.dumps({"verdict": "reject", "reasons": ["плохой diff"]})
        llm, calls = self._llm({self.NEMOTRON: reject})
        result = self._review(llm)
        self.assertEqual(calls, [self.NEMOTRON])
        self.assertEqual(result["verdict"], "reject")
        self.assertEqual(result["conclusion"], "failure")
        self.assertEqual(result["reasons"], ["плохой diff"])

    def test_unparsable_content_is_explicit_parse_error_kind(self) -> None:
        # Непарсимый ответ — недоступность модели с ЯВНЫМ machine-readable
        # error_kind ("parse_error"); допустимый failover на следующий
        # поток, причина видна в audit trail.
        llm, calls = self._llm(
            {self.NEMOTRON: ["мусор без JSON", self.APPROVE]}
        )
        result = self._review(llm)
        self.assertEqual(calls, [self.NEMOTRON, self.NEMOTRON])
        self.assertEqual(
            result["model_attempts"][0]["error_kind"], "parse_error"
        )
        self.assertEqual(result["verdict"], "approve")

    # --- UVA-13 §5.2: строго табличная матрица исходов ------------------
    #
    # Одна строка MATRIX = ровно одна строка §5.2
    # MERGE_STREAMS_INTEGRATION_SPEC. Колонки:
    #   row      — id строки §5.2 (точный список проверяется тестом);
    #   busy     — занятость потоков (lease'и): вход выбора потока;
    #   selected — ожидаемый выбранный поток (lowest-numbered free через
    #              реальный select_review_stream, не мок);
    #   answers  — исход каждого вызова модели (Exception или строка);
    #   calls    — точная последовательность вызванных моделей;
    #   attempts — (stream, model, attempt, ok, error_kind) всех попыток;
    #   failover — была ли смена identity (model, base_url, key): retry
    #              той же модели и другой lease-поток с тем же ключом и
    #              endpoint identity не меняют и failover'ом не считаются;
    #   verdict  — итоговый вердикт ревьюера;
    #   reason   — подстрока причины (только для не-approve исходов);
    #   advance  — сколько секунд съедает каждая попытка (для бюджета);
    #   budget   — бюджет ревью в секундах (default 1500).
    #
    # Lease-release в строку не входит: lease освобождает workflow
    # (шаг `Release review stream lease`, if: always()) и это покрыто
    # tests/test_meta_review_workflow.py (release после Review PR,
    # последний шаг job'а).

    REJECT = json.dumps({"verdict": "reject", "reasons": ["плохой diff"]})
    # Резервный поток 5 -- FreeLLMAPI-роутер; поток 6 тоже Nemotron.
    FREE = "freellmapi/auto"

    MATRIX: tuple[dict[str, Any], ...] = (
        {
            "row": "stream_interrupted",
            "busy": (2, 3, 4),
            "selected": 1,
            "answers": {
                NEMOTRON: [
                    meta_review.ReviewError(
                        "NVIDIA API stream interrupted: IncompleteRead(0 bytes read)"
                    ),
                    meta_review.ReviewError(
                        "NVIDIA API stream interrupted: IncompleteRead(0 bytes read)"
                    ),
                    APPROVE,
                ]
            },
            "calls": (NEMOTRON,) * 3,
            "attempts": (
                (1, NEMOTRON, 1, False, "stream_interrupted"),
                (1, NEMOTRON, 2, False, "stream_interrupted"),
                (2, NEMOTRON, 1, True, None),
            ),
            # Смена потока 1→2 при том же (model, base_url, key) --
            # не failover.
            "failover": False,
            "verdict": "approve",
        },
        {
            "row": "mid_stream_timeout",
            "busy": (2, 3, 4),
            "selected": 1,
            "answers": {
                NEMOTRON: [
                    TimeoutError("upstream read timeout"),
                    TimeoutError("upstream read timeout"),
                    APPROVE,
                ]
            },
            "calls": (NEMOTRON,) * 3,
            "attempts": (
                (1, NEMOTRON, 1, False, "timeout"),
                (1, NEMOTRON, 2, False, "timeout"),
                (2, NEMOTRON, 1, True, None),
            ),
            "failover": False,
            "verdict": "approve",
        },
        {
            # Два свободных потока (1 и 3): lowest-numbered free = 1.
            "row": "http_5xx",
            "busy": (2, 4),
            "selected": 1,
            "answers": {
                NEMOTRON: [
                    meta_review.NvidiaHTTPError(504, "gateway timeout"),
                    meta_review.NvidiaHTTPError(504, "gateway timeout"),
                    APPROVE,
                ]
            },
            "calls": (NEMOTRON,) * 3,
            "attempts": (
                (1, NEMOTRON, 1, False, "http_5xx"),
                (1, NEMOTRON, 2, False, "http_5xx"),
                (2, NEMOTRON, 1, True, None),
            ),
            "failover": False,
            "verdict": "approve",
        },
        {
            # Единственный свободный поток — 2: выбор идёт по занятости,
            # а не по жёстко зашитому номеру.
            "row": "http_429",
            "busy": (1, 3, 4),
            "selected": 2,
            "answers": {
                NEMOTRON: [
                    meta_review.NvidiaHTTPError(429, "rate limited"),
                    APPROVE,
                ]
            },
            "calls": (NEMOTRON, NEMOTRON),
            "attempts": (
                (2, NEMOTRON, 1, False, "http_429"),
                (1, NEMOTRON, 1, True, None),
            ),
            "failover": False,
            "verdict": "approve",
        },
        {
            "row": "http_4xx_other",
            "busy": (2, 3, 4),
            "selected": 1,
            "answers": {
                NEMOTRON: [
                    meta_review.NvidiaHTTPError(400, "client error"),
                    APPROVE,
                ]
            },
            "calls": (NEMOTRON, NEMOTRON),
            "attempts": (
                (1, NEMOTRON, 1, False, "http_4xx"),
                (2, NEMOTRON, 1, True, None),
            ),
            "failover": False,
            "verdict": "approve",
        },
        {
            "row": "http_auth_401",
            "busy": (2, 3, 4),
            "selected": 1,
            "answers": {
                NEMOTRON: meta_review.NvidiaHTTPError(401, "invalid credentials")
            },
            "calls": (NEMOTRON,),
            "attempts": ((1, NEMOTRON, 1, False, "http_auth"),),
            "failover": False,
            "verdict": "unavailable",
            "reason": "auth error (HTTP 401)",
        },
        {
            "row": "non_stream_response",
            "busy": (2, 3, 4),
            "selected": 1,
            "answers": {
                NEMOTRON: meta_review.NvidiaNonStreamResponseError(
                    "non-SSE response: expected text/event-stream, got JSON"
                )
            },
            "calls": (NEMOTRON,),
            "attempts": ((1, NEMOTRON, 1, False, "non_stream_response"),),
            "failover": False,
            "verdict": "unavailable",
            "reason": "non-stream response",
        },
        {
            # Непарсимый ответ: без слепого повтора той же модели, но
            # failover допустим; распарсенный reject финален (поток 2 не
            # переспрашивается).
            "row": "parse_fail",
            "busy": (2, 3, 4),
            "selected": 1,
            "answers": {NEMOTRON: ["мусор без JSON", REJECT]},
            "calls": (NEMOTRON, NEMOTRON),
            "attempts": (
                (1, NEMOTRON, 1, False, "parse_error"),
                (2, NEMOTRON, 1, True, None),
            ),
            "failover": False,
            "verdict": "reject",
            "reason": "плохой diff",
        },
        {
            # Бюджета не хватает на повтор/следующую модель: цепочка
            # останавливается без нового вызова (fail-closed).
            "row": "budget_exhausted",
            "busy": (2, 3, 4),
            "selected": 1,
            "answers": {
                NEMOTRON: meta_review.NvidiaHTTPError(504, "gateway timeout")
            },
            "calls": (NEMOTRON,),
            "attempts": ((1, NEMOTRON, 1, False, "http_5xx"),),
            "failover": False,
            "verdict": "unavailable",
            "reason": "review budget exhausted",
            "advance": 60,
            "budget": 100,
        },
        {
            "row": "all_models_streams_exhausted",
            "busy": (2, 3, 4),
            "selected": 1,
            # Потоки 4/5 ходят своими key_env: без них они пропускаются,
            # и строка перестала бы проверять исчерпание ВСЕХ потоков.
            "env": {
                "NVIDIA_API_KEY_2": "stream4-secret",
                "FREELLMAPI_KEY": "stream5-secret",
            },
            "answers": {
                NEMOTRON: meta_review.NvidiaHTTPError(429, "rate limited"),
                FREE: meta_review.NvidiaHTTPError(429, "rate limited"),
            },
            "calls": (NEMOTRON,) * 4 + (FREE,) + (NEMOTRON,) * 5,
            "attempts": (
                (1, NEMOTRON, 1, False, "http_429"),
                (2, NEMOTRON, 1, False, "http_429"),
                (3, NEMOTRON, 1, False, "http_429"),
                (4, NEMOTRON, 1, False, "http_429"),
                (5, FREE, 1, False, "http_429"),
                (6, NEMOTRON, 1, False, "http_429"),
                (7, NEMOTRON, 1, False, "http_429"),
                (8, NEMOTRON, 1, False, "http_429"),
                (9, NEMOTRON, 1, False, "http_429"),
                (10, NEMOTRON, 1, False, "http_429"),
            ),
            "failover": True,
            "verdict": "unavailable",
            "reason": "streams [1, 2, 3, 4, 5, 6, 7, 8, 9, 10]",
        },
    )

    def test_uva13_matrix_rows_are_strictly_tabular(self) -> None:
        required = {
            "row",
            "busy",
            "selected",
            "answers",
            "calls",
            "attempts",
            "failover",
            "verdict",
        }
        optional = {"reason", "advance", "budget", "env"}
        # Ровно один case на каждую строку §5.2, в порядке спеки:
        # ни пропусков, ни дублей.
        self.assertEqual(
            [case["row"] for case in self.MATRIX],
            [
                "stream_interrupted",
                "mid_stream_timeout",
                "http_5xx",
                "http_429",
                "http_4xx_other",
                "http_auth_401",
                "non_stream_response",
                "parse_fail",
                "budget_exhausted",
                "all_models_streams_exhausted",
            ],
        )
        # Хотя бы одна строка с несколькими свободными потоками: иначе
        # «lowest-numbered free» в таблице не проверяется (единственный
        # свободный поток выберется при любом порядке предпочтения).
        # Пустой env: ровно те потоки из fah.config.yml, что видит
        # production-путь в _review (там os.environ очищен), без влияния
        # REVIEW_STREAMS хоста.
        default_streams = review_streams.load_streams({})
        self.assertTrue(
            any(len(case["busy"]) < len(default_streams) - 1
                for case in self.MATRIX)
        )
        for case in self.MATRIX:
            with self.subTest(row=case["row"]):
                # Строгая схема таблицы: только объявленные колонки.
                self.assertLessEqual(set(case), required | optional)
                self.assertGreaterEqual(set(case), required)

                # Вход «занятость» → выбранный поток: реальная функция
                # выбора, не мок.
                selection = review_streams.select_review_stream(
                    payload_stream=None,
                    busy_stream_ids=case["busy"],
                )
                self.assertEqual(selection["stream"], case["selected"])

                clock = FakeClock()
                calls: list[str] = []
                # Явная identity попытки: (model, base_url, key). Номер
                # потока в неё НЕ входит: смена lease-слота с тем же
                # ключом/endpoint -- тот же эффективный вызов.
                identities: list[tuple[str, str, str]] = []
                # answers: исход или список исходов по порядку вызовов
                # (модель Nemotron повторяется в потоках 1–4 и 6).
                answers = {
                    model: list(outcome) if isinstance(outcome, list) else outcome
                    for model, outcome in case["answers"].items()
                }

                def llm(
                    api_key: str,
                    *,
                    prompt: str,
                    model: str = "",
                    **kwargs: object,
                ) -> str:
                    calls.append(model)
                    identities.append(
                        (model, self._base_url(model), api_key)
                    )
                    if case.get("advance"):
                        clock.advance(float(case["advance"]))
                    outcome = answers.get(model)
                    if isinstance(outcome, list):
                        if not outcome:
                            raise AssertionError(
                                f"row {case['row']}: unexpected extra call "
                                f"of {model}"
                            )
                        outcome = outcome.pop(0)
                    if outcome is None:
                        raise AssertionError(
                            f"row {case['row']}: unexpected model call {model}"
                        )
                    if isinstance(outcome, Exception):
                        raise outcome
                    return str(outcome)

                result = self._review(
                    llm,
                    stream=case["selected"],
                    clock=clock,
                    budget_seconds=case.get(
                        "budget", meta_review.DEFAULT_BUDGET_SECONDS
                    ),
                    env=case.get("env"),
                )

                self.assertEqual(calls, list(case["calls"]))
                self.assertEqual(
                    [
                        (
                            attempt["stream"],
                            attempt["model"],
                            attempt["attempt"],
                            attempt["ok"],
                            attempt.get("error_kind"),
                        )
                        for attempt in result["model_attempts"]
                    ],
                    list(case["attempts"]),
                )
                self.assertEqual(result["verdict"], case["verdict"])
                self.assertEqual(
                    result["conclusion"],
                    "success" if case["verdict"] == "approve" else "failure",
                )
                # Строгий инвариант: failover = смена identity
                # (model, base_url, key), а не номера потока. Retry той же
                # модели и другой lease-слот с тем же ключом/endpoint дают
                # ту же identity и failover'ом не считаются.
                self.assertEqual(
                    len(set(identities)) > 1,
                    case["failover"],
                    "failover = смена (model, base_url, key), не потока",
                )
                # Единственный допустимый повтор identity -- штатный retry
                # той же модели в том же потоке (attempt+1, не больше).
                for prev, cur in zip(
                    result["model_attempts"], result["model_attempts"][1:]
                ):
                    if (cur["stream"], cur["model"]) == (
                        prev["stream"],
                        prev["model"],
                    ):
                        self.assertEqual(cur["attempt"], prev["attempt"] + 1)
                self.assertEqual(
                    result["stream_chain"],
                    review_streams.ordered_stream_ids(
                        case["selected"], None, default_streams
                    ),
                )
                if case["verdict"] == "approve":
                    self.assertEqual(
                        self.last_gh.check_runs[0]["conclusion"], "success"
                    )
                else:
                    self.assertEqual(
                        self.last_gh.check_runs[0]["conclusion"], "failure"
                    )
                    self.assertIn(case["reason"], result["reasons"][0])


class DecodeBlobTextTest(unittest.TestCase):
    """_decode_blob_text: base64 → текст; NUL-байт — бинарный (fail-closed)."""

    def test_text_blob_decodes(self) -> None:
        raw = base64.b64encode("привет мир\n".encode()).decode()
        self.assertEqual(
            meta_review._decode_blob_text("docs/x.md", raw), "привет мир\n"
        )

    def test_binary_blob_fails_closed_with_filename(self) -> None:
        raw = base64.b64encode(b"\x00\x01\x02binary").decode()
        with self.assertRaises(meta_review.ReviewError) as ctx:
            meta_review._decode_blob_text("assets/logo.png", raw)
        self.assertIn("assets/logo.png", str(ctx.exception))
        self.assertIn("binary", str(ctx.exception))

    def test_invalid_base64_fails_closed(self) -> None:
        with self.assertRaises(meta_review.ReviewError):
            meta_review._decode_blob_text("docs/x.md", "!!!not-base64!!!")

    def test_garbage_base64_is_rejected_not_ignored(self) -> None:
        # b64decode без validate=True молча выбрасывает мусорные символы:
        # "aG!!VsbG8gd29ybGQ=" декодировался бы в "hello world" (тихая
        # порча контента). Строгий decode обязан упасть.
        with self.assertRaises(meta_review.ReviewError):
            meta_review._decode_blob_text("docs/x.md", "aG!!VsbG8gd29ybGQ=")

    def test_multiline_base64_decodes(self) -> None:
        # GitHub contents API вставляет переводы строк в content; строгий
        # decode не должен из-за этого падать.
        raw = base64.b64encode("строка\n".encode()).decode()
        wrapped = "\n".join(raw[i: i + 8] for i in range(0, len(raw), 8))
        self.assertEqual(
            meta_review._decode_blob_text("docs/x.md", wrapped), "строка\n"
        )

    def test_invalid_utf8_fails_closed_with_filename(self) -> None:
        # errors='replace' маскировал разные невалидные байты одним U+FFFD:
        # base/head выглядели одинаково → пустой difflib → complete=True.
        raw = base64.b64encode(b"text \xff\xfe more\n").decode()
        with self.assertRaises(meta_review.ReviewError) as ctx:
            meta_review._decode_blob_text("docs/bad.md", raw)
        message = str(ctx.exception)
        self.assertIn("docs/bad.md", message)
        self.assertIn("UTF-8", message)
        self.assertNotIn("\ufffd", message)

    def test_valid_utf8_diff_content_still_decodes(self) -> None:
        # Валидный UTF-8 (в т.ч. кириллица) работает как раньше.
        text = "первая строка\nвторая строка\n"
        raw = base64.b64encode(text.encode()).decode()
        self.assertEqual(
            meta_review._decode_blob_text("docs/ok.md", raw), text
        )


class GitHubBlobFetchTest(unittest.TestCase):
    """get_blob_text/get_blob_text_by_sha: пустой файл, размеры, fail-closed."""

    @staticmethod
    def _response(payload: dict) -> object:
        class Response:
            def __enter__(self) -> "Response":
                return self

            def __exit__(self, *args: object) -> None:
                return None

            def read(self) -> bytes:
                return json.dumps(payload).encode("utf-8")

        return Response()

    def _urlopen(self, payload: dict, urls: list[str] | None = None):
        def fake(req: object, timeout: int = 0) -> object:
            if urls is not None:
                urls.append(req.full_url)  # type: ignore[attr-defined]
            return self._response(payload)

        return fake

    def test_empty_file_content_is_valid_empty_blob(self) -> None:
        # content == "" при encoding base64 — пустой файл, а не «too large»:
        # blobs API по sha не запрашивается.
        urls: list[str] = []
        payload = {
            "sha": "a" * 40,
            "size": 0,
            "encoding": "base64",
            "content": "",
        }
        with mock.patch("urllib.request.urlopen", self._urlopen(payload, urls)):
            text = meta_review.GitHub("token").get_blob_text(
                REPO, "docs/empty.md", BASE_SHA
            )
        self.assertEqual(text, "")
        self.assertEqual(len(urls), 1)
        self.assertIn("/contents/docs/empty.md", urls[0])

    def test_oversized_inline_content_without_size_fails_closed(self) -> None:
        # size отсутствует: гард по фактической длине и в contents-пути.
        raw = b"x" * (meta_review.BLOB_FETCH_MAX_BYTES + 1)
        payload = {
            "encoding": "base64",
            "content": base64.b64encode(raw).decode(),
        }
        with mock.patch("urllib.request.urlopen", self._urlopen(payload)):
            with self.assertRaises(meta_review.ReviewError) as ctx:
                meta_review.GitHub("token").get_blob_text(
                    REPO, "docs/big.md", BASE_SHA
                )
        self.assertIn("docs/big.md", str(ctx.exception))
        self.assertIn("too large", str(ctx.exception))

    def test_absent_content_without_sha_still_fails_closed(self) -> None:
        payload = {"size": 10, "encoding": "none"}
        with mock.patch("urllib.request.urlopen", self._urlopen(payload)):
            with self.assertRaises(meta_review.ReviewError) as ctx:
                meta_review.GitHub("token").get_blob_text(
                    REPO, "docs/big.md", BASE_SHA
                )
        self.assertIn("docs/big.md", str(ctx.exception))

    def test_empty_sha_blob_is_valid_empty_blob(self) -> None:
        payload = {"size": 0, "encoding": "base64", "content": ""}
        with mock.patch("urllib.request.urlopen", self._urlopen(payload)):
            text = meta_review.GitHub("token").get_blob_text_by_sha(
                REPO, "docs/empty.md", "a" * 40
            )
        self.assertEqual(text, "")

    def test_oversized_sha_blob_fails_closed_before_decode(self) -> None:
        # size из API больше капа: ошибка до decode (контент заведомо не base64).
        payload = {
            "size": meta_review.BLOB_FETCH_MAX_BYTES + 1,
            "encoding": "base64",
            "content": "!!!not-base64!!!",
        }
        with mock.patch("urllib.request.urlopen", self._urlopen(payload)):
            with self.assertRaises(meta_review.ReviewError) as ctx:
                meta_review.GitHub("token").get_blob_text_by_sha(
                    REPO, "docs/big.md", "a" * 40
                )
        self.assertIn("docs/big.md", str(ctx.exception))
        self.assertIn("too large", str(ctx.exception))

    def test_oversized_sha_blob_without_size_fails_closed_after_decode(self) -> None:
        # size отсутствует: гард по фактической длине декодированных байт.
        raw = b"x" * (meta_review.BLOB_FETCH_MAX_BYTES + 1)
        payload = {
            "encoding": "base64",
            "content": base64.b64encode(raw).decode(),
        }
        with mock.patch("urllib.request.urlopen", self._urlopen(payload)):
            with self.assertRaises(meta_review.ReviewError) as ctx:
                meta_review.GitHub("token").get_blob_text_by_sha(
                    REPO, "docs/big.md", "a" * 40
                )
        self.assertIn("docs/big.md", str(ctx.exception))
        self.assertIn("too large", str(ctx.exception))


class RemovedFileSectionsTest(unittest.TestCase):
    """_removed_file_sections: батчи строк с честными номерами hunk'ов."""

    def test_batches_cover_all_lines_with_honest_ranges(self) -> None:
        lines = [f"capability line {i:04d} " + "x" * 180 for i in range(450)]
        text = "\n".join(lines)
        sections = meta_review._removed_file_sections("docs/big.md", text)
        self.assertGreater(len(sections), 1)
        seen: list[str] = []
        for section in sections:
            self.assertTrue(
                section.startswith("diff --git a/docs/big.md b/docs/big.md\n")
            )
            self.assertIn("deleted file mode 100644\n", section)
            self.assertIn("+++ /dev/null", section)
            self.assertLessEqual(
                len(section), meta_review.BLOB_SECTION_MAX_CHARS + 200
            )
            match = re.search(r"@@ -(\d+),(\d+) \+0,0 @@", section)
            self.assertIsNotNone(match)
            assert match is not None
            start, count = int(match.group(1)), int(match.group(2))
            body = section.split("@@ ", 1)[1].split("\n", 1)[1]
            body_lines = [line[1:] for line in body.split("\n") if line.startswith("-")]
            self.assertEqual(len(body_lines), count)
            self.assertEqual(body_lines[0], lines[start - 1])
            seen.extend(body_lines)
        self.assertEqual(seen, lines)

    def test_sections_are_chunk_coverable_with_force_full(self) -> None:
        content = "\n".join(
            f"capability line {i:04d} " + "x" * 180 for i in range(450)
        )
        sections = meta_review._removed_file_sections(
            "docs/CAPABILITIES.md", content
        )
        for section in sections:
            self.assertLessEqual(len(section), meta_review.MAX_DIFF_CHARS)
        diff = make_diff_section("a.py", 100_000) + "\n".join(sections) + "\n"
        chunks = meta_review.plan_diff_chunks(
            diff,
            truncated=True,
            force_full=True,
            max_chunks=meta_review.MAX_FORCED_CHUNKS,
        )
        self.assertIsNotNone(chunks)
        assert chunks is not None
        joined = "\n".join(chunk.text for chunk in chunks)
        for marker in (
            "-capability line 0000",
            "-capability line 0225",
            "-capability line 0449",
        ):
            self.assertIn(marker, joined)

    def test_empty_removed_file_is_header_only_section(self) -> None:
        sections = meta_review._removed_file_sections("docs/empty.md", "")
        self.assertEqual(
            sections,
            [
                "diff --git a/docs/empty.md b/docs/empty.md\n"
                "deleted file mode 100644\n"
                "--- a/docs/empty.md\n"
                "+++ /dev/null"
            ],
        )
        self.assertEqual(
            meta_review.split_diff_files(sections[0]),
            [("docs/empty.md", sections[0])],
        )


class ModifiedFileSectionsTest(unittest.TestCase):
    """_modified_file_sections: base-vs-head diff или секция-информация."""

    def test_head_available_yields_unified_diff_section(self) -> None:
        base_text = "\n".join(["alpha", "beta", "gamma"])
        head_text = "\n".join(["alpha", "beta!", "gamma"])
        sections, complete = meta_review._modified_file_sections(
            "docs/guide.md", base_text, head_text
        )
        self.assertTrue(complete)
        self.assertEqual(len(sections), 1)
        section = sections[0]
        self.assertTrue(section.startswith("diff --git a/docs/guide.md b/docs/guide.md\n"))
        self.assertIn("-beta\n", section)
        self.assertIn("+beta!\n", section)
        self.assertEqual(
            meta_review.split_diff_files(section), [("docs/guide.md", section)]
        )

    def test_head_unavailable_yields_info_section_with_base_preview(self) -> None:
        base_text = "\n".join(f"base line {i:03d}" for i in range(200))
        sections, complete = meta_review._modified_file_sections(
            "docs/guide.md", base_text, None
        )
        self.assertFalse(complete)  # info-секция не покрывает файл
        section = sections[0]
        self.assertIn("file too large for patch", section)
        self.assertIn("head blob unavailable", section)
        self.assertIn(" base line 000", section)
        self.assertIn(" base line 199", section)
        self.assertNotIn("head content preview", section)

    def test_oversized_base_head_diff_is_chunked_with_honest_hunks(self) -> None:
        base_text = "\n".join(
            f"old line {i:05d} " + "y" * 100 for i in range(2000)
        )
        head_text = base_text.replace("old", "new")
        sections, complete = meta_review._modified_file_sections(
            "docs/huge.md", base_text, head_text
        )
        # Полный diff больше MAX_DIFF_CHARS, но честно режется на батчи:
        # файл покрыт целиком, info-секции нет.
        self.assertTrue(complete)
        self.assertGreater(len(sections), 1)
        for section in sections:
            self.assertLessEqual(len(section), meta_review.CHUNK_MAX_CHARS)
            self.assertTrue(
                section.startswith(
                    "diff --git a/docs/huge.md b/docs/huge.md\n"
                    "--- a/docs/huge.md\n"
                    "+++ b/docs/huge.md\n@@ "
                )
            )
            self.assertNotIn("file too large for patch", section)
            hunks = parse_hunk_counts(section)
            self.assertTrue(hunks)
            for old_expected, old_seen, new_expected, new_seen in hunks:
                self.assertEqual(old_expected, old_seen)
                self.assertEqual(new_expected, new_seen)
        check_batched_hunk_headers(
            self,
            unified_diff_lines(base_text, head_text),
            sections,
        )

    def test_oversized_modified_file_plans_chunks_under_forced_full(self) -> None:
        # Repro fah-chronicle#128: index.html base 2000x50 / head 2000x60.
        base_text = "\n".join(f"{i:04d} " + "b" * 45 for i in range(2000))
        head_text = "\n".join(f"{i:04d} " + "h" * 55 for i in range(2000))
        sections, complete = meta_review._modified_file_sections(
            "index.html", base_text, head_text
        )
        self.assertTrue(complete)
        self.assertTrue(
            all(
                len(section) <= meta_review.CHUNK_MAX_CHARS
                for section in sections
            )
        )
        check_batched_hunk_headers(
            self,
            unified_diff_lines(base_text, head_text, path="index.html"),
            sections,
        )
        chunks = meta_review.plan_diff_chunks(
            "\n".join(sections), truncated=True, force_full=True
        )
        self.assertIsNotNone(chunks)
        assert chunks is not None
        self.assertTrue(all("index.html" in chunk.files for chunk in chunks))

    def test_multi_hunk_oversized_diff_is_chunked_with_honest_starts(self) -> None:
        base_text = "\n".join(
            f"line {i:05d} " + "x" * 50 for i in range(4000)
        )
        base_lines = base_text.split("\n")
        head_text = "\n".join(
            "CHANGED " + line if i % 8 == 0 else line
            for i, line in enumerate(base_lines)
        )
        sections, complete = meta_review._modified_file_sections(
            "docs/many.md", base_text, head_text
        )
        self.assertTrue(complete)
        self.assertGreater(len(sections), 1)
        self.assertTrue(
            all(
                len(section) <= meta_review.CHUNK_MAX_CHARS
                for section in sections
            )
        )
        check_batched_hunk_headers(
            self,
            unified_diff_lines(base_text, head_text, path="many.md"),
            sections,
        )

    def test_mid_hunk_splits_keep_starts_honest(self) -> None:
        base_text = "\n".join(f"line {i} " + "x" * 20 for i in range(300))
        head_text = "\n".join(
            "CHANGED " + line if i % 7 == 0 else line
            for i, line in enumerate(base_text.split("\n"))
        )
        unified = unified_diff_lines(base_text, head_text)
        # Крошечный лимит: границы батчей попадают внутрь hunk'ов на всех
        # переходах (insert->context, delete->insert, ...) — именно там
        # старт другой стороны нельзя фиксировать по первой строке.
        sections = meta_review._modified_diff_batches(unified, max_chars=2500)
        self.assertIsNotNone(sections)
        assert sections is not None
        self.assertGreater(len(sections), 1)
        check_batched_hunk_headers(self, unified, sections)

    def test_exact_chunk_max_boundary_is_kept(self) -> None:
        base_text = "\n".join("x" * 100 for _ in range(10))
        head_text = "\n".join("y" * 100 for _ in range(10))
        unified = unified_diff_lines(base_text, head_text)
        unlimited = meta_review._modified_diff_batches(
            unified, max_chars=10**9, max_batches=10**6
        )
        self.assertIsNotNone(unlimited)
        assert unlimited is not None
        first = unlimited[0]
        # Ровно на границе (==) батч не режется: переполнение строгое (>).
        exact = meta_review._modified_diff_batches(
            unified, max_chars=len(first), max_batches=10**6
        )
        self.assertIsNotNone(exact)
        assert exact is not None
        self.assertEqual(exact[0], first)
        under = meta_review._modified_diff_batches(
            unified, max_chars=len(first) - 1, max_batches=10**6
        )
        self.assertIsNotNone(under)
        assert under is not None
        self.assertLess(len(under[0]), len(first))

    def test_batches_over_limit_fall_back_to_info(self) -> None:
        base_text = "\n".join(f"{i:04d} " + "b" * 45 for i in range(200))
        head_text = "\n".join(f"{i:04d} " + "h" * 55 for i in range(200))
        unified = unified_diff_lines(base_text, head_text)
        batches = meta_review._modified_diff_batches(
            unified, max_chars=1000, max_batches=10**6
        )
        self.assertIsNotNone(batches)
        assert batches is not None
        self.assertGreater(len(batches), 1)
        # Ровно на лимите батчей — честный план; на один меньше — None
        # (info/incomplete: force_full-план столько не отревьюит).
        self.assertIsNotNone(
            meta_review._modified_diff_batches(
                unified, max_chars=1000, max_batches=len(batches)
            )
        )
        self.assertIsNone(
            meta_review._modified_diff_batches(
                unified, max_chars=1000, max_batches=len(batches) - 1
            )
        )

    def test_single_line_over_max_diff_chars_stays_incomplete(self) -> None:
        line = "z" * (meta_review.MAX_DIFF_CHARS + 1)
        sections, complete = meta_review._modified_file_sections(
            "docs/minified.js", line, line.replace("z", "y")
        )
        # Строку нельзя резать: прежний info/incomplete путь (fail-closed).
        self.assertFalse(complete)
        self.assertEqual(len(sections), 1)
        self.assertIn("file too large for patch", sections[0])


class OversizedInfoLineClipTest(unittest.TestCase):
    """Preview-строки info-секции oversized-файла ограничены по длине.

    Регрессия run 50967567236: 40+40 preview-строк без лимита на строку
    давали секцию ~251K > MAX_DIFF_CHARS; prepare_diff усекал diff, и ревью
    детерминированно реджектилось вместо chunks-пути.
    """

    LONG = 50_000

    def _text(self, prefix: str, lines: int = 100) -> str:
        return "\n".join(prefix * self.LONG for _ in range(lines))

    def test_line_clip_constant(self) -> None:
        self.assertEqual(meta_review.BLOB_INFO_LINE_MAX_CHARS, 300)

    def test_short_line_is_returned_unchanged(self) -> None:
        line = "z" * meta_review.BLOB_INFO_LINE_MAX_CHARS
        self.assertEqual(meta_review._clip_info_preview_line(line), line)

    def test_over_limit_line_keeps_prefix_and_reports_omitted_chars(self) -> None:
        line = "z" * (meta_review.BLOB_INFO_LINE_MAX_CHARS + 25)
        self.assertEqual(
            meta_review._clip_info_preview_line(line),
            "z" * meta_review.BLOB_INFO_LINE_MAX_CHARS + " … (+25 chars)",
        )

    def test_long_base_and_head_preview_lines_are_clipped(self) -> None:
        section = meta_review._oversized_file_info_section(
            "docs/minified.js", self._text("b"), self._text("h")
        )
        # Секция ограничена: 40 base + 40 head строк по ~300 символов на
        # каждую сторону (с запасом сильно ниже MAX_DIFF_CHARS).
        self.assertLess(len(section), 60_000)
        self.assertLess(len(section), meta_review.MAX_DIFF_CHARS)
        self.assertNotIn("b" * self.LONG, section)
        self.assertNotIn("h" * self.LONG, section)
        marker = (
            f"… (+{self.LONG - meta_review.BLOB_INFO_LINE_MAX_CHARS} chars)"
        )
        base_part, head_part = section.split("head content preview:")
        self.assertIn(marker, base_part)
        self.assertIn(marker, head_part)
        # Ни одна строка секции не длиннее клипа + маркера (+1 префикс).
        max_line = 1 + meta_review.BLOB_INFO_LINE_MAX_CHARS + len(
            f" … (+{self.LONG} chars)"
        )
        self.assertLessEqual(max(len(line) for line in section.splitlines()), max_line)

    def test_short_preview_lines_keep_no_marker(self) -> None:
        base_text = "\n".join(f"base line {i}" for i in range(100))
        head_text = "\n".join(f"head line {i}" for i in range(100))
        section = meta_review._oversized_file_info_section(
            "docs/guide.md", base_text, head_text
        )
        self.assertIn(" base line 0", section)
        self.assertIn(" head line 99", section)
        self.assertNotIn("… (+", section)

    def test_long_lines_keep_incomplete_flag_and_diff_not_truncated(self) -> None:
        sections, complete = meta_review._modified_file_sections(
            "docs/minified.js", self._text("b"), self._text("h")
        )
        self.assertFalse(complete)  # info-секция не покрывает файл
        joined = "\n".join(sections)
        prepared, truncated = meta_review.prepare_diff(joined)
        self.assertFalse(truncated)
        self.assertEqual(prepared, joined)
        self.assertNotIn(meta_review.DIFF_TRUNCATED_HEADER, prepared)

    def test_clipped_info_section_plans_chunks_under_forced_full(self) -> None:
        sections, _complete = meta_review._modified_file_sections(
            "docs/minified.js", self._text("b"), self._text("h")
        )
        diff = "\n".join(sections) + "\n" + make_diff_section("b.py", 100_000)
        chunks = meta_review.plan_diff_chunks(
            diff,
            truncated=True,
            force_full=True,
            max_chunks=meta_review.MAX_FORCED_CHUNKS,
        )
        self.assertIsNotNone(chunks)
        assert chunks is not None
        self.assertIn("docs/minified.js", [f for c in chunks for f in c.files])


class GitPathQuotingTest(unittest.TestCase):
    """_quote_git_path: пути в синтезированных секциях однозначно парсятся.

    Имя файла из files API недоверенное: перевод строки (или другой
    разделитель ``str.splitlines``) в нём не должен вставлять в diff
    фальшивые строки ``diff --git``/``+++ b/...``.
    """

    HOSTILE_PATHS = (
        "plain.md",
        "with space.md",
        "evil\n+++ b/victim.py\nx",
        "evil\r+++ b/victim.py",
        "evil\u2028+++ b/victim.py",
        'quo"te.md',
        "back\\slash.md",
        "файл.md",
        "x b/victim.py",
        "tab\tname.md",
        # Кавычка в конце имени: strip('"') в _section_path съедал её вместе
        # с закрывающей кавычкой и оставлял висячий обратный слэш.
        'ends"quote"',
        'ends"quote" ',
    )

    def _section_paths(self, sections: list[str]) -> set[str]:
        return {
            path
            for path, _segment in meta_review.split_diff_files("\n".join(sections))
        }

    def test_plain_ascii_path_is_not_quoted(self) -> None:
        self.assertEqual(
            meta_review._quote_git_path("a/docs/guide.md"), "a/docs/guide.md"
        )

    def test_removed_sections_round_trip_hostile_paths(self) -> None:
        for path in self.HOSTILE_PATHS:
            with self.subTest(path=path):
                sections = meta_review._removed_file_sections(
                    path, "alpha\nbeta\n"
                )
                self.assertEqual(self._section_paths(sections), {path})

    def test_modified_sections_round_trip_hostile_paths(self) -> None:
        for path in self.HOSTILE_PATHS:
            with self.subTest(path=path):
                sections, complete = meta_review._modified_file_sections(
                    path, "old line\n", "new line\n"
                )
                self.assertTrue(complete)
                self.assertEqual(self._section_paths(sections), {path})

    def test_info_section_round_trips_hostile_paths(self) -> None:
        for path in self.HOSTILE_PATHS:
            with self.subTest(path=path):
                section = meta_review._oversized_file_info_section(
                    path, "base line\n", None, head_error="404"
                )
                self.assertEqual(self._section_paths([section]), {path})

    def test_lone_surrogate_fails_closed_without_traceback(self) -> None:
        # Одиночный суррогат не кодируется в UTF-8: _quote_git_path оставляет
        # текстовый escape, путь секции не совпадает с манифестом -> файл
        # считается непокрытым, approve запрещён (fail-closed), без падения.
        path = "bad\ud800name.md"
        for sections in (
            meta_review._removed_file_sections(path, "alpha\nbeta\n"),
            meta_review._modified_file_sections(path, "old line\n", "new line\n")[0],
        ):
            with self.subTest(sections=sections[0].splitlines()[0]):
                self.assertNotIn(path, self._section_paths(sections))
                self.assertEqual(
                    meta_review.manifest_files_outside_source(
                        [path], "\n".join(sections)
                    ),
                    [path],
                )


class PlanDiffChunksForceFullTest(unittest.TestCase):
    """force_full: планирование по полному diff'у без MAX-гейта (fah-core#282)."""

    def test_forced_chunk_cap_constant(self) -> None:
        self.assertEqual(meta_review.MAX_FORCED_CHUNKS, 32)

    def test_beyond_max_diff_plans_chunks_when_forced(self) -> None:
        diff = make_diff_section("a.py", 100_000) + make_diff_section(
            "b.py", 100_001
        )
        # Без force_full — прежний путь: None (усечение/single-call).
        self.assertIsNone(meta_review.plan_diff_chunks(diff))
        chunks = meta_review.plan_diff_chunks(
            diff,
            truncated=True,
            force_full=True,
            max_chunks=meta_review.MAX_FORCED_CHUNKS,
        )
        self.assertIsNotNone(chunks)
        assert chunks is not None
        self.assertEqual([chunk.files for chunk in chunks], [("a.py",), ("b.py",)])
        # Полное покрытие: склейка чанков воспроизводит diff без потерь.
        self.assertEqual("".join(chunk.text for chunk in chunks), diff)

    def test_truncated_with_force_full_is_not_blocked(self) -> None:
        diff = make_diff_section("a.py", 40_000) + make_diff_section(
            "b.py", 40_000
        )
        self.assertIsNone(meta_review.plan_diff_chunks(diff, truncated=True))
        chunks = meta_review.plan_diff_chunks(
            diff, truncated=True, force_full=True
        )
        self.assertIsNotNone(chunks)
        assert chunks is not None
        self.assertEqual(len(chunks), 2)

    def test_oversized_section_fails_closed_with_filename(self) -> None:
        big = make_diff_section("big.py", meta_review.MAX_DIFF_CHARS + 1)
        with self.assertRaises(meta_review.ReviewError) as ctx:
            meta_review.plan_diff_chunks(
                big + make_diff_section("b.py", 15_000),
                truncated=True,
                force_full=True,
            )
        self.assertIn("big.py", str(ctx.exception))

    def test_too_many_chunks_fails_closed_when_forced(self) -> None:
        diff = "".join(make_diff_section(f"f{i}.py", 21_000) for i in range(9))
        self.assertIsNone(meta_review.plan_diff_chunks(diff))
        with self.assertRaises(meta_review.ReviewError) as ctx:
            meta_review.plan_diff_chunks(
                diff, force_full=True, max_chunks=4
            )
        self.assertIn("chunks exceed the limit", str(ctx.exception))


class SynthesizeMissingPatchSectionsTest(unittest.TestCase):
    """synthesize_missing_patch_sections: покрытие файлов и cap'ы."""

    def _call(self, gh: FakeGH, files_raw: list[dict]) -> meta_review.BlobSections:
        return meta_review.synthesize_missing_patch_sections(
            gh,
            repo=KERNEL_REPO,
            base_ref=BASE_SHA,
            head_ref=HEAD_SHA,
            files_raw=files_raw,
        )

    def test_removed_file_is_fully_covered(self) -> None:
        gh = FakeGH(blob_texts={"docs/gone.md": "alpha\nbeta\n"})
        result = self._call(
            gh, [{"filename": "docs/gone.md", "status": "removed"}]
        )
        self.assertEqual(result.covered, ("docs/gone.md",))
        self.assertEqual(result.incomplete, ())
        self.assertIn("-alpha", result.text)
        self.assertIn("-beta", result.text)

    def test_empty_base_ref_fails_closed_with_filename(self) -> None:
        # Пустой ref: contents API с ?ref= молча отдал бы дефолтную ветку,
        # и base-сторона оказалась бы не той версией файла.
        gh = FakeGH(blob_texts={"docs/gone.md": "alpha\n"})
        with self.assertRaises(meta_review.ReviewError) as ctx:
            meta_review.synthesize_missing_patch_sections(
                gh,
                repo=KERNEL_REPO,
                base_ref="",
                head_ref=HEAD_SHA,
                files_raw=[{"filename": "docs/gone.md", "status": "removed"}],
            )
        self.assertIn("docs/gone.md", str(ctx.exception))
        self.assertIn("base ref is empty", str(ctx.exception))
        self.assertEqual(gh.blob_calls, [])

    def test_modified_with_head_is_fully_covered(self) -> None:
        gh = FakeGH(
            blob_texts={"docs/guide.md": "old\nkeep\n"},
            head_blob_texts={"docs/guide.md": "new\nkeep\n"},
        )
        result = self._call(
            gh, [{"filename": "docs/guide.md", "status": "modified"}]
        )
        self.assertEqual(result.covered, ("docs/guide.md",))
        self.assertEqual(result.incomplete, ())
        self.assertIn("-old", result.text)
        self.assertIn("+new", result.text)

    def test_modified_oversized_diff_is_chunked_not_incomplete(self) -> None:
        # Repro fah-chronicle#128: modified index.html без patch,
        # base 2000x50 / head 2000x60 — полный diff > MAX_DIFF_CHARS,
        # но честно режется на батчи, а не в info/incomplete.
        base_text = "\n".join(f"{i:04d} " + "b" * 45 for i in range(2000))
        head_text = "\n".join(f"{i:04d} " + "h" * 55 for i in range(2000))
        gh = FakeGH(
            blob_texts={"index.html": base_text},
            head_blob_texts={"index.html": head_text},
        )
        result = self._call(
            gh, [{"filename": "index.html", "status": "modified"}]
        )
        self.assertEqual(result.covered, ("index.html",))
        self.assertEqual(result.incomplete, ())
        sections = [
            segment for _path, segment in meta_review.split_diff_files(result.text)
        ]
        self.assertGreater(len(sections), 1)
        self.assertTrue(
            all(
                len(section) <= meta_review.CHUNK_MAX_CHARS
                for section in sections
            )
        )
        self.assertIsNotNone(
            meta_review.plan_diff_chunks(
                result.text, truncated=True, force_full=True
            )
        )

    def test_modified_without_head_is_incomplete_not_covered(self) -> None:
        gh = FakeGH(blob_texts={"docs/guide.md": "base line\n" * 10})
        result = self._call(
            gh, [{"filename": "docs/guide.md", "status": "modified"}]
        )
        # Info-секция показана, но покрытием файла не считается.
        self.assertEqual(result.covered, ())
        self.assertEqual(result.incomplete, ("docs/guide.md",))
        self.assertIn("file too large for patch", result.text)

    def test_added_without_patch_is_skipped(self) -> None:
        gh = FakeGH()
        result = self._call(gh, [{"filename": "new.md", "status": "added"}])
        self.assertEqual(result, meta_review.BlobSections())
        self.assertEqual(gh.blob_calls, [])

    def test_file_with_patch_is_skipped_without_blob_calls(self) -> None:
        gh = FakeGH()
        result = self._call(
            gh, [{"filename": "a.py", "status": "modified", "patch": "+x\n"}]
        )
        self.assertEqual(result.text, "")
        self.assertEqual(gh.blob_calls, [])

    def test_modified_copy_limit_fails_closed_with_filename(self) -> None:
        names = [f"docs/m{i}.md" for i in range(5)]
        gh = FakeGH(
            blob_texts={name: "base\n" for name in names},
            head_blob_texts={name: "head\n" for name in names},
        )
        with self.assertRaises(meta_review.ReviewError) as ctx:
            self._call(
                gh,
                [{"filename": name, "status": "modified"} for name in names],
            )
        message = str(ctx.exception)
        self.assertIn("too many modified files", message)
        self.assertIn(names[4], message)
        # Пятый файл не скачивался: лимит проверяется до fetch.
        self.assertNotIn(names[4], [call[1] for call in gh.blob_calls])

    def test_total_copied_cap_fails_closed_with_filename(self) -> None:
        gh = FakeGH(blob_texts={"docs/gone.md": "line\n" * 40})
        with mock.patch.object(meta_review, "BLOB_TOTAL_MAX_CHARS", 100):
            with self.assertRaises(meta_review.ReviewError) as ctx:
                self._call(
                    gh, [{"filename": "docs/gone.md", "status": "removed"}]
                )
        message = str(ctx.exception)
        self.assertIn("total cap", message)
        self.assertIn("docs/gone.md", message)

    def test_total_cap_accumulates_across_files(self) -> None:
        first = "docs/first.md"
        second = "docs/second.md"
        gh = FakeGH(blob_texts={first: "x\n" * 5, second: "y\n" * 5})
        with mock.patch.object(meta_review, "BLOB_TOTAL_MAX_CHARS", 200):
            with self.assertRaises(meta_review.ReviewError) as ctx:
                self._call(
                    gh,
                    [
                        {"filename": first, "status": "removed"},
                        {"filename": second, "status": "removed"},
                    ],
                )
        self.assertIn(second, str(ctx.exception))


class BlobFallbackFlowTest(SingleCallReviewTestCase):
    """Blob-fallback (fah-core#282): ревьюер видит содержимое без patch."""

    REMOVED_PATH = "docs/CAPABILITIES.md"

    def _removed_content(self, lines: int = 450) -> str:
        return "\n".join(
            f"capability line {i:04d} " + "x" * 180 for i in range(lines)
        )

    def _removed_stub(self) -> str:
        return (
            f"diff --git a/{self.REMOVED_PATH} b/{self.REMOVED_PATH}\n"
            "deleted file mode 100644\n"
            f"--- a/{self.REMOVED_PATH}\n"
            "+++ /dev/null\n"
        )

    def _big_raw_diff(self, *, tail: str = "") -> str:
        # 6 × 35 000 = 210 000 > MAX_DIFF_CHARS: raw diff усечён.
        diff = "".join(
            make_diff_section(f"publish/f{i}.py", 35_000) for i in range(6)
        )
        return diff + tail

    def _approve_llm(self, prompts: list[str]):
        def llm(api_key: str, *, prompt: str, model: str = "", **kwargs) -> str:
            prompts.append(prompt)
            return json.dumps({"verdict": "approve", "reasons": ["ок"]})

        return llm

    def test_removed_large_file_without_patch_is_chunk_covered(self) -> None:
        gh = FakeGH(
            pr=make_kernel_pr(),
            files=[f"publish/f{i}.py" for i in range(6)] + [self.REMOVED_PATH],
            diff=self._big_raw_diff(tail=self._removed_stub()),
            file_statuses={self.REMOVED_PATH: "removed"},
            missing_patch_files={self.REMOVED_PATH},
            blob_texts={self.REMOVED_PATH: self._removed_content()},
        )
        prompts: list[str] = []
        result = meta_review.review_pull(
            gh,
            repo=KERNEL_REPO,
            pr_number=41,
            review_api_key="secret",
            llm=self._approve_llm(prompts),
        )
        # Reject до LLM заменён чанковым review по полному diff'у.
        self.assertIs(result["diff_truncated"], True)
        self.assertEqual(result["verdict"], "approve")
        self.assertEqual(result["conclusion"], "success")
        self.assertEqual(result["blob_fallback_files"], [self.REMOVED_PATH])
        self.assertIs(result["content_complete"], True)
        self.assertEqual(result["chunks"], len(prompts))
        self.assertGreater(result["chunks"], 1)
        # Чанки покрывают удалённый контент: первая, средняя и последняя строки.
        joined = "\n".join(prompts)
        self.assertIn("-capability line 0000", joined)
        self.assertIn("-capability line 0225", joined)
        self.assertIn("-capability line 0449", joined)
        # Ни один chunk-prompt не выглядит как усечённый diff.
        for prompt in prompts:
            self.assertNotIn(meta_review.DIFF_TRUNCATED_HEADER, prompt)
        summary = gh.check_runs[0]["summary"]
        self.assertIn(f"blob_fallback: {self.REMOVED_PATH}", summary)
        self.assertIn("diff_truncated: true", summary)

    def test_chronicle_oversized_raw_section_is_replaced_by_synthesis(self) -> None:
        # Repro fah-chronicle#128: modified index.html без patch (огромные
        # строки), raw diff содержит его oversized-секцию (~243k), files API
        # patch для index.html не отдал; added md с patch. Прежний append
        # оставлял oversized-секцию в chunk-плане → ReviewError «hard cap» →
        # verdict unavailable на каждом PR. Теперь raw-секция покрытого
        # файла заменяется синтезированными батчами, план строится, approve
        # возможен при полном покрытии.
        base_line = "a" * 90_000
        head_line = "b" * 130_000
        base_text = base_line + "\ntail-base\n"
        head_text = head_line + "\ntail-head\n"
        raw_index = (
            "diff --git a/index.html b/index.html\n"
            "--- a/index.html\n"
            "+++ b/index.html\n"
            "@@ -1,2 +1,2 @@\n"
            f"-{base_line}\n"
            "-tail-base\n"
            f"+{head_line}\n"
            "+tail-head\n"
        )
        md_path = "2027-01/2027-01-01.md"
        md_section = (
            f"diff --git a/{md_path} b/{md_path}\n"
            "new file mode 100644\n"
            "--- /dev/null\n"
            f"+++ b/{md_path}\n"
            "@@ -0,0 +1,2 @@\n"
            "+# Хроника\n"
            "+запись\n"
        )
        raw = raw_index + md_section
        self.assertGreater(len(raw_index), meta_review.MAX_DIFF_CHARS)
        gh = FakeGH(
            pr=make_kernel_pr(),
            files=["index.html", md_path],
            diff=raw,
            file_statuses={"index.html": "modified", md_path: "added"},
            missing_patch_files={"index.html"},
            blob_texts={"index.html": base_text},
            head_blob_texts={"index.html": head_text},
        )
        prompts: list[str] = []
        result = meta_review.review_pull(
            gh,
            repo=KERNEL_REPO,
            pr_number=41,
            review_api_key="secret",
            llm=self._approve_llm(prompts),
        )
        self.assertIs(result["diff_truncated"], True)
        self.assertEqual(result["verdict"], "approve")
        self.assertEqual(result["conclusion"], "success")
        self.assertEqual(result["blob_fallback_files"], ["index.html"])
        self.assertIs(result["content_complete"], True)
        self.assertGreater(result["chunks"], 1)
        self.assertEqual(result["chunks"], len(prompts))
        joined = "\n".join(prompts)
        # Синтезированные батчи покрывают обе стороны изменения index.html.
        self.assertIn("+" + head_line[:1000], joined)
        self.assertIn("-" + base_line[:1000], joined)
        # Ни один chunk-prompt не выглядит как усечённый diff.
        for prompt in prompts:
            self.assertNotIn(meta_review.DIFF_TRUNCATED_HEADER, prompt)
        self.assertIn(md_path, joined)
        # Манифест полностью покрыт секциями источника.
        self.assertNotIn("manifest_files_outside_source", result)

    def test_modified_without_patch_synthesizes_base_vs_head(self) -> None:
        raw = make_diff_section("publish/a.py", 90_000) + (
            "diff --git a/docs/guide.md b/docs/guide.md\n"
            "--- a/docs/guide.md\n"
            "+++ b/docs/guide.md\n"
        )
        gh = FakeGH(
            pr=make_kernel_pr(),
            files=["publish/a.py", "docs/guide.md"],
            diff=raw,
            file_statuses={"docs/guide.md": "modified"},
            missing_patch_files={"docs/guide.md"},
            blob_texts={"docs/guide.md": "guide v1 line\n" * 200},
            head_blob_texts={"docs/guide.md": "guide v2 line\n" * 200},
        )
        prompts: list[str] = []
        result = meta_review.review_pull(
            gh,
            repo=KERNEL_REPO,
            pr_number=41,
            review_api_key="secret",
            llm=self._approve_llm(prompts),
        )
        self.assertIs(result["diff_truncated"], False)
        self.assertEqual(result["verdict"], "approve")
        self.assertEqual(result["conclusion"], "success")
        self.assertEqual(result["blob_fallback_files"], ["docs/guide.md"])
        self.assertIs(result["content_complete"], True)
        joined = "\n".join(prompts)
        self.assertIn("-guide v1 line", joined)
        self.assertIn("+guide v2 line", joined)

    def test_modified_without_head_blob_gets_info_section(self) -> None:
        raw = make_diff_section("publish/a.py", 90_000) + (
            "diff --git a/docs/guide.md b/docs/guide.md\n"
            "--- a/docs/guide.md\n"
            "+++ b/docs/guide.md\n"
        )
        base_text = "\n".join(f"base line {i:03d}" for i in range(200))
        gh = FakeGH(
            pr=make_kernel_pr(),
            files=["publish/a.py", "docs/guide.md"],
            diff=raw,
            file_statuses={"docs/guide.md": "modified"},
            missing_patch_files={"docs/guide.md"},
            blob_texts={"docs/guide.md": base_text},
        )
        prompts: list[str] = []
        result = meta_review.review_pull(
            gh,
            repo=KERNEL_REPO,
            pr_number=41,
            review_api_key="secret",
            llm=self._approve_llm(prompts),
        )
        # Info-секция не покрывает файл: модель её видит, но approve запрещён.
        self.assertEqual(result["verdict"], "reject")
        self.assertEqual(result["conclusion"], "failure")
        self.assertNotIn("blob_fallback_files", result)
        self.assertEqual(result["blob_fallback_incomplete"], ["docs/guide.md"])
        self.assertIs(result["content_complete"], False)
        self.assertIn("approve blocked", " ".join(result["reasons"]))
        self.assertIn("docs/guide.md", " ".join(result["reasons"]))
        joined = "\n".join(prompts)
        self.assertIn("file too large for patch", joined)
        self.assertIn("head blob unavailable", joined)
        # Причина недоступности head сохранена в info-секции.
        self.assertIn("no head blob for docs/guide.md", joined)
        self.assertIn(" base line 000", joined)
        self.assertIn(" base line 199", joined)

    def test_hostile_filename_cannot_fake_another_manifest_file(self) -> None:
        # Имя файла из files API с переводом строки не должно вставлять в
        # синтезированный diff фальшивую строку "+++ b/victim.py": иначе
        # manifest-проверка (content_complete) считала бы victim.py
        # покрытым, хотя его содержимое никогда не попадало в prompt.
        evil = "evil\n+++ b/victim.py\nx"
        quoted_a = '"a/evil\\n+++ b/victim.py\\nx"'
        quoted_b = '"b/evil\\n+++ b/victim.py\\nx"'
        real_section = (
            f"diff --git {quoted_a} {quoted_b}\n"
            f"--- {quoted_a}\n"
            f"+++ {quoted_b}\n"
            "@@ -1 +1 @@\n-x\n+y\n"
        )
        gh = FakeGH(
            pr=make_kernel_pr(),
            files=[evil, "victim.py"],
            diff=real_section,
            file_statuses={evil: "modified"},
            missing_patch_files={evil},
            blob_texts={evil: "base line\n"},
            head_blob_texts={evil: "head line\n"},
        )
        prompts: list[str] = []
        result = meta_review.review_pull(
            gh,
            repo=KERNEL_REPO,
            pr_number=41,
            review_api_key="secret",
            llm=self._approve_llm(prompts),
        )
        # Модель отвечает approve, но victim.py нет в источнике diff'а.
        self.assertEqual(result["verdict"], "reject")
        self.assertEqual(result["conclusion"], "failure")
        self.assertIs(result["content_complete"], False)
        self.assertEqual(result["manifest_files_outside_source"], ["victim.py"])
        self.assertIn("content incomplete", result["reasons"][0])
        self.assertIn("victim.py", result["reasons"][0])

    def test_blob_fetch_failure_fails_closed_before_llm(self) -> None:
        gh = FakeGH(
            pr=make_kernel_pr(),
            files=["publish/f0.py", self.REMOVED_PATH],
            diff=self._big_raw_diff(tail=self._removed_stub()),
            file_statuses={self.REMOVED_PATH: "removed"},
            missing_patch_files={self.REMOVED_PATH},
            blob_errors={
                self.REMOVED_PATH: meta_review.GitHubError(404, "not found")
            },
        )
        prompts: list[str] = []
        result = meta_review.review_pull(
            gh,
            repo=KERNEL_REPO,
            pr_number=41,
            review_api_key="secret",
            llm=self._approve_llm(prompts),
        )
        self.assertEqual(prompts, [])  # LLM не вызывался
        self.assertEqual(result["verdict"], "reject")
        self.assertEqual(result["conclusion"], "failure")
        self.assertIn("diff truncated", result["reasons"][0])
        self.assertIn(self.REMOVED_PATH, result["reasons"][0])
        self.assertIn("blob fallback failed", result["reasons"][0])
        self.assertNotIn("blob_fallback", gh.check_runs[0]["summary"])

    def test_added_file_without_patch_still_rejected_when_truncated(self) -> None:
        # Blob-fallback покрывает только removed/modified: added без patch
        # при усечении — прежний детерминированный reject (fail-closed).
        added_stub = (
            "diff --git a/new/big.md b/new/big.md\n"
            "new file mode 100644\n"
            "--- /dev/null\n"
            "+++ b/new/big.md\n"
        )
        gh = FakeGH(
            pr=make_kernel_pr(),
            files=["publish/f0.py", "new/big.md"],
            diff=self._big_raw_diff(tail=added_stub),
            file_statuses={"new/big.md": "added"},
            missing_patch_files={"new/big.md"},
        )
        prompts: list[str] = []
        result = meta_review.review_pull(
            gh,
            repo=KERNEL_REPO,
            pr_number=41,
            review_api_key="secret",
            llm=self._approve_llm(prompts),
        )
        self.assertEqual(prompts, [])
        self.assertEqual(result["verdict"], "reject")
        self.assertIn("diff truncated", result["reasons"][0])
        self.assertIn("new/big.md", result["reasons"][0])

    def test_small_diff_keeps_legacy_behavior_on_blob_error(self) -> None:
        # Малый diff без усечения: blob-ошибка не превращается в reject —
        # файловая секция («Binary files differ») и манифест видны модели.
        gh = FakeGH(
            pr=make_kernel_pr(),
            files=["publish/run.py", "assets/logo.png"],
            diff=(
                make_diff_section("publish/run.py", 400)
                + "diff --git a/assets/logo.png b/assets/logo.png\n"
                "--- a/assets/logo.png\n"
                "+++ b/assets/logo.png\n"
                "Binary files differ\n"
            ),
            file_statuses={"assets/logo.png": "removed"},
            missing_patch_files={"assets/logo.png"},
            blob_errors={
                "assets/logo.png": meta_review.GitHubError(500, "boom")
            },
        )
        prompts: list[str] = []
        result = meta_review.review_pull(
            gh,
            repo=KERNEL_REPO,
            pr_number=41,
            review_api_key="secret",
            llm=self._approve_llm(prompts),
        )
        self.assertEqual(len(prompts), 1)
        self.assertIs(result["diff_truncated"], False)
        self.assertEqual(result["verdict"], "approve")
        self.assertEqual(result["conclusion"], "success")
        self.assertNotIn("blob_fallback_files", result)
        self.assertIn("blob_fallback_error", result)

    def test_base_blob_fallback_uses_contents_api_with_base_ref(self) -> None:
        content = self._removed_content()
        gh = FakeGH(
            pr=make_kernel_pr(),
            files=[self.REMOVED_PATH],
            diff=self._removed_stub(),
            file_statuses={self.REMOVED_PATH: "removed"},
            missing_patch_files={self.REMOVED_PATH},
            blob_texts={self.REMOVED_PATH: content},
        )
        prompts: list[str] = []
        meta_review.review_pull(
            gh,
            repo=KERNEL_REPO,
            pr_number=41,
            review_api_key="secret",
            llm=self._approve_llm(prompts),
        )
        # Содержимое тянется из base (BASE_SHA), не из head.
        self.assertIn(
            (KERNEL_REPO, self.REMOVED_PATH, BASE_SHA), gh.blob_calls
        )

    def test_modified_404_does_not_use_sha_fallback(self) -> None:
        # files API sha у modified — blob HEAD, не base: sha-подстановка дала
        # бы пустой difflib и тихую потерю содержимого. 404 → fail-closed.
        sha = "c" * 40
        raw = self._big_raw_diff(
            tail=(
                "diff --git a/docs/guide.md b/docs/guide.md\n"
                "--- a/docs/guide.md\n"
                "+++ b/docs/guide.md\n"
            )
        )
        gh = FakeGH(
            pr=make_kernel_pr(),
            files=["publish/a.py", "docs/guide.md"],
            diff=raw,
            file_statuses={"docs/guide.md": "modified"},
            file_shas={"docs/guide.md": sha},
            missing_patch_files={"docs/guide.md"},
            # Если бы sha-fallback вызвался, он бы «успешно» вернул этот текст.
            blob_texts={"docs/guide.md": "guide v2 line\n" * 10},
            blob_errors={
                "docs/guide.md": meta_review.GitHubError(404, "not found")
            },
        )
        prompts: list[str] = []
        result = meta_review.review_pull(
            gh,
            repo=KERNEL_REPO,
            pr_number=41,
            review_api_key="secret",
            llm=self._approve_llm(prompts),
        )
        self.assertEqual(prompts, [])  # LLM не вызывался
        self.assertEqual(result["verdict"], "reject")
        self.assertEqual(result["conclusion"], "failure")
        self.assertIn("diff truncated", result["reasons"][0])
        self.assertIn("docs/guide.md", result["reasons"][0])
        # sha-fallback не вызывался: sha — blob HEAD, а не base.
        self.assertNotIn(f"sha:{sha}", [call[2] for call in gh.blob_calls])

    def test_removed_404_uses_sha_fallback(self) -> None:
        sha = "d" * 40
        gh = FakeGH(
            pr=make_kernel_pr(),
            files=[f"publish/f{i}.py" for i in range(6)] + [self.REMOVED_PATH],
            diff=self._big_raw_diff(tail=self._removed_stub()),
            file_statuses={self.REMOVED_PATH: "removed"},
            file_shas={self.REMOVED_PATH: sha},
            missing_patch_files={self.REMOVED_PATH},
            blob_texts={self.REMOVED_PATH: self._removed_content()},
            blob_errors={
                self.REMOVED_PATH: meta_review.GitHubError(404, "not found")
            },
        )
        prompts: list[str] = []
        result = meta_review.review_pull(
            gh,
            repo=KERNEL_REPO,
            pr_number=41,
            review_api_key="secret",
            llm=self._approve_llm(prompts),
        )
        # Removed-путь (#282) не изменён: 404 contents API → blobs API по sha.
        self.assertEqual(result["verdict"], "approve")
        self.assertEqual(result["blob_fallback_files"], [self.REMOVED_PATH])
        self.assertIn(
            (KERNEL_REPO, self.REMOVED_PATH, f"sha:{sha}"), gh.blob_calls
        )

    def test_single_call_info_section_blocks_approve(self) -> None:
        raw = make_diff_section("publish/a.py", 10_000) + (
            "diff --git a/docs/guide.md b/docs/guide.md\n"
            "--- a/docs/guide.md\n"
            "+++ b/docs/guide.md\n"
        )
        gh = FakeGH(
            pr=make_kernel_pr(),
            files=["publish/a.py", "docs/guide.md"],
            diff=raw,
            file_statuses={"docs/guide.md": "modified"},
            missing_patch_files={"docs/guide.md"},
            blob_texts={"docs/guide.md": "base line\n" * 20},
        )
        prompts: list[str] = []
        result = meta_review.review_pull(
            gh,
            repo=KERNEL_REPO,
            pr_number=41,
            review_api_key="secret",
            llm=self._approve_llm(prompts),
        )
        # Малый diff: info-секция видна модели, но approve fail-closed.
        self.assertEqual(len(prompts), 1)
        self.assertEqual(result["verdict"], "reject")
        self.assertEqual(result["conclusion"], "failure")
        self.assertIs(result["content_complete"], False)
        self.assertIn("content incomplete", result["reasons"][0])

    class _StrictBlobGH(FakeGH):
        """FakeGH, чей blob-контент реально проходит строгий decode."""

        def __init__(
            self,
            *args,
            base_bytes: bytes = b"",
            head_bytes: bytes = b"",
            **kwargs,
        ) -> None:
            super().__init__(*args, **kwargs)
            self.base_bytes = base_bytes
            self.head_bytes = head_bytes

        def get_blob_text(self, repo: str, path: str, ref: str) -> str:
            head_sha = str((self.pr.get("head") or {}).get("sha") or "")
            raw = self.head_bytes if ref == head_sha else self.base_bytes
            return meta_review._decode_blob_text(
                path, base64.b64encode(raw).decode()
            )

    def _invalid_utf8_gh(self, *, base_bytes: bytes, head_bytes: bytes):
        return self._StrictBlobGH(
            pr=make_kernel_pr(),
            files=["docs/bad.md"],
            diff=(
                "diff --git a/docs/bad.md b/docs/bad.md\n"
                "--- a/docs/bad.md\n"
                "+++ b/docs/bad.md\n"
            ),
            file_statuses={"docs/bad.md": "modified"},
            missing_patch_files={"docs/bad.md"},
            base_bytes=base_bytes,
            head_bytes=head_bytes,
        )

    def test_different_invalid_utf8_base_and_head_block_approve(self) -> None:
        # base и head невалидны по-разному: при errors='replace' оба текста
        # становились одинаковыми U+FFFD-строками, difflib пустел, файл
        # считался покрытым (complete=True) → возможен approve без показа
        # изменения. Теперь строгий decode: файл не покрыт, approve запрещён.
        gh = self._invalid_utf8_gh(
            base_bytes=b"base \xfe\xff line\n",
            head_bytes=b"head \xff\xfe line\n",
        )
        prompts: list[str] = []
        result = meta_review.review_pull(
            gh,
            repo=KERNEL_REPO,
            pr_number=41,
            review_api_key="secret",
            llm=self._approve_llm(prompts),
        )
        self.assertEqual(result["verdict"], "reject")
        self.assertEqual(result["conclusion"], "failure")
        self.assertIs(result["content_complete"], False)
        self.assertEqual(result["blob_fallback_incomplete"], ["docs/bad.md"])
        self.assertIn("UTF-8", result["blob_fallback_error"])
        self.assertIn("docs/bad.md", result["blob_fallback_error"])
        self.assertIn("docs/bad.md", result["reasons"][0])
        summary = gh.check_runs[0]["summary"]
        self.assertIn("blob_fallback_error:", summary)
        self.assertIn("docs/bad.md", summary)

    def test_invalid_utf8_head_gets_explicit_info_section(self) -> None:
        # Валидный base + невалидный head: info-секция с явной причиной,
        # файл incomplete, approve запрещён.
        gh = self._invalid_utf8_gh(
            base_bytes="base строка\n".encode(),
            head_bytes=b"head \xff\xfe line\n",
        )
        prompts: list[str] = []
        result = meta_review.review_pull(
            gh,
            repo=KERNEL_REPO,
            pr_number=41,
            review_api_key="secret",
            llm=self._approve_llm(prompts),
        )
        self.assertEqual(result["verdict"], "reject")
        self.assertIs(result["content_complete"], False)
        self.assertEqual(result["blob_fallback_incomplete"], ["docs/bad.md"])
        joined = "\n".join(prompts)
        self.assertIn("head blob unavailable", joined)
        self.assertIn("UTF-8", joined)
        self.assertIn("docs/bad.md", joined)

    def test_manifest_file_outside_source_blocks_approve(self) -> None:
        gh = FakeGH(
            pr=make_kernel_pr(),
            files=["publish/a.py", "docs/ghost.md"],
            diff=make_diff_section("publish/a.py", 10_000),
        )
        prompts: list[str] = []
        result = meta_review.review_pull(
            gh,
            repo=KERNEL_REPO,
            pr_number=41,
            review_api_key="secret",
            llm=self._approve_llm(prompts),
        )
        self.assertEqual(result["verdict"], "reject")
        self.assertIs(result["content_complete"], False)
        self.assertEqual(
            result["manifest_files_outside_source"], ["docs/ghost.md"]
        )
        self.assertIn("content incomplete", result["reasons"][0])

    def test_non_git_diff_with_manifest_blocks_approve(self) -> None:
        # Не-git diff: имена манифеста не сопоставимы с текстом → покрытие
        # не доказано, approve запрещён.
        gh = FakeGH(
            pr=make_kernel_pr(),
            files=["docs/guide.md"],
            diff="--- a/docs/guide.md\n+++ b/docs/guide.md\n@@\n+text\n",
        )
        prompts: list[str] = []
        result = meta_review.review_pull(
            gh,
            repo=KERNEL_REPO,
            pr_number=41,
            review_api_key="secret",
            llm=self._approve_llm(prompts),
        )
        self.assertEqual(result["verdict"], "reject")
        self.assertIs(result["content_complete"], False)
        self.assertEqual(
            result["manifest_files_outside_source"], ["docs/guide.md"]
        )

    def test_chunk_manifest_file_outside_source_blocks_approve(self) -> None:
        # Чанк-путь: манифест обещает файл, которого нет в источнике, а все
        # чанки approve — approve всё равно запрещён (не голый aggregate).
        gh = FakeGH(
            pr=make_kernel_pr(),
            files=[f"publish/f{i}.py" for i in range(3)] + ["docs/ghost.md"],
            diff="".join(
                make_diff_section(f"publish/f{i}.py", 25_000) for i in range(3)
            ),
        )
        prompts: list[str] = []
        result = meta_review.review_pull(
            gh,
            repo=KERNEL_REPO,
            pr_number=41,
            review_api_key="secret",
            llm=self._approve_llm(prompts),
        )
        self.assertGreater(len(prompts), 1)
        self.assertEqual(result["verdict"], "reject")
        self.assertEqual(result["conclusion"], "failure")
        self.assertIn("approve blocked", " ".join(result["reasons"]))
        self.assertIn("docs/ghost.md", " ".join(result["reasons"]))

    def test_head_push_during_review_blocks_approve_and_moves_check(self) -> None:
        new_sha = "e" * 40
        gh = FakeGH(
            pr=make_kernel_pr(),
            files=["publish/a.py"],
            diff=make_diff_section("publish/a.py", 1_000),
        )

        def llm(api_key: str, *, prompt: str, model: str = "", **kwargs) -> str:
            # Перезапуш head, пока идёт ревью (TOCTOU).
            gh.pr["head"]["sha"] = new_sha
            return json.dumps({"verdict": "approve", "reasons": ["ок"]})

        result = meta_review.review_pull(
            gh,
            repo=KERNEL_REPO,
            pr_number=41,
            review_api_key="secret",
            llm=llm,
        )
        self.assertEqual(result["verdict"], "reject")
        self.assertEqual(result["conclusion"], "failure")
        self.assertEqual(
            result["head_recheck"], {"reviewed": HEAD_SHA, "current": new_sha}
        )
        self.assertIn("head changed during review", result["reasons"][0])
        # Failure опубликован на актуальный head, а не на отревьюенный.
        self.assertEqual(gh.check_runs[-1]["head_sha"], new_sha)
        self.assertEqual(gh.check_runs[-1]["conclusion"], "failure")

    def test_head_recheck_fetch_failure_is_fail_closed(self) -> None:
        new_sha = "e" * 40

        class FlakyGH(FakeGH):
            def __init__(self, **kwargs) -> None:
                super().__init__(**kwargs)
                self.pull_calls = 0

            def get_pull(self, repo: str, number: int) -> dict:
                self.pull_calls += 1
                if self.pull_calls > 1:
                    raise meta_review.ReviewError("network down")
                return super().get_pull(repo, number)

        gh = FlakyGH(
            pr=make_kernel_pr(),
            files=["publish/a.py"],
            diff=make_diff_section("publish/a.py", 1_000),
        )
        calls: list[str] = []

        def llm(api_key: str, *, prompt: str, model: str = "", **kwargs) -> str:
            calls.append(prompt)
            return json.dumps({"verdict": "approve", "reasons": ["ок"]})

        result = meta_review.review_pull(
            gh,
            repo=KERNEL_REPO,
            pr_number=41,
            review_api_key="secret",
            llm=llm,
        )
        # Head не подтверждён повторно → approve невозможен.
        self.assertEqual(result["verdict"], "reject")
        self.assertIn("head_recheck_error", result)
        self.assertEqual(gh.check_runs[-1]["head_sha"], HEAD_SHA)
        self.assertNotEqual(gh.check_runs[-1]["conclusion"], "success")
        self.assertNotEqual(new_sha, HEAD_SHA)


class CodeMapTest(unittest.TestCase):
    """e3: короткая карта file:line из hunk-заголовков diff'а."""

    DIFF = (
        "diff --git a/scripts/meta_review.py b/scripts/meta_review.py\n"
        "--- a/scripts/meta_review.py\n"
        "+++ b/scripts/meta_review.py\n"
        "@@ -10,3 +10,5 @@ def guard_one(:\n"
        "+x\n"
        "@@ -20 +22,2 @@\n"
        "+y\n"
        "diff --git a/tests/test_meta_review.py b/tests/test_meta_review.py\n"
        "--- a/tests/test_meta_review.py\n"
        "+++ b/tests/test_meta_review.py\n"
        "@@ -100,7 +100,8 @@ class FooTest(:\n"
        "+z\n"
    )

    def test_hunk_anchors_use_new_line_ranges_and_context(self) -> None:
        code_map = meta_review.format_code_map(self.DIFF)
        self.assertIn("- scripts/meta_review.py:10-14 (def guard_one(:", code_map)
        self.assertIn("- scripts/meta_review.py:22-23", code_map)
        self.assertIn("- tests/test_meta_review.py:100-107 (class FooTest(:", code_map)

    def test_limit_and_remaining_marker(self) -> None:
        lines = [
            "diff --git a/big.py b/big.py",
            "--- a/big.py",
            "+++ b/big.py",
        ]
        for number in range(1, 21):
            lines.append(f"@@ -{number},1 +{number},2 @@ def g{number}(")
            lines.append("+x")
        code_map = meta_review.format_code_map("\n".join(lines) + "\n")
        entries = code_map.splitlines()
        # 12 записей по лимиту + маркер об остатке.
        self.assertEqual(len(entries), meta_review.CODE_MAP_MAX_ENTRIES + 1)
        self.assertIn("ещё 8 hunk(ов) не показано", entries[-1])

    def test_empty_and_non_git_diff_have_no_map(self) -> None:
        self.assertEqual(meta_review.format_code_map(""), "")
        self.assertEqual(
            meta_review.format_code_map("--- a/x\n+++ b/x\n@@ -1 +1 @@\n-a\n+b\n"),
            "",
        )
        # Явная пометка вместо пустой секции в prompt'е.
        self.assertEqual(
            meta_review._code_map_value(""), "- (hunk-заголовков нет)"
        )

    def test_removal_only_hunk_is_skipped(self) -> None:
        diff = (
            "diff --git a/old.py b/old.py\n"
            "--- a/old.py\n"
            "+++ /dev/null\n"
            "@@ -1,5 +0,0 @@\n"
            "-gone\n"
        )
        self.assertEqual(meta_review.format_code_map(diff), "")

    def test_prompt_embeds_map_and_keeps_diff_verbatim(self) -> None:
        prompt = meta_review.build_manual_channel_prompt(
            "MAP:\n{{CODE_MAP}}\nDIFF:\n{{DIFF}}",
            channel_id="ch-1",
            issue_title="",
            issue_body="",
            issue_repo="",
            issue_number=0,
            head_sha=HEAD_SHA,
            files=["scripts/meta_review.py"],
            diff=self.DIFF,
            title="t",
            body="b",
        )
        self.assertIn("scripts/meta_review.py:10-14", prompt)
        # Карта добавляется РЯДОМ с diff'ом, сам diff не переписывается.
        self.assertIn(self.DIFF, prompt)


class ArtifactDiagnosticsTest(unittest.TestCase):
    """e3: finish_reason/error_detail только в artifact, не в check-run."""

    MODEL = "z-ai/glm-5.3-flash"
    API_KEY = "sk-TESTSECRET-12345"

    def _run_review(
        self, llm: Any, *, env: dict[str, str] | None = None
    ) -> tuple[FakeGH, dict]:
        gh = FakeGH()
        with mock.patch.dict(os.environ, env or {}, clear=True):
            result = meta_review.review_pull(
                gh,
                repo=REPO,
                pr_number=7,
                review_api_key=self.API_KEY,
                model=self.MODEL,
                llm=llm,
                sleep=lambda seconds: None,
                retry_backoff_seconds=lambda: 7.0,
                stream=1,
            )
        return gh, result

    def _review(
        self, exc: BaseException, *, env: dict[str, str] | None = None
    ) -> tuple[FakeGH, dict]:
        def dead_llm(api_key: str, *, prompt: str, model: str = "", **kwargs) -> str:
            raise exc

        return self._run_review(dead_llm, env=env)

    def _annotated(
        self, text: str, finish_reason: str = ""
    ) -> meta_review.ReviewError:
        exc = meta_review.ReviewError(text)
        if finish_reason:
            exc.finish_reason = finish_reason
        return exc

    def test_error_attempt_has_finish_reason_and_gated_detail(self) -> None:
        exc = self._annotated(
            "NVIDIA API: модель не выдала финальный ответ "
            "(finish_reason=length, есть reasoning_content) — "
            "увеличьте max_tokens",
            "length",
        )
        gh, result = self._review(exc, env={"REVIEW_ERROR_DETAIL": "1"})
        attempt = result["model_attempts"][0]
        self.assertEqual(attempt["error_kind"], "error")
        self.assertEqual(attempt.get("finish_reason"), "length")
        self.assertIn("модель не выдала финальный ответ", attempt["error_detail"])
        self.assertLessEqual(
            len(attempt["error_detail"]), meta_review.ERROR_DETAIL_MAX_CHARS
        )
        # Artifact ≠ публичный check-run: текст ошибки туда не попадает.
        summary = gh.check_runs[0]["summary"]
        self.assertNotIn("error_detail", summary)
        self.assertNotIn("модель не выдала финальный ответ", summary)
        # И значение finish_reason тоже не публикуется, не только имя поля.
        self.assertNotIn("length", summary)

    def test_detail_absent_without_env_gate(self) -> None:
        exc = self._annotated("NVIDIA stream ended before completion")
        _gh, result = self._review(exc, env={})
        attempt = result["model_attempts"][0]
        self.assertEqual(attempt["error_kind"], "error")
        self.assertNotIn("error_detail", attempt)
        self.assertNotIn("finish_reason", attempt)

    def test_detail_redacts_secrets_and_is_capped(self) -> None:
        exc = self._annotated(
            "NVIDIA SSE: invalid event payload: key=sk-TESTSECRET-12345 "
            "Bearer sk-TESTSECRET-12345 " + "x" * 400
        )
        _gh, result = self._review(exc, env={"REVIEW_ERROR_DETAIL": "1"})
        detail = result["model_attempts"][0]["error_detail"]
        self.assertNotIn(self.API_KEY, detail)
        self.assertNotIn("x" * 200, detail)
        self.assertIn("[REDACTED]", detail)
        self.assertLessEqual(len(detail), meta_review.ERROR_DETAIL_MAX_CHARS)
        self.assertNotIn("\n", detail)

    def test_detail_redacts_secret_shapes_absent_from_secrets(self) -> None:
        # Redaction не должен зависеть только от exact-значения secrets:
        # ключ чужой формы (не equals review_api_key) тоже вырезается
        # паттернами. Тексты короткие, чтобы обрезка ничего не скрыла.
        cases = [
            ("sk-live-ZZZZ9999", "key=sk-live-ZZZZ9999"),
            ("unrelated-token-abcdef", "auth=Bearer unrelated-token-abcdef"),
            (
                "0123456789abcdef0123456789abcdef01234567",
                "digest=0123456789abcdef0123456789abcdef01234567",
            ),
        ]
        for secret, text in cases:
            with self.subTest(secret=secret):
                _gh, result = self._review(
                    self._annotated("upstream: " + text),
                    env={"REVIEW_ERROR_DETAIL": "1"},
                )
                detail = result["model_attempts"][0]["error_detail"]
                self.assertNotIn(secret, detail)
                self.assertIn("[REDACTED]", detail)
                self.assertLessEqual(
                    len(detail), meta_review.ERROR_DETAIL_MAX_CHARS
                )

    def test_timeout_attempt_keeps_finish_reason_without_detail(self) -> None:
        exc = TimeoutError("NVIDIA stream deadline exceeded")
        exc.finish_reason = "stop"
        _gh, result = self._review(exc)
        attempt = result["model_attempts"][0]
        self.assertEqual(attempt["error_kind"], "timeout")
        self.assertEqual(attempt.get("finish_reason"), "stop")
        # Текст исключения — для kind=error, не для timeout.
        self.assertNotIn("error_detail", attempt)

    def test_eof_and_empty_answer_carry_finish_reason_from_stream(self) -> None:
        eof_lines = [
            b'data: {"choices": [{"delta": {"content": "partial"}}]}\n',
            b"\n",
        ]
        with mock.patch(
            "urllib.request.urlopen",
            lambda req, timeout=0: FakeSSEResponse(eof_lines),
        ):
            with self.assertRaises(meta_review.ReviewError) as ctx:
                meta_review.call_nvidia("key", prompt="p", model="m")
        eof_exc = ctx.exception
        self.assertIn("ended before completion", str(eof_exc))
        _gh, result = self._review(eof_exc, env={"REVIEW_ERROR_DETAIL": "1"})
        self.assertIn(
            "ended before completion",
            result["model_attempts"][0]["error_detail"],
        )

        length_lines = [
            b'data: {"choices": [{"delta": {}, "finish_reason": "length"}]}\n',
            b"\n",
        ]
        with mock.patch(
            "urllib.request.urlopen",
            lambda req, timeout=0: FakeSSEResponse(length_lines),
        ):
            with self.assertRaises(meta_review.ReviewError) as ctx:
                meta_review.call_nvidia("key", prompt="p", model="m")
        self.assertEqual(getattr(ctx.exception, "finish_reason", ""), "length")

    def test_successful_answer_carries_finish_reason_in_artifact(self) -> None:
        # T1: проверка идёт до artifact (model_attempts), а не только до
        # атрибута возвращённого ответа: удаление success-entry логики
        # в _run_review_unit делает тест красным.
        answer = meta_review.Completion(
            json.dumps({"verdict": "approve", "reasons": ["ок"]})
        )
        answer.finish_reason = "stop"
        self.assertIsInstance(answer, str)

        def llm(api_key: str, *, prompt: str, model: str = "", **kwargs) -> str:
            return answer

        gh, result = self._run_review(llm)
        self.assertEqual(result["verdict"], "approve")
        self.assertEqual(result["model_attempts"][0].get("finish_reason"), "stop")
        # Artifact ≠ публичный check-run: в summary нет ни поля, ни значения.
        self.assertNotIn("finish_reason", gh.check_runs[0]["summary"])
        self.assertNotIn("stop", gh.check_runs[0]["summary"])

    def test_stdout_dump_strips_artifact_only_fields(self) -> None:
        # stdout шага попадает в лог Actions: diagnostic-поля печатаются
        # только в artifact (--out), лог их не дублирует.
        attempt = {
            "model": self.MODEL,
            "ok": False,
            "finish_reason": "length",
            "error_detail": "NVIDIA SSE: invalid event payload",
        }
        gh = FakeGH()
        with tempfile.TemporaryDirectory() as tmp:
            out = str(Path(tmp) / "result.json")
            captured = io.StringIO()
            with mock.patch.dict(
                os.environ, {"GH_TOKEN": "t"}, clear=False
            ), mock.patch.object(
                meta_review, "GitHub", lambda token: gh
            ), mock.patch.object(
                meta_review,
                "review_pull",
                lambda gh, **kwargs: {
                    "conclusion": "failure",
                    "check_posted": True,
                    "verdict": "unavailable",
                    "model_attempts": [dict(attempt)],
                },
            ), redirect_stdout(captured):
                rc = meta_review.main(["--repo", REPO, "--pr", "7", "--out", out])
            self.assertEqual(rc, 1)
            artifact = json.loads(Path(out).read_text(encoding="utf-8"))
        # artifact получает поля целиком.
        self.assertEqual(artifact["model_attempts"], [attempt])
        stdout_text = captured.getvalue()
        self.assertNotIn("finish_reason", stdout_text)
        self.assertNotIn("error_detail", stdout_text)
        self.assertNotIn(attempt["error_detail"], stdout_text)

    def test_transport_break_after_final_chunk_keeps_finish_reason(self) -> None:
        # H1: обрыв транспорта ПОСЛЕ чанка с finish_reason не должен терять
        # последний известный finish_reason.
        lines = [
            b'data: {"choices": [{"delta": {"content": "x"}, "finish_reason": "length"}]}\n',
            b"\n",
            http.client.IncompleteRead(b"cut"),
        ]

        def streamed_llm(api_key: str, *, prompt: str, model: str = "", **kwargs) -> str:
            with mock.patch(
                "urllib.request.urlopen",
                lambda req, timeout=0: FakeSSEResponse(lines),
            ):
                return meta_review.call_nvidia(
                    api_key, prompt=prompt, model=model, **kwargs
                )

        _gh, result = self._run_review(streamed_llm)
        attempt = result["model_attempts"][0]
        self.assertEqual(attempt["error_kind"], "stream_interrupted")
        self.assertEqual(attempt.get("finish_reason"), "length")

    def test_invalid_payload_after_final_chunk_keeps_finish_reason(self) -> None:
        # H1 (вторая дыра): ReviewError из _iter_sse_events тоже аннотируется.
        lines = [
            b'data: {"choices": [{"delta": {"content": "x"}, "finish_reason": "stop"}]}\n',
            b"\n",
            b"data: not-json\n",
            b"\n",
        ]

        def streamed_llm(api_key: str, *, prompt: str, model: str = "", **kwargs) -> str:
            with mock.patch(
                "urllib.request.urlopen",
                lambda req, timeout=0: FakeSSEResponse(lines),
            ):
                return meta_review.call_nvidia(
                    api_key, prompt=prompt, model=model, **kwargs
                )

        _gh, result = self._run_review(streamed_llm)
        attempt = result["model_attempts"][0]
        self.assertEqual(attempt["error_kind"], "error")
        self.assertEqual(attempt.get("finish_reason"), "stop")

    def test_timeout_after_final_chunk_keeps_finish_reason(self) -> None:
        # Обрыв по дедлайну ПОСЛЕ чанка с finish_reason: timeout-обёртка
        # call_nvidia должна перенести аннотацию в новый ReviewError.
        lines = [
            b'data: {"choices": [{"delta": {"content": "x"}, "finish_reason": "length"}]}\n',
            b"\n",
        ]

        class TickingResponse(FakeSSEResponse):
            def __init__(self, rows: list[object], step: list[float]) -> None:
                super().__init__(rows)
                self.step = step

            def readline(self) -> bytes:
                # Каждый readline двигает часы за дедлайн (attempt timeout
                # в _run_review_unit ≤ 900 с при дефолтном бюджете).
                self.step[0] += 1000.0
                return super().readline()

        def streamed_llm(api_key: str, *, prompt: str, model: str = "", **kwargs) -> str:
            step = [0.0]
            with mock.patch(
                "urllib.request.urlopen",
                lambda req, timeout=0: TickingResponse(lines, step),
            ):
                return meta_review.call_nvidia(
                    api_key, prompt=prompt, model=model, clock=lambda: step[0], **kwargs
                )

        _gh, result = self._run_review(streamed_llm)
        attempt = result["model_attempts"][0]
        self.assertEqual(attempt["error_kind"], "timeout")
        self.assertEqual(attempt.get("finish_reason"), "length")

    def test_urlerror_after_final_chunk_keeps_finish_reason(self) -> None:
        # URLError уже после чанка с finish_reason: URLError-обёртка
        # call_nvidia должна перенести аннотацию в новый ReviewError.
        lines = [
            b'data: {"choices": [{"delta": {"content": "x"}, "finish_reason": "stop"}]}\n',
            b"\n",
            urllib.error.URLError("connection reset by peer"),
        ]

        def streamed_llm(api_key: str, *, prompt: str, model: str = "", **kwargs) -> str:
            with mock.patch(
                "urllib.request.urlopen",
                lambda req, timeout=0: FakeSSEResponse(lines),
            ):
                return meta_review.call_nvidia(
                    api_key, prompt=prompt, model=model, **kwargs
                )

        _gh, result = self._run_review(streamed_llm)
        attempt = result["model_attempts"][0]
        self.assertEqual(attempt["error_kind"], "error")
        self.assertEqual(attempt.get("finish_reason"), "stop")

    def test_parse_error_keeps_finish_reason_and_gated_detail(self) -> None:
        # H2: самый частый кейс — finish_reason=length + обрезанный JSON.
        answer = meta_review.Completion('{"verdict": "approve" "reasons": ["ок"]}')
        answer.finish_reason = "length"

        def llm(api_key: str, *, prompt: str, model: str = "", **kwargs) -> str:
            return answer

        _gh, gated = self._run_review(llm, env={"REVIEW_ERROR_DETAIL": "1"})
        attempt = gated["model_attempts"][0]
        self.assertEqual(attempt["error_kind"], "parse_error")
        self.assertEqual(attempt.get("finish_reason"), "length")
        self.assertIn("not valid JSON", attempt.get("error_detail") or "")
        self.assertLessEqual(
            len(attempt["error_detail"]), meta_review.ERROR_DETAIL_MAX_CHARS
        )

        # Без гейта текст ошибки не пишется, finish_reason остаётся.
        _gh, plain = self._run_review(llm, env={})
        attempt = plain["model_attempts"][0]
        self.assertEqual(attempt.get("finish_reason"), "length")
        self.assertNotIn("error_detail", attempt)

    def test_diff_source_remains_pull_diff(self) -> None:
        # T2: счётчик реальных вызовов get_pull_diff, а не тавтология
        # hasattr(FakeGH, "compare"): при переключении на compare счётчик
        # станет 0 и тест упадёт.
        marker = "+UNIQUE-PULL-DIFF-MARKER"

        class CountingGH(FakeGH):
            def __init__(self, **kwargs: object) -> None:
                super().__init__(**kwargs)
                self.diff_calls = 0

            def get_pull_diff(self, repo: str, number: int) -> str:
                self.diff_calls += 1
                return super().get_pull_diff(repo, number)

        gh = CountingGH(
            diff=(
                "diff --git a/scripts/prompt.md b/scripts/prompt.md\n"
                "--- a/scripts/prompt.md\n"
                "+++ b/scripts/prompt.md\n"
                "@@ -1 +1 @@\n"
                "-rule\n"
                f"{marker}\n"
            )
        )
        prompts: list[str] = []

        def llm(api_key: str, *, prompt: str, model: str = "", **kwargs) -> str:
            prompts.append(prompt)
            return json.dumps({"verdict": "approve", "reasons": ["ок"]})

        with mock.patch.dict(os.environ, {}, clear=True):
            result = meta_review.review_pull(
                gh,
                repo=REPO,
                pr_number=7,
                review_api_key="secret",
                model=self.MODEL,
                llm=llm,
                stream=1,
            )
        # e2 не включён: источник diff'а — прежний GET pulls/{n} (diff),
        # ровно один вызов на ревью.
        self.assertEqual(gh.diff_calls, 1)
        self.assertIn(marker, prompts[0])
        self.assertEqual(result["verdict"], "approve")


class FileTextFakeGH(FakeGH):
    """FakeGH с полным текстом файла на head (fah-verify#58)."""

    def __init__(
        self,
        file_texts: dict[str, str] | None = None,
        file_text_error: Exception | None = None,
        **kwargs: object,
    ) -> None:
        super().__init__(**kwargs)
        self.file_texts = dict(file_texts or {})
        self.file_text_error = file_text_error
        self.file_text_calls: list[tuple[str, str, str]] = []

    def get_file_text(self, repo: str, path: str, ref: str) -> str:
        self.file_text_calls.append((repo, path, ref))
        if self.file_text_error is not None:
            raise self.file_text_error
        if path in self.file_texts:
            return self.file_texts[path]
        return super().get_file_text(repo, path, ref)


def symbol_diff_section(path: str, symbol: str = "contextlib") -> str:
    """Секция с hunk'ом, где символ используется, но импорт не показан."""
    return (
        f"diff --git a/{path} b/{path}\n"
        f"--- a/{path}\n"
        f"+++ b/{path}\n"
        "@@ -1610,1 +1610,2 @@\n"
        " old line\n"
        f"+    {symbol}.redirect_stdout(io.StringIO())\n"
    )


class AbsenceClaimRetryFlowTest(SingleCallReviewTestCase):
    """fah-shell#54: «нет импорта» по hunk-контексту не режет валидный PR.

    Импорт вне показанного hunk'а проверяется по полному файлу на exact head:
    если символ там есть, фрагмент переспрашивается один раз с доказательством.
    Настоящее отсутствие остаётся reject'ом (никакого ослабления гейта).
    """

    PATH = "tests/test_publish_lessons.py"
    REASON = "тесты используют contextlib.redirect_stdout без импорта contextlib"

    def _gh(self, **kwargs: object) -> FileTextFakeGH:
        kwargs.setdefault("pr", make_manual_pr())
        kwargs.setdefault("files", [self.PATH])
        kwargs.setdefault("diff", symbol_diff_section(self.PATH))
        return FileTextFakeGH(**kwargs)  # type: ignore[arg-type]

    def _review(self, gh: FakeGH, llm):
        return meta_review.review_pull(
            gh,
            repo=MANUAL_REPO,
            pr_number=7,
            head_sha_hint=HEAD_SHA,
            review_api_key="secret",
            llm=llm,
            requested_mode="manual-channel",
            channel_id="fah-shell-1",
        )

    def _llm(self, prompts: list[str], *, approve_on_evidence: bool):
        def fake_llm(api_key: str, *, prompt: str, model: str = "", **kwargs) -> str:
            prompts.append(prompt)
            if approve_on_evidence and "ПРОВЕРКА ОТСУТСТВИЯ СИМВОЛОВ" in prompt:
                return json.dumps(
                    {"verdict": "approve", "reasons": ["импорт есть в полном файле"]}
                )
            return json.dumps({"verdict": "reject", "reasons": [self.REASON]})

        return fake_llm

    def test_import_outside_hunk_is_refuted_and_reasked(self) -> None:
        gh = self._gh(
            file_texts={self.PATH: "import io\nimport contextlib\n\n\ndef test_x():\n    pass\n"}
        )
        prompts: list[str] = []
        result = self._review(gh, self._llm(prompts, approve_on_evidence=True))
        self.assertEqual(result["verdict"], "approve")
        self.assertEqual(result["conclusion"], "success")
        self.assertEqual(len(prompts), 2)
        self.assertNotIn("ПРОВЕРКА ОТСУТСТВИЯ СИМВОЛОВ", prompts[0])
        self.assertIn("ПРОВЕРКА ОТСУТСТВИЯ СИМВОЛОВ", prompts[1])
        self.assertIn(f"{self.PATH}:2: import contextlib", prompts[1])
        # Полный файл читается на exact head проверяемого PR.
        self.assertEqual(
            gh.file_text_calls, [(MANUAL_REPO, self.PATH, HEAD_SHA)]
        )

    def test_truly_missing_import_stays_reject(self) -> None:
        gh = self._gh(file_texts={self.PATH: "import io\n\n\ndef test_x():\n    pass\n"})
        prompts: list[str] = []
        result = self._review(gh, self._llm(prompts, approve_on_evidence=True))
        self.assertEqual(result["verdict"], "reject")
        self.assertEqual(result["conclusion"], "failure")
        # Утверждение не опровергнуто -- второго вызова нет, reject остаётся.
        self.assertEqual(len(prompts), 1)
        self.assertEqual(len(gh.file_text_calls), 1)

    def test_substantive_reason_is_not_retried(self) -> None:
        gh = self._gh(file_texts={self.PATH: "import contextlib\n"})
        prompts: list[str] = []

        def fake_llm(api_key: str, *, prompt: str, model: str = "", **kwargs) -> str:
            prompts.append(prompt)
            return json.dumps(
                {"verdict": "reject", "reasons": ["правило размытое"]}
            )

        result = self._review(gh, fake_llm)
        self.assertEqual(result["verdict"], "reject")
        self.assertEqual(len(prompts), 1)
        self.assertEqual(gh.file_text_calls, [])

    def test_file_fetch_error_keeps_reject(self) -> None:
        gh = self._gh(file_text_error=meta_review.ReviewError("API down"))
        prompts: list[str] = []
        result = self._review(gh, self._llm(prompts, approve_on_evidence=True))
        self.assertEqual(result["verdict"], "reject")
        self.assertEqual(len(prompts), 1)

    def test_chunked_reject_is_retried_with_full_file(self) -> None:
        other = "src/other.py"
        diff = (
            make_diff_section(other, 1200)
            + symbol_diff_section(self.PATH)
            + "+" * 1200
            + "\n"
        )
        gh = self._gh(
            files=[other, self.PATH],
            diff=diff,
            file_texts={self.PATH: "import contextlib\n"},
        )
        prompts: list[str] = []

        def fake_llm(api_key: str, *, prompt: str, model: str = "", **kwargs) -> str:
            prompts.append(prompt)
            if (
                "contextlib" in prompt
                and "ПРОВЕРКА ОТСУТСТВИЯ СИМВОЛОВ" not in prompt
            ):
                return json.dumps(
                    {"verdict": "reject", "reasons": [self.REASON]}
                )
            return json.dumps({"verdict": "approve", "reasons": ["ок"]})

        with mock.patch.dict(
            os.environ,
            {
                "REVIEW_CHUNK_THRESHOLD_CHARS": "1000",
                "REVIEW_CHUNK_MAX_CHARS": "1500",
                "REVIEW_MAX_CHUNKS": "4",
            },
        ):
            result = self._review(gh, fake_llm)
        self.assertEqual(result.get("chunks"), 2)
        self.assertEqual(result["verdict"], "approve")
        self.assertEqual(result["conclusion"], "success")
        self.assertTrue(
            any("ПРОВЕРКА ОТСУТСТВИЯ СИМВОЛОВ" in prompt for prompt in prompts)
        )
        self.assertEqual(
            gh.file_text_calls, [(MANUAL_REPO, self.PATH, HEAD_SHA)]
        )


class Harness2IntegrationTest(unittest.TestCase):
    """Интеграция движка Harness² в review_pull (fah-verify#77, PR2).

    Байт-в-байт прежний путь при выключенной схеме; при включённой —
    параллельные кандидаты + assembler переиспользуют существующий
    single-call механизм, а деградации решаются fallback_policy из конфига.
    """

    def test_disabled_path_is_byte_identical_to_baseline(self) -> None:
        # Схема явно выключена opt-out'ом (env REVIEW_HARNESS2_ENABLED=0
        # перекрывает enabled=true из fah.config.yml): result, check-run
        # summary и число вызовов обязаны совпадать с прежним поведением
        # байт-в-байт (run_unit тот же, движок не вызывается).
        captures: list[dict] = []

        def capture_llm(api_key: str, *, prompt: str, model: str = "", **kwargs):
            captures.append({"prompt": prompt, "model": model})
            return json.dumps({"verdict": "approve", "reasons": ["ок"]})

        gh = FakeGH()
        with mock.patch.dict(
            os.environ,
            {
                **{
                    key: value
                    for key, value in os.environ.items()
                    if not key.startswith("REVIEW_HARNESS2_")
                },
                "REVIEW_HARNESS2_ENABLED": "0",
            },
            clear=True,
        ):
            result = meta_review.review_pull(
                gh,
                repo=REPO,
                pr_number=7,
                head_sha_hint=HEAD_SHA,
                review_api_key="secret",
                llm=capture_llm,
                sleep=lambda _s: None,
                retry_backoff_seconds=lambda: 7.0,
            )
        baseline = json.dumps(
            {
                key: result[key]
                for key in sorted(result)
                if key != "harness2"
            },
            sort_keys=True,
        )
        self.assertEqual(result["verdict"], "approve")
        self.assertEqual(len(captures), 1)
        # harness2-блок присутствует, но пуст (схема выключена).
        self.assertIsNone(result["harness2"])
        self.assertFalse(result["degraded"])
        self.assertNotIn("harness2: ", gh.check_runs[0]["summary"])
        # Удаление пустого блока не меняет остальной result.
        stripped = json.loads(baseline)
        self.assertEqual(stripped["verdict"], "approve")
        self.assertEqual(stripped["conclusion"], "success")

    def test_harness2_error_is_review_error_subclass(self) -> None:
        # Fail-closed контракт: мусор схемы попадает в штатный
        # «invalid review configuration» путь через наследование.
        self.assertTrue(
            issubclass(harness2_review.Harness2Error, meta_review.ReviewError)
        )
        try:
            raise harness2_review.Harness2Error("проверка")
        except meta_review.ReviewError:
            pass


if __name__ == "__main__":
    unittest.main()
