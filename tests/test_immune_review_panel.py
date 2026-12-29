"""Тесты Harness² decision panel для immune-путей (заменяет hard ban).

Покрываются:
- секция immune_review: default enabled=true, enabled=false, мусор fail-closed,
  env REVIEW_IMMUNE_REVIEW_ENABLED;
- immune-touching PR: hard reject по пути снят, result.immune_touch=true,
  обязательная панель (2 кандидата + assembler) работает даже при
  review.harness2.enabled=false / REVIEW_HARNESS2_ENABLED=0;
- immune_verdict=approve только при approve assembler'а на exact head; reject
  assembler'а, degraded (assembler мёртв) и unavailable -> reject;
- immune_review.enabled=false возвращает прежний hard ban (LLM не зовётся);
- non-immune PR байт-совместим: нет immune_touch/immune_verdict и строки
  Immune verdict в summary.
"""
from __future__ import annotations

import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import meta_review  # noqa: E402
import review_streams  # noqa: E402
from review_streams import StreamConfigError  # noqa: E402

HEAD_SHA = "a" * 40
BASE_SHA = "b" * 40
KERNEL_REPO = "free-autonomy-harness/fah-core"

STREAMS_ENV = json.dumps(
    [
        {"stream_id": 1, "models": ["harness/candidate-one"], "key_env": "REVIEW_API_KEY"},
        {"stream_id": 2, "models": ["harness/candidate-two"], "key_env": "REVIEW_API_KEY"},
        {"stream_id": 3, "models": ["harness/assembler"], "key_env": "REVIEW_API_KEY"},
    ]
)

APPROVE = json.dumps({"verdict": "approve", "reasons": ["ок"]})
REJECT = json.dumps({"verdict": "reject", "reasons": ["не решает задачу"]})


def make_diff_section(name: str, size: int = 400) -> str:
    return (
        f"diff --git a/{name} b/{name}\n"
        f"--- a/{name}\n"
        f"+++ b/{name}\n"
        "@@ -1 +1 @@\n"
        "+" + ("x" * size) + "\n"
    )


def make_kernel_pr(**overrides: object) -> dict:
    pr = {
        "number": 41,
        "state": "open",
        "merged": False,
        "title": "kernel: fix immune script",
        "body": "Implements #42",
        "labels": [],
        "head": {
            "sha": HEAD_SHA,
            "ref": "harness/issue-42-immune-fix",
            "repo": {"full_name": KERNEL_REPO},
        },
        "base": {"sha": BASE_SHA, "ref": "main"},
    }
    pr.update(overrides)
    return pr


class FakeGH:
    def __init__(self, *, pr: dict, files: list[str], diff: str) -> None:
        self.pr = pr
        self.files = files
        self.diff = diff
        self.check_runs: list[dict] = []
        self.comments: list[str] = []

    def get_pull(self, repo: str, number: int) -> dict:
        return {**self.pr, "changed_files": len(self.files)}

    def get_pull_files(self, repo: str, number: int) -> list[dict]:
        return [
            {"filename": name, "patch": "@@ -1 +1 @@\n+patch"}
            for name in self.files
        ]

    def get_pull_diff(self, repo: str, number: int) -> str:
        return self.diff

    def get_issue(self, repo: str, number: int) -> dict:
        return {"title": "Починить immune-скрипт", "body": "Нужно: безопасно поправить."}

    def get_file_text(self, repo: str, path: str, ref: str) -> str:
        return json.dumps({"version": "test", "lessons": []})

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


def model_llm(calls: list[tuple[str, str]]):
    def llm(api_key: str, *, prompt: str, model: str = "", **kwargs) -> str:
        calls.append((model, prompt))
        if model == "harness/candidate-one":
            return APPROVE
        if model == "harness/candidate-two":
            return REJECT
        return json.dumps({"verdict": "approve", "reasons": ["свой синтез assembler"]})

    return llm


class ImmuneReviewConfigTest(unittest.TestCase):
    def test_default_enabled_true_when_section_absent(self) -> None:
        self.assertTrue(review_streams.immune_review_enabled({}, env={}))
        self.assertEqual(
            review_streams.immune_review_config({}, env={}), {"enabled": True}
        )

    def test_real_config_enabled_true(self) -> None:
        parsed = review_streams.immune_review_config(
            review_streams.load_config(), env={}
        )
        self.assertTrue(parsed["enabled"])

    def test_explicit_false_and_env_override(self) -> None:
        config = {"immune_review": {"enabled": False}}
        self.assertFalse(review_streams.immune_review_enabled(config, env={}))
        self.assertTrue(
            review_streams.immune_review_enabled(
                config, env={"REVIEW_IMMUNE_REVIEW_ENABLED": "1"}
            )
        )
        self.assertFalse(
            review_streams.immune_review_enabled(
                {}, env={"REVIEW_IMMUNE_REVIEW_ENABLED": "0"}
            )
        )

    def test_garbage_fails_closed(self) -> None:
        for config in (
            {"immune_review": "yes"},
            {"immune_review": {"enabled": "true"}},
            {"immune_review": {"enabled": True, "extra": 1}},
        ):
            with self.subTest(config=config):
                with self.assertRaises(StreamConfigError):
                    review_streams.immune_review_config(config, env={})
        with self.assertRaises(StreamConfigError):
            review_streams.immune_review_config(
                {}, env={"REVIEW_IMMUNE_REVIEW_ENABLED": "TRUE"}
            )


