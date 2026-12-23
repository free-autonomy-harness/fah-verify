"""FIX-1: полнота diff в prompt'ах ревьюера (oversized-diff repro #969/#977).

Prompt обязан явно говорить: если в начале diff нет заголовка об усечении, а
в конце нет маркера «... (diff обрезан)», diff полный, и штатная граница
последнего hunk'а посреди файла — не обрыв и не повод для reject. При
усечённом diff правило «усечённый diff → reject» не меняется.
"""
from __future__ import annotations

import json
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS))

import meta_review  # noqa: E402

PROMPT_DIR = ROOT / "review"
PROMPT_FILES = (
    "meta_review_prompt.md",
    "kernel_review_prompt.md",
    "target_register_review_prompt.md",
    "manual_channel_review_prompt.md",
)

# Одна и та же формулировка полноты во всех prompt'ах с diff-секцией.
COMPLETENESS_HEADING = "Полнота diff:"
COMPLETENESS_KEY_CLAUSE = "это не обрыв и не повод для reject по этому основанию"
TRUNCATED_RULE_REFERENCE = "При наличии маркеров усечения действует"

HEAD_SHA = "a" * 40
BASE_SHA = "b" * 40
REPO = "free-autonomy-harness/fah-work"

# Diff, чей последний hunk штатно заканчивается на границе контекста посреди
# файла: именно такой хвост Nemotron приняла за «diff обрывается».
SMALL_DIFF = (
    "diff --git a/scripts/prompt.md b/scripts/prompt.md\n"
    "--- a/scripts/prompt.md\n"
    "+++ b/scripts/prompt.md\n"
    "@@ -10,6 +10,7 @@\n"
    " context before\n"
    "-old line\n"
    "+new line\n"
    "+extra line\n"
    " context after\n"
)
BIG_DIFF = (
    "diff --git a/scripts/prompt.md b/scripts/prompt.md\n"
    "--- a/scripts/prompt.md\n"
    "+++ b/scripts/prompt.md\n"
    "@@ -1 +1 @@\n"
    + "+" * (meta_review.MAX_DIFF_CHARS + 1)
)

