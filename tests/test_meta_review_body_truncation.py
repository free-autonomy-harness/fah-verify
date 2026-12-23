"""fah-core#398: усечение тела PR не должно быть молчаливым.

Тело PR передавалось в prompt с ``MAX_BODY_CHARS`` и обрезалось без следа:
ревьюер реджектил «неоговорённые изменения», хотя обоснование было в
отсечённом хвосте (reject #970/#998/#1010). Теперь усечение явно помечено
в prompt'е и сопровождается note: не реджектить ТОЛЬКО за «не описано в
теле»; все остальные проверки (включая reject на реальные проблемы)
действуют без ослабления.
"""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from typing import Callable

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS))

import meta_review  # noqa: E402

PROMPT_DIR = ROOT / "review"

HEAD_SHA = "a" * 40
BASE_SHA = "b" * 40
REPO = "free-autonomy-harness/fah-shell"

MARKER = "[PR body truncated:"
NOTE = "ТЕЛО PR УСЕЧЕНО ДЛЯ PROMPT'А"
FAIL_SAFE_CLAUSE = "Не ставь reject только за «изменение не описано в теле»"

SHORT_BODY = "Короткое тело PR: изменение описано полностью."
LONG_BODY = "B" * (meta_review.MAX_BODY_CHARS + 100)

SMALL_DIFF = (
    "diff --git a/scripts/harness2_lab.sh b/scripts/harness2_lab.sh\n"
    "--- a/scripts/harness2_lab.sh\n"
    "+++ b/scripts/harness2_lab.sh\n"
    "@@ -10,6 +10,7 @@\n"
    " context before\n"
    "-old line\n"
    "+new line\n"
    "+extra line\n"
    " context after\n"
)


def template(filename: str) -> str:
    return (PROMPT_DIR / filename).read_text(encoding="utf-8")


def builders() -> dict[str, tuple[Callable[[str, str, str], str], str]]:
    """Имя билдера → (сборка prompt'а из template/body/diff, файл шаблона)."""
    return {
        "meta": (
            lambda tmpl, body, diff: meta_review.build_prompt(
                tmpl, lesson={}, diff=diff, title="t", body=body
            ),
            "meta_review_prompt.md",
        ),
        "kernel": (
            lambda tmpl, body, diff: meta_review.build_kernel_prompt(
                tmpl,
                issue_title="issue",
                issue_body="issue body",
                diff=diff,
                title="t",
                body=body,
            ),
            "kernel_review_prompt.md",
        ),
        "target-register": (
            lambda tmpl, body, diff: meta_review.build_target_register_prompt(
                tmpl,
                issue_title="issue",
                issue_body="issue body",
                diff=diff,
                title="t",
                body=body,
                alias="fah-docs",
            ),
            "target_register_review_prompt.md",
        ),
        "manual": (
            lambda tmpl, body, diff: meta_review.build_manual_channel_prompt(
                tmpl,
                channel_id="chan-1",
                issue_title="",
                issue_body="",
                issue_repo="",
                issue_number=0,
                head_sha=HEAD_SHA,
                files=["scripts/harness2_lab.sh"],
                diff=diff,
                title="t",
                body=body,
            ),
            "manual_channel_review_prompt.md",
        ),
    }


class BodyTruncationPromptTest(unittest.TestCase):
    def test_long_body_is_marked_truncated_in_every_builder(self) -> None:
        for name, (build, filename) in builders().items():
            with self.subTest(builder=name):
                prompt = build(template(filename), LONG_BODY, SMALL_DIFF)
                self.assertIn(LONG_BODY[: meta_review.MAX_BODY_CHARS], prompt)
                self.assertNotIn(
                    LONG_BODY[: meta_review.MAX_BODY_CHARS + 1], prompt
                )
                self.assertIn(MARKER, prompt)
                self.assertIn(f"из {len(LONG_BODY)} символов", prompt)
                self.assertIn(NOTE, prompt)
                self.assertIn(FAIL_SAFE_CLAUSE, prompt)

    def test_short_body_has_no_marker_or_note(self) -> None:
        for name, (build, filename) in builders().items():
            with self.subTest(builder=name):
                prompt = build(template(filename), SHORT_BODY, SMALL_DIFF)
                self.assertIn(SHORT_BODY, prompt)
                self.assertNotIn(MARKER, prompt)
                self.assertNotIn(NOTE, prompt)
                self.assertNotIn(FAIL_SAFE_CLAUSE, prompt)

    def test_body_exactly_at_limit_is_not_truncated(self) -> None:
        body = "B" * meta_review.MAX_BODY_CHARS
        for name, (build, filename) in builders().items():
            with self.subTest(builder=name):
                prompt = build(template(filename), body, SMALL_DIFF)
                self.assertIn(body, prompt)
                self.assertNotIn(MARKER, prompt)
                self.assertNotIn(NOTE, prompt)

    def test_marker_like_text_in_short_body_does_not_fake_truncation(self) -> None:
        # Решение об усечении принимается по длине, а не по содержимому:
        # тело с текстом-маркером не получает note об усечении.
        body = "короткое тело " + MARKER + " подделка]"
        for name, (build, filename) in builders().items():
            with self.subTest(builder=name):
                prompt = build(template(filename), body, SMALL_DIFF)
                self.assertIn(body, prompt)
                self.assertNotIn(NOTE, prompt)
                self.assertNotIn(FAIL_SAFE_CLAUSE, prompt)

    def test_note_outside_untrusted_body_section_in_manual_prompt(self) -> None:
        # Note — инструкция харнеса, а не данные PR: в manual prompt она
        # стоит после закрывающего </pr-body-data>, а маркер — внутри.
        prompt = meta_review.build_manual_channel_prompt(
            template("manual_channel_review_prompt.md"),
            channel_id="chan-1",
            issue_title="",
            issue_body="",
            issue_repo="",
            issue_number=0,
            head_sha=HEAD_SHA,
            files=["scripts/harness2_lab.sh"],
            diff=SMALL_DIFF,
            title="t",
            body=LONG_BODY,
        )
        self.assertLess(prompt.index(MARKER), prompt.index("</pr-body-data>"))
        self.assertGreater(prompt.index(NOTE), prompt.index("</pr-body-data>"))