class ImmunePanelReviewTest(unittest.TestCase):
    def _review(self, *, files: list[str], llm, env: dict[str, str]) -> tuple[dict, FakeGH]:
        gh = FakeGH(
            pr=make_kernel_pr(),
            files=files,
            diff="".join(make_diff_section(name) for name in files),
        )
        merged = {"REVIEW_STREAMS": STREAMS_ENV, "REVIEW_API_KEY": "secret"}
        merged.update(env)
        with mock.patch.dict(os.environ, merged, clear=True):
            result = meta_review.review_pull(
                gh,
                repo=KERNEL_REPO,
                pr_number=41,
                head_sha_hint=HEAD_SHA,
                review_api_key="secret",
                llm=llm,
                sleep=lambda _s: None,
                retry_backoff_seconds=lambda: 7.0,
            )
        return result, gh

    def test_panel_forced_even_when_harness2_disabled(self) -> None:
        calls: list[tuple[str, str]] = []
        # REVIEW_HARNESS2_ENABLED=0 + enabled=false в реальном конфиге: панель
        # всё равно обязательна для immune-touching PR.
        result, gh = self._review(
            files=["publish/run.py", "verify/scripts/meta_review.py"],
            llm=model_llm(calls),
            env={"REVIEW_HARNESS2_ENABLED": "0"},
        )
        self.assertEqual(
            [model for model, _ in calls],
            ["harness/candidate-one", "harness/candidate-two", "harness/assembler"],
        )
        self.assertTrue(result["immune_touch"])
        self.assertEqual(result["immune_verdict"], "approve")
        self.assertEqual(result["verdict"], "approve")
        self.assertEqual(result["conclusion"], "success")
        summary = gh.check_runs[0]["summary"]
        self.assertIn("Immune verdict: approve", summary)
        self.assertLess(
            summary.index("Immune verdict: approve"),
            summary.index("diff_truncated:"),
        )
        self.assertEqual(gh.check_runs[0]["head_sha"], HEAD_SHA)
        self.assertIn("harness2: ", summary)

    def test_assembler_reject_sets_immune_verdict_reject(self) -> None:
        calls: list[tuple[str, str]] = []

        def llm(api_key: str, *, prompt: str, model: str = "", **kwargs) -> str:
            calls.append((model, prompt))
            if model == "harness/assembler":
                return REJECT
            return APPROVE

        result, gh = self._review(
            files=["verify/scripts/verify.py"],
            llm=llm,
            env={"REVIEW_HARNESS2_ENABLED": "0"},
        )
        self.assertTrue(result["immune_touch"])
        self.assertEqual(result["immune_verdict"], "reject")
        self.assertEqual(result["conclusion"], "failure")
        self.assertIn("Immune verdict: reject", gh.check_runs[0]["summary"])

    def test_dead_assembler_degraded_never_approves(self) -> None:
        calls: list[tuple[str, str]] = []

        def llm(api_key: str, *, prompt: str, model: str = "", **kwargs) -> str:
            calls.append((model, prompt))
            if model == "harness/assembler":
                raise TimeoutError("assembler dead")
            return APPROVE

        result, _gh = self._review(
            files=["manage-settings/scripts/manual_dev_merge.py"],
            llm=llm,
            env={"REVIEW_HARNESS2_ENABLED": "0"},
        )
        self.assertTrue(result["immune_touch"])
        self.assertTrue(result.get("degraded"))
        # Деградация (assembler мёртв) не даёт immune approve.
        self.assertEqual(result["immune_verdict"], "reject")

    def test_all_candidates_dead_unavailable_never_approves(self) -> None:
        def llm(api_key: str, *, prompt: str, model: str = "", **kwargs) -> str:
            raise TimeoutError("provider down")

        result, _gh = self._review(
            files=["verify/scripts/meta_review.py"],
            llm=llm,
            env={"REVIEW_HARNESS2_ENABLED": "0"},
        )
        self.assertTrue(result["immune_touch"])
        self.assertEqual(result["verdict"], "unavailable")
        self.assertEqual(result["immune_verdict"], "reject")

    def test_enabled_false_restores_hard_ban(self) -> None:
        calls: list[tuple[str, str]] = []
        result, gh = self._review(
            files=["publish/run.py", "verify/scripts/meta_review.py"],
            llm=model_llm(calls),
            env={"REVIEW_IMMUNE_REVIEW_ENABLED": "0"},
        )
        self.assertEqual(result["conclusion"], "failure")
        self.assertEqual(calls, [])
        self.assertIn("immune paths", result["reasons"][0])
        self.assertNotIn("immune_touch", result)
        self.assertNotIn("Immune verdict:", gh.check_runs[0]["summary"])

    def test_non_immune_pr_byte_compatible(self) -> None:
        calls: list[tuple[str, str]] = []

        def llm(api_key: str, *, prompt: str, model: str = "", **kwargs) -> str:
            calls.append((model, prompt))
            return APPROVE

        result, gh = self._review(
            files=["publish/run.py"],
            llm=llm,
            env={"REVIEW_HARNESS2_ENABLED": "0"},
        )
        self.assertEqual(result["verdict"], "approve")
        self.assertEqual(len(calls), 1)
        self.assertNotIn("immune_touch", result)
        self.assertNotIn("immune_verdict", result)
        self.assertNotIn("Immune verdict:", gh.check_runs[0]["summary"])
        self.assertIsNone(result["harness2"])

    def test_unsafe_path_still_rejected_with_panel_enabled(self) -> None:
        # Находка B 02:25Z: при enabled=true immune_path_offenders пропускал
        # unsafe путь (ReviewError от normalize_repo_path глотался), и до
        # панели/вердикта путь не валидировался. Fail-closed: unsafe путь
        # обязан отклоняться ДО LLM, как было при прежнем hard ban.
        for bad in (
            "verify/../verify/scripts/meta_review.py",
            "scripts/../publish/run.py",
            "./publish/run.py",
            "publish//run.py",
            "publish\\run.py",
            "/publish/run.py",
            " publish/run.py",
        ):
            with self.subTest(path=bad):
                calls: list[tuple[str, str]] = []
                result, gh = self._review(
                    files=["publish/run.py", bad],
                    llm=model_llm(calls),
                    env={},
                )
                self.assertEqual(result["conclusion"], "failure")
                self.assertEqual(calls, [])
                self.assertTrue(
                    any("unsafe" in r.lower() for r in result["reasons"]),
                    result["reasons"],
                )
                self.assertNotIn("Immune verdict:", gh.check_runs[0]["summary"])

    def test_unsafe_previous_filename_rejected(self) -> None:
        # Rename с unsafe previous_filename тоже fail-closed до LLM.
        calls: list[tuple[str, str]] = []
        gh = FakeGH(pr=make_kernel_pr(), files=["publish/run.py", "publish/other.py"], diff="")
        gh_files = [
            {"filename": "publish/run.py", "patch": "@@ -1 +1 @@\n+patch"},
            {
                "filename": "publish/other.py",
                "previous_filename": "verify/../verify/x.py",
                "patch": "@@ -1 +1 @@\n+patch",
            },
        ]
        gh.get_pull_files = lambda repo, number: gh_files  # type: ignore[method-assign]
        with mock.patch.dict(
            os.environ,
            {"REVIEW_STREAMS": STREAMS_ENV, "REVIEW_API_KEY": "secret"},
            clear=True,
        ):
            result = meta_review.review_pull(
                gh,
                repo=KERNEL_REPO,
                pr_number=41,
                head_sha_hint=HEAD_SHA,
                review_api_key="secret",
                llm=model_llm(calls),
                sleep=lambda _s: None,
                retry_backoff_seconds=lambda: 7.0,
            )
        self.assertEqual(result["conclusion"], "failure")
        self.assertEqual(calls, [])
        self.assertTrue(any("unsafe" in r.lower() for r in result["reasons"]))

    def test_check_kernel_files_validates_paths_when_enabled(self) -> None:
        # Прямой юнит: check_kernel_files (аналог merge-пути) при
        # immune_review=True не пропускает unsafe путь.
        with self.assertRaises(meta_review.ReviewError) as ctx:
            meta_review.check_kernel_files(
                ["publish/run.py", "verify/../verify/x.py"], immune_review=True
            )
        self.assertIn("unsafe", str(ctx.exception).lower())
        # Валидный immune путь при immune_review=True возвращается списком.
        offenders = meta_review.check_kernel_files(
            ["publish/run.py", "verify/scripts/meta_review.py"], immune_review=True
        )
        self.assertEqual(offenders, ["verify/scripts/meta_review.py"])

    def test_immune_panel_ignores_single_call_opt_out(self) -> None:
        # Даже при REVIEW_HARNESS2_ENABLED=0 и отключённом чанкинге панель
        # запускается с тем же prompt'ом обычного meta-review (2 кандидата +
        # assembler), а не одиночным вызовом.
        calls: list[tuple[str, str]] = []
        result, _gh = self._review(
            files=["verify/scripts/meta_review.py"],
            llm=model_llm(calls),
            env={"REVIEW_HARNESS2_ENABLED": "0"},
        )
        self.assertEqual(len(calls), 3)
        # Кандидаты получают strategy-суффиксы, assembler — блок кандидатов.
        self.assertIn("Вердикт: approve", calls[2][1])
        self.assertIn("Вердикт: reject", calls[2][1])
        self.assertEqual(result["harness2"]["assembler"]["verdict"], "approve")
        self.assertEqual(result["harness2"]["assembler"]["stream"], 3)


if __name__ == "__main__":
    unittest.main()