SNAPSHOT = {
    "version": "test",
    "lessons": [
        {
            "id": "lesson-1",
            "symptom": "ревьюер принял штатный конец hunk'а за обрыв diff'а",
            "cause": "в prompt не сказано, что diff без маркеров полный",
            "action": "добавить в prompt правило полноты diff",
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


def make_pr() -> dict:
    return {
        "number": 7,
        "state": "open",
        "merged": False,
        "title": "harness: meta-edit prompt from lesson lesson-1",
        "body": PR_BODY,
        "labels": [{"name": "harness:meta-edit"}],
        "head": {
            "sha": HEAD_SHA,
            "ref": "harness/meta-edit/20260101-lesson-1-prompt",
        },
        "base": {"sha": BASE_SHA, "ref": "main"},
    }


class FakeGH:
    """Минимальная подмена GitHub-клиента для review_pull."""

    def __init__(self, *, diff: str) -> None:
        self.pr = make_pr()
        self.files = ["scripts/prompt.md"]
        self.diff = diff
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

    def get_file_text(self, repo: str, path: str, ref: str) -> str:
        return json.dumps(SNAPSHOT)

    def get_issue(self, repo: str, number: int) -> dict:
        return {"title": "t", "body": "b"}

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


def builders() -> dict[str, tuple[object, str]]:
    """Имя билдера → (функция сборки prompt'а, файл шаблона)."""
    return {
        "meta": (
            lambda template, **kw: meta_review.build_prompt(
                template, lesson={}, title="t", body="b", **kw
            ),
            "meta_review_prompt.md",
        ),
        "kernel": (
            lambda template, **kw: meta_review.build_kernel_prompt(
                template,
                issue_title="i",
                issue_body="b",
                title="t",
                body="b",
                **kw,
            ),
            "kernel_review_prompt.md",
        ),
        "target-register": (
            lambda template, **kw: meta_review.build_target_register_prompt(
                template,
                issue_title="i",
                issue_body="b",
                title="t",
                body="b",
                alias="fah-docs",
                **kw,
            ),
            "target_register_review_prompt.md",
        ),
        "manual": (
            lambda template, **kw: meta_review.build_manual_channel_prompt(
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
            "manual_channel_review_prompt.md",
        ),
    }


def template(filename: str) -> str:
    return (PROMPT_DIR / filename).read_text(encoding="utf-8")


def flat(text: str) -> str:
    """Схлопнуть переносы строк: фраза в prompt'е свёрстана по ширине."""
    return " ".join(text.split())


class PromptCompletenessTextTest(unittest.TestCase):
    def test_every_diff_prompt_carries_completeness_hint_after_diff(self) -> None:
        for filename in PROMPT_FILES:
            text = template(filename)
            with self.subTest(prompt=filename):
                self.assertIn(COMPLETENESS_HEADING, flat(text))
                self.assertIn(COMPLETENESS_KEY_CLAUSE, flat(text))
                # Фраза идёт после diff-секции, а не до неё.
                self.assertGreater(
                    text.index(COMPLETENESS_HEADING), text.index("```diff")
                )

    def test_hint_is_conditional_and_keeps_truncation_rule(self) -> None:
        # Фраза не обещает полноту безусловно: при маркерах она отсылает к
        # reject-правилу усечения.
        for filename in PROMPT_FILES:
            text = template(filename)
            with self.subTest(prompt=filename):
                self.assertIn(TRUNCATED_RULE_REFERENCE, flat(text))
                self.assertIn("усечённый diff → reject", flat(text))


class RenderedPromptCompletenessTest(unittest.TestCase):
    def test_hint_present_when_diff_not_truncated(self) -> None:
        for name, (build, filename) in builders().items():
            with self.subTest(builder=name):
                prompt = build(
                    template(filename),
                    diff=SMALL_DIFF,
                    files=["scripts/prompt.md"],
                    diff_truncated=False,
                )
                self.assertIn(COMPLETENESS_HEADING, flat(prompt))
                self.assertIn(COMPLETENESS_KEY_CLAUSE, flat(prompt))
                self.assertNotIn(meta_review.DIFF_TRUNCATED_HEADER, prompt)

    def test_hint_stays_correct_when_diff_is_truncated(self) -> None:
        for name, (build, filename) in builders().items():
            with self.subTest(builder=name):
                prompt = build(
                    template(filename),
                    diff=BIG_DIFF,
                    files=["scripts/prompt.md"],
                    diff_truncated=True,
                )
                # Маркеры усечения на месте, фраза о полноте тоже (но она
                # условная: без маркеров).
                self.assertIn(meta_review.DIFF_TRUNCATED_HEADER, prompt)
                self.assertIn(meta_review.DIFF_TRUNCATED_MARKER, prompt)
                self.assertIn(COMPLETENESS_HEADING, flat(prompt))

    def test_truncated_diff_still_blocks_approve(self) -> None:
        self.assertEqual(
            meta_review.finalize_verdict("approve", truncated=True), "reject"
        )
        self.assertEqual(
            meta_review.finalize_verdict("approve", truncated=False), "approve"
        )


class FakeModelCompletenessFlowTest(unittest.TestCase):
    """Fake-LLM: реджектит без фразы полноты, approve'ит с ней."""

    def _fake_llm(self):
        calls: list[str] = []

        def fake_llm(
            api_key: str, *, prompt: str, model: str = "", **kwargs
        ) -> str:
            calls.append(prompt)
            if meta_review.DIFF_TRUNCATED_HEADER in prompt:
                return json.dumps(
                    {"verdict": "reject", "reasons": ["diff truncated"]}
                )
            flat_prompt = flat(prompt)
            if (
                COMPLETENESS_HEADING not in flat_prompt
                or COMPLETENESS_KEY_CLAUSE not in flat_prompt
            ):
                return json.dumps(
                    {
                        "verdict": "reject",
                        "reasons": ["diff completeness unclear"],
                    }
                )
            return json.dumps(
                {"verdict": "approve", "reasons": ["полный diff, замечаний нет"]}
            )

        return fake_llm, calls

    def _review(self, diff: str, prompt_template: str | None = None):
        gh = FakeGH(diff=diff)
        llm, calls = self._fake_llm()
        kwargs = {"prompt_template": prompt_template} if prompt_template else {}
        result = meta_review.review_pull(
            gh,
            repo=REPO,
            pr_number=7,
            head_sha_hint=HEAD_SHA,
            review_api_key="secret",
            model="moonshotai/kimi-k3.1-pro",
            llm=llm,
            **kwargs,
        )
        return result, calls

    def test_model_approves_when_hint_present(self) -> None:
        result, calls = self._review(SMALL_DIFF)
        self.assertEqual(result["verdict"], "approve")
        self.assertIs(result["diff_truncated"], False)
        self.assertTrue(calls)
        self.assertIn(COMPLETENESS_HEADING, flat(calls[0]))

    def test_model_rejects_when_hint_absent(self) -> None:
        # Тот же шаблон без фразы полноты: fake-модель реджектит, т.е. именно
        # фраза переводит сценарий в approve.
        without_hint = re.sub(
            r"Полнота diff:.*?\n\n",
            "",
            template("meta_review_prompt.md"),
            count=1,
            flags=re.DOTALL,
        )
        self.assertNotIn(COMPLETENESS_HEADING, flat(without_hint))
        result, _ = self._review(SMALL_DIFF, prompt_template=without_hint)
        self.assertEqual(result["verdict"], "reject")

    def test_truncated_diff_still_rejects_even_if_model_approves(self) -> None:
        gh = FakeGH(diff=BIG_DIFF)
        prompts: list[str] = []

        def approve_llm(
            api_key: str, *, prompt: str, model: str = "", **kwargs
        ) -> str:
            prompts.append(prompt)
            return json.dumps({"verdict": "approve", "reasons": ["looks fine"]})

        result = meta_review.review_pull(
            gh,
            repo=REPO,
            pr_number=7,
            head_sha_hint=HEAD_SHA,
            review_api_key="secret",
            model="moonshotai/kimi-k3.1-pro",
            llm=approve_llm,
        )

        self.assertTrue(result["diff_truncated"])
        self.assertEqual(result["verdict"], "reject")
        self.assertIn("diff truncated", " ".join(result["reasons"]))
        self.assertTrue(prompts)
        self.assertIn(meta_review.DIFF_TRUNCATED_HEADER, prompts[0])


if __name__ == "__main__":
    unittest.main()