def make_pr(body: str) -> dict:
    return {
        "number": 7,
        "state": "open",
        "merged": False,
        "title": "feat(shell): extract harness2 lab",
        "body": body,
        "labels": [],
        "head": {
            "sha": HEAD_SHA,
            "ref": "manual/leaf-1",
            "repo": {"full_name": REPO},
        },
        "base": {
            "sha": BASE_SHA,
            "ref": "main",
            "repo": {"full_name": REPO},
        },
    }


class FakeGH:
    """Минимальная подмена GitHub-клиента для manual-channel review."""

    def __init__(self, *, body: str) -> None:
        self.pr = make_pr(body)
        self.files = ["scripts/harness2_lab.sh"]
        self.diff = SMALL_DIFF
        self.check_runs: list[dict] = []
        self.comments: list[str] = []

    def get_pull(self, repo: str, number: int) -> dict:
        return {**self.pr, "changed_files": len(self.files)}

    def get_pull_files(self, repo: str, number: int) -> list[dict]:
        return [
            {"filename": name, "patch": "@@ -1 +1 @@\n+rule"}
            for name in self.files
        ]

    def get_pull_diff(self, repo: str, number: int) -> str:
        return self.diff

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
        self.comments.append(body)


class TruncatedBodyVerdictFlowTest(unittest.TestCase):
    """Усечённое тело не меняет вердикт само по себе (ни reject, ни approve)."""

    def _llm(self, verdict: str, reason: str):
        calls: list[str] = []

        def fake_llm(api_key: str, *, prompt: str, model: str = "", **kwargs) -> str:
            calls.append(prompt)
            return json.dumps({"verdict": verdict, "reasons": [reason]})

        return fake_llm, calls

    def _review(self, gh: FakeGH, llm):
        return meta_review.review_pull(
            gh,
            repo=REPO,
            pr_number=7,
            head_sha_hint=HEAD_SHA,
            review_api_key="secret",
            llm=llm,
            requested_mode="manual-channel",
            channel_id="fah-shell-1",
        )

    def test_reject_on_truncated_body_is_preserved_not_weakened(self) -> None:
        gh = FakeGH(body=LONG_BODY)
        llm, calls = self._llm("reject", "не описано в теле: неоговорённые изменения")
        result = self._review(gh, llm)
        self.assertEqual(result["verdict"], "reject")
        self.assertEqual(result["conclusion"], "failure")
        # Prompt несёт факт усечения и fail-safe note, но вердикт модели не
        # переписывается: усечение не превращает reject в approve.
        self.assertIn(MARKER, calls[0])
        self.assertIn(NOTE, calls[0])

    def test_reject_on_short_body_has_no_truncation_note(self) -> None:
        gh = FakeGH(body=SHORT_BODY)
        llm, calls = self._llm("reject", "реальная проблема безопасности")
        result = self._review(gh, llm)
        self.assertEqual(result["verdict"], "reject")
        self.assertEqual(result["conclusion"], "failure")
        self.assertNotIn(MARKER, calls[0])
        self.assertNotIn(NOTE, calls[0])

    def test_truncated_body_alone_does_not_force_reject(self) -> None:
        # Усечение тела — не основание для reject само по себе: честный
        # approve по полному diff'у остаётся approve.
        gh = FakeGH(body=LONG_BODY)
        llm, calls = self._llm("approve", "diff безопасен, замечаний нет")
        result = self._review(gh, llm)
        self.assertEqual(result["verdict"], "approve")
        self.assertEqual(result["conclusion"], "success")
        self.assertIn(MARKER, calls[0])


if __name__ == "__main__":
    unittest.main()
