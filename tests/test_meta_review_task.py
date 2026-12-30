"""Тесты producer'а task-spec kind=meta-review (T130 slice, fah-verify).

Покрывается:
- approve/unavailable не дают задачи, reject даёт канонический task-spec;
- данные берутся из result JSON, check-run объекта и PR объекта;
- points из причин/аргументов, masked и в лимитах контракта fah-work#81;
- дедуп по (pr, head_sha, run_id) и cap 2 сигнала на PR (capped);
- redaction: значения секретов и токен-формы не попадают в вывод;
- мусорные данные не роняют producer и не дают задачи;
- локальная проверка контракта и CLI (--out/--state/--prior).
"""
from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import meta_review_task  # noqa: E402
from meta_review_task import (  # noqa: E402
    TaskSpecError,
    build_task_spec,
    find_forbidden_forms,
    is_runnable,
    mask_text,
    prior_records,
    secret_values_from_env,
    validate_contract,
)

HEAD_SHA = "a" * 40
BASE_SHA = "b" * 40
OTHER_SHA = "c" * 40
REPO = "free-autonomy-harness/fah-work"
RUN_URL = (
    "https://github.com/free-autonomy-harness/fah-verify/actions/runs/12345"
)


def result_payload(**overrides: object) -> dict:
    payload = {
        "repo": REPO,
        "pr": 7,
        "head_sha": HEAD_SHA,
        "base_sha": BASE_SHA,
        "head_ref": "fix/retry",
        "verdict": "reject",
        "reasons": [
            "retry loop drops the 429 response",
            "regression test for the retry path is missing",
        ],
        "details_url": RUN_URL,
        "conclusion": "failure",
    }
    payload.update(overrides)
    return payload


def check_run_payload(**overrides: object) -> dict:
    check_run = {
        "id": 555,
        "name": "meta-review",
        "head_sha": HEAD_SHA,
        "status": "completed",
        "conclusion": "failure",
        "details_url": RUN_URL,
        "output": {
            "title": "meta-review: reject",
            "summary": (
                "Lesson: `lesson-1`\n\n"
                "Verdict: `reject`\n\n"
                "stream: 1 (failover chain [1, 2])\n\n"
                "diff_truncated: false\n\n"
                "prompt_chars: 1234\n\n"
                "model_attempts:\n"
                "- model=z-ai/glm-5.3-flash attempt=1 ok=true duration_ms=900\n\n"
                "- chunk 1/2: retry loop drops the 429 response\n"
                "- chunk 2/2: missing regression test\n"
            ),
        },
        "pull_requests": [
            {
                "number": 8,
                "head": {"sha": HEAD_SHA, "ref": "fix/retry"},
                "base": {"sha": BASE_SHA, "ref": "main"},
            }
        ],
    }
    check_run.update(overrides)
    return {
        "check_run": check_run,
        "repository": {"full_name": REPO},
    }


class VerdictTest(unittest.TestCase):
    def test_approve_gives_no_task(self) -> None:
        spec, reason = build_task_spec(result_payload(verdict="approve"))
        self.assertIsNone(spec)
        self.assertIn("approve", reason)

    def test_unavailable_gives_no_task_with_reason(self) -> None:
        spec, reason = build_task_spec(
            result_payload(
                verdict="unavailable",
                reasons=["reviewer unavailable: REVIEW_API_KEY is not set"],
            )
        )
        self.assertIsNone(spec)
        self.assertIn("unavailable", reason)
        self.assertIn("REVIEW_API_KEY", reason)

    def test_unavailable_from_check_run_title(self) -> None:
        payload = check_run_payload()
        payload["check_run"]["output"] = {
            "title": "meta-review: reviewer unavailable",
            "summary": "reviewer unavailable: meta-review did not complete",
        }
        spec, reason = build_task_spec(payload)
        self.assertIsNone(spec)
        self.assertIn("unavailable", reason)

    def test_reject_builds_task(self) -> None:
        spec, reason = build_task_spec(result_payload())
        self.assertIsNotNone(spec)
        self.assertIn("PR #7", reason)
        assert spec is not None
        self.assertEqual(spec["kind"], "meta-review")
        self.assertEqual(spec["repo"], REPO)
        self.assertEqual(spec["pr"], 7)
        self.assertEqual(spec["head_sha"], HEAD_SHA)
        self.assertEqual(spec["head_ref"], "fix/retry")
        self.assertEqual(spec["base_sha"], BASE_SHA)
        self.assertEqual(spec["spec"]["review_run_id"], 12345)
        self.assertEqual(spec["spec"]["details_url"], RUN_URL)
        self.assertFalse(spec["spec"]["capped"])
        self.assertEqual(
            spec["spec"]["points"],
            [
                "retry loop drops the 429 response",
                "regression test for the retry path is missing",
            ],
        )
        self.assertEqual(
            spec["constraints"], {"no_repeat_sha": True, "max_attempts": 2}
        )
        self.assertEqual(
            spec["token_scope"],
            {"contents": "read", "pull_requests": "write", "actions": "read"},
        )

    def test_reject_from_check_run(self) -> None:
        spec, _ = build_task_spec(check_run_payload())
        self.assertIsNotNone(spec)
        assert spec is not None
        self.assertEqual(spec["pr"], 8)
        self.assertEqual(spec["head_sha"], HEAD_SHA)
        self.assertEqual(spec["base_sha"], BASE_SHA)
        self.assertEqual(spec["head_ref"], "fix/retry")
        self.assertEqual(spec["spec"]["review_run_id"], 12345)
        self.assertEqual(
            spec["spec"]["points"],
            [
                "chunk 1/2: retry loop drops the 429 response",
                "chunk 2/2: missing regression test",
            ],
        )

    def test_reject_from_comment_body(self) -> None:
        comment = "\n".join(
            [
                "## meta-review: reject",
                "",
                "- Mode: `auto`",
                "- Lesson id: `lesson-1`",
                f"- Head SHA: `{HEAD_SHA}`",
                "- Verdict: `reject`",
                "",
                "Причины:",
                "- the guard is bypassable",
                "",
                "_Прогон: https://example.test/run_",
            ]
        )
        spec, _ = build_task_spec(
            {
                "repo": REPO,
                "pr": 7,
                "head_sha": HEAD_SHA,
                "base_sha": BASE_SHA,
                "comment": comment,
            }
        )
        self.assertIsNotNone(spec)
        assert spec is not None
        self.assertEqual(spec["spec"]["points"], ["the guard is bypassable"])

    def test_failure_conclusion_without_text_is_fail_closed_reject(self) -> None:
        spec, _ = build_task_spec(
            {
                "repo": REPO,
                "pr": 7,
                "head_sha": HEAD_SHA,
                "base_sha": BASE_SHA,
                "check_run": {
                    "name": "meta-review",
                    "head_sha": HEAD_SHA,
                    "conclusion": "failure",
                    "output": {"title": "meta-review", "summary": ""},
                },
            }
        )
        # Без причин задачи нет, но approve из failure никогда не выходит.
        self.assertIsNone(spec)

    def test_unknown_verdict_gives_no_task(self) -> None:
        spec, reason = build_task_spec({"repo": REPO, "pr": 1})
        self.assertIsNone(spec)
        self.assertIn("verdict", reason)


class CoordinatesTest(unittest.TestCase):
    def test_pr_object_as_input(self) -> None:
        pull = {
            "number": 9,
            "head": {"sha": HEAD_SHA, "ref": "fix/x"},
            "base": {"sha": BASE_SHA, "ref": "main"},
            "title": "Fix it",
            "body": "## meta-review: reject\n\nVerdict: `reject`\n\nПричины:\n- broken",
        }
        spec, _ = build_task_spec(
            {"pull": pull, "repo": REPO, "verdict": "reject", "reasons": ["broken"]}
        )
        self.assertIsNotNone(spec)
        assert spec is not None
        self.assertEqual(spec["pr"], 9)
        self.assertEqual(spec["head_ref"], "fix/x")

    def test_invalid_optional_coordinates_are_dropped(self) -> None:
        spec, _ = build_task_spec(result_payload(head_ref="bad ref with spaces"))
        assert spec is not None
        self.assertNotIn("head_ref", spec)

    def test_invalid_base_sha_gives_no_task(self) -> None:
        for bad in ("not-a-sha", "", "0" * 40, BASE_SHA.upper()):
            spec, reason = build_task_spec(result_payload(base_sha=bad))
            self.assertIsNone(spec, bad)
            self.assertIn("base_sha", reason)

    def test_missing_base_sha_gives_no_task(self) -> None:
        # work#81 требует base_sha у канонической meta-review спеки: без него
        # consumer отклонит задачу, поэтому producer её не выпускает.
        spec, reason = build_task_spec(result_payload(base_sha=None))
        self.assertIsNone(spec)
        self.assertIn("base_sha", reason)

    def test_details_url_with_credentials_is_dropped(self) -> None:
        spec, _ = build_task_spec(
            result_payload(
                details_url="https://user:secretpass@example.test/actions/runs/5"
            )
        )
        assert spec is not None
        self.assertIsNone(spec["spec"]["details_url"])
        self.assertIsNone(spec["spec"]["review_run_id"])

    def test_missing_head_sha_gives_no_task(self) -> None:
        spec, reason = build_task_spec(result_payload(head_sha=None))
        self.assertIsNone(spec)
        self.assertIn("head SHA", reason)

    def test_uppercase_or_short_sha_gives_no_task(self) -> None:
        for bad in (HEAD_SHA.upper(), HEAD_SHA[:12], "0" * 40):
            spec, reason = build_task_spec(result_payload(head_sha=bad))
            self.assertIsNone(spec, bad)
            self.assertIn("head SHA", reason)

    def test_invalid_repo_gives_no_task(self) -> None:
        for bad in ("fah-work", "owner/name/extra", "../x", "own er/name"):
            spec, _ = build_task_spec(result_payload(repo=bad))
            self.assertIsNone(spec, bad)

    def test_numeric_string_pr_is_accepted(self) -> None:
        spec, _ = build_task_spec(result_payload(pr="7"))
        assert spec is not None
        self.assertEqual(spec["pr"], 7)


class PointsTest(unittest.TestCase):
    def test_points_from_summary_bullets_and_reasons(self) -> None:
        spec, _ = build_task_spec(
            result_payload(
                reasons=["r1"],
                summary="Context\n- bullet one\n1. numbered two\n- r1",
            )
        )
        assert spec is not None
        self.assertEqual(spec["spec"]["points"], ["r1", "bullet one", "numbered two"])

    def test_explicit_points_are_masked_and_capped(self) -> None:
        spec, _ = build_task_spec(
            result_payload(
                reasons=[f"reason {index}" for index in range(30)],
                extra_points=["extra point"],
            )
        )
        assert spec is not None
        points = spec["spec"]["points"]
        self.assertEqual(len(points), meta_review_task.MAX_POINTS)
        self.assertEqual(points[0], "extra point")

    def test_long_reason_is_truncated_to_contract_limit(self) -> None:
        spec, _ = build_task_spec(result_payload(reasons=["x" * 5000]))
        assert spec is not None
        point = spec["spec"]["points"][0]
        self.assertLessEqual(len(point), meta_review_task.MAX_POINT_CHARS)
        self.assertTrue(point.endswith("..."))

    def test_total_text_limit_is_respected(self) -> None:
        spec, _ = build_task_spec(
            result_payload(reasons=[f"{index}-" + "y" * 1990 for index in range(20)])
        )
        assert spec is not None
        inner = spec["spec"]
        total = (
            len(inner["title"])
            + len(inner["summary"])
            + len(inner["instruction"])
            + sum(len(point) for point in inner["points"])
        )
        self.assertLessEqual(total, meta_review_task.MAX_TOTAL_TEXT_CHARS)

    def test_multibyte_text_fits_the_byte_cap(self) -> None:
        # 20 пунктов по ~1900 CJK-символов укладываются в 32000 символов, но
        # в UTF-8 занимают ~90 KB -- больше потолка consumer'а (work#81).
        payload = result_payload(
            reasons=[("汉" * 1900) + f"#{index}" for index in range(20)]
        )
        spec, _ = build_task_spec(payload)
        assert spec is not None
        rendered = json.dumps(spec, ensure_ascii=False, indent=2) + "\n"
        self.assertLessEqual(
            len(rendered.encode("utf-8")), meta_review_task.MAX_SPEC_BYTES
        )
        self.assertTrue(spec["spec"]["points"])
        validate_contract(spec)

    def test_no_findings_gives_no_task(self) -> None:
        spec, reason = build_task_spec(
            result_payload(reasons=[], summary="", title="")
        )
        self.assertIsNone(spec)
        self.assertIn("findings", reason)

    def test_extra_points_string_is_one_point(self) -> None:
        spec, _ = build_task_spec(
            result_payload(reasons=[], extra_points="only point")
        )
        assert spec is not None
        self.assertEqual(spec["spec"]["points"], ["only point"])

    def test_verdict_title_is_not_used_as_task_title(self) -> None:
        spec, _ = build_task_spec(result_payload(title="meta-review: reject"))
        assert spec is not None
        self.assertTrue(spec["spec"]["title"].startswith("Fix meta-review findings"))


class PriorCapDedupTest(unittest.TestCase):
    def test_duplicate_triple_gives_no_task(self) -> None:
        prior = [{"pr": 7, "head_sha": HEAD_SHA, "run_id": 12345}]
        spec, reason = build_task_spec(result_payload(), prior=prior)
        self.assertIsNone(spec)
        self.assertIn("duplicate", reason)

    def test_same_run_other_head_is_not_duplicate(self) -> None:
        prior = [{"pr": 7, "head_sha": OTHER_SHA, "run_id": 12345}]
        spec, _ = build_task_spec(result_payload(), prior=prior)
        self.assertIsNotNone(spec)

    def test_cap_after_two_signals(self) -> None:
        prior = [
            {"pr": 7, "head_sha": HEAD_SHA, "run_id": 100},
            {"pr": 7, "head_sha": OTHER_SHA, "run_id": 101},
        ]
        spec, reason = build_task_spec(result_payload(), prior=prior)
        assert spec is not None
        self.assertTrue(spec["spec"]["capped"])
        self.assertFalse(is_runnable(spec))
        self.assertEqual(spec["constraints"]["max_attempts"], 1)
        self.assertIn("cap 2", reason)
        # Структурно спека валидна: capped -- сигнал, а не битые поля.
        validate_contract(spec)

    def test_cap_counts_distinct_signals_only(self) -> None:
        prior = [
            {"pr": 7, "head_sha": HEAD_SHA, "run_id": 100},
            {"pr": 7, "head_sha": HEAD_SHA, "run_id": 100},
            {"pr": 7, "head_sha": HEAD_SHA, "run_id": 100},
        ]
        spec, _ = build_task_spec(result_payload(), prior=prior)
        assert spec is not None
        self.assertFalse(spec["spec"]["capped"])
        self.assertEqual(spec["constraints"]["max_attempts"], 1)

    def test_other_pr_does_not_count_towards_cap(self) -> None:
        prior = [
            {"pr": 8, "head_sha": HEAD_SHA, "run_id": 100},
            {"pr": 8, "head_sha": OTHER_SHA, "run_id": 101},
        ]
        spec, _ = build_task_spec(result_payload(), prior=prior)
        assert spec is not None
        self.assertFalse(spec["spec"]["capped"])
        self.assertEqual(spec["constraints"]["max_attempts"], 2)

    def test_full_task_spec_prior_is_understood(self) -> None:
        first, _ = build_task_spec(result_payload())
        assert first is not None
        spec, reason = build_task_spec(result_payload(), prior=[first])
        self.assertIsNone(spec)
        self.assertIn("duplicate", reason)

    def test_garbage_prior_is_ignored(self) -> None:
        prior = [None, 5, "x", {"pr": "nan"}, {"head_sha": HEAD_SHA}]
        self.assertEqual(
            prior_records(prior),
            [
                {"pr": None, "head_sha": None, "run_id": None},
                {"pr": None, "head_sha": HEAD_SHA, "run_id": None},
            ],
        )
        spec, _ = build_task_spec(result_payload(), prior=prior)
        self.assertIsNotNone(spec)

    def test_invalid_cap_raises(self) -> None:
        for bad in (0, -1, True, "2"):
            with self.assertRaises(TaskSpecError):
                build_task_spec(result_payload(), cap=bad)  # type: ignore[arg-type]


class GarbageInputTest(unittest.TestCase):
    def test_non_dict_payload(self) -> None:
        for payload in (None, [], "text", 5):
            spec, reason = build_task_spec(payload)
            self.assertIsNone(spec)
            self.assertIn("JSON object", reason)

    def test_broken_nested_values_do_not_crash(self) -> None:
        payload = {
            "repo": REPO,
            "pr": 7,
            "head_sha": HEAD_SHA,
            "base_sha": BASE_SHA,
            "verdict": "reject",
            "reasons": [None, 5, {"nested": True}, ["list"], "real reason"],
            "check_run": "not a dict",
            "pull": [],
            "spec": "not a dict",
        }
        spec, _ = build_task_spec(payload)
        assert spec is not None
        self.assertEqual(spec["spec"]["points"], ["5", "real reason"])

    def test_control_characters_are_cleaned(self) -> None:
        spec, _ = build_task_spec(
            result_payload(reasons=["bad\x00reason\x07with\x7fcontrols"])
        )
        assert spec is not None
        point = spec["spec"]["points"][0]
        self.assertEqual(point, "bad reason with controls")


class RedactionTest(unittest.TestCase):
    SECRET = "super-secret-value-0123456789"

    def test_secret_values_and_token_forms_are_masked(self) -> None:
        payload = result_payload(
            reasons=[
                f"leaked {self.SECRET} in the log",
                "token ghp_" + "A" * 36,
                "nvidia nvapi-" + "B" * 24,
                "model key sk-" + "C" * 24,
                "assign TOKEN=" + "D" * 24,
                "bearer " + "E" * 30,
                "jwt eyJhbGciOi.eyJzdWIiOi.SflKxwRJS",
                "-----BEGIN RSA PRIVATE KEY-----",
                "url https://user:pass@example.test/x",
            ]
        )
        spec, _ = build_task_spec(payload, secrets=[self.SECRET])
        assert spec is not None
        rendered = json.dumps(spec, ensure_ascii=False)
        self.assertNotIn(self.SECRET, rendered)
        self.assertNotIn("A" * 36, rendered)
        self.assertNotIn("B" * 24, rendered)
        self.assertNotIn("C" * 24, rendered)
        self.assertNotIn("D" * 24, rendered)
        self.assertNotIn("E" * 30, rendered)
        self.assertIn("***", rendered)
        self.assertEqual(find_forbidden_forms(rendered), [])

    def test_summary_and_title_are_masked(self) -> None:
        payload = result_payload(
            title=f"title with {self.SECRET}",
            summary=f"summary with {self.SECRET}",
        )
        spec, _ = build_task_spec(payload, secrets=[self.SECRET])
        assert spec is not None
        self.assertNotIn(self.SECRET, spec["spec"]["title"])
        self.assertNotIn(self.SECRET, spec["spec"]["summary"])

    def test_env_secret_values_are_masked(self) -> None:
        env = {
            "MY_API_KEY": self.SECRET,
            "HARMLESS_VAR": "plain text value",
            "SHORT_TOKEN": "short",
        }
        values = secret_values_from_env(env)
        self.assertEqual(values, [self.SECRET])
        masked = mask_text(f"key={self.SECRET} text=plain text value", values)
        self.assertNotIn(self.SECRET, masked)
        self.assertIn("plain text value", masked)
        self.assertIn("***", masked)

    def test_mask_leaves_already_masked_text_alone(self) -> None:
        self.assertEqual(mask_text("value is *** already"), "value is *** already")

    def test_quoted_and_json_secret_assignments_are_masked(self) -> None:
        # Значение секрета в кавычках с пробелами и JSON-ключ
        # ("password": "...") не должны проходить ни в mask_text, ни в
        # task-spec, ни в find_forbidden_forms.
        secret = "correct horse battery staple"
        samples = [
            f'PASSWORD="{secret}"',
            f"PASSWORD='{secret}'",
            f'{{"password": "{secret}"}}',
            f'"api_key": "{secret}"',
            f'TOKEN = "{secret}"',
        ]
        for sample in samples:
            with self.subTest(sample=sample):
                masked = mask_text(sample)
                self.assertNotIn(secret, masked)
                self.assertIn("***", masked)
                self.assertEqual(find_forbidden_forms(sample), [
                    "secret-assignment:" + (
                        "PASSWORD" if "PASSWORD" in sample.upper()
                        else ("TOKEN" if "TOKEN" in sample.upper() else "API_KEY")
                    )
                ])
                self.assertEqual(find_forbidden_forms(masked), [])
        payload = result_payload(
            reasons=[
                f'leak PASSWORD="{secret}"',
                f'json {{"api_key": "{secret}"}}',
            ]
        )
        spec, _ = build_task_spec(payload)
        assert spec is not None
        rendered = json.dumps(spec, ensure_ascii=False)
        self.assertNotIn(secret, rendered)
        self.assertIn("***", rendered)

    def test_short_and_already_masked_assignments_stay_intact(self) -> None:
        for sample in (
            "TOKEN=abc1234",
            "PASSWORD=***",
            'TOKEN="$MY_SECRET"',
            '{"password": "***"}',
        ):
            with self.subTest(sample=sample):
                self.assertEqual(mask_text(sample), sample)
                self.assertEqual(find_forbidden_forms(sample), [])

    def test_pem_private_key_body_is_masked(self) -> None:
        body = "MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQCsecret"
        pem = (
            "-----BEGIN PRIVATE KEY-----\n"
            f"{body}\n"
            "-----END PRIVATE KEY-----"
        )
        masked = mask_text(pem)
        self.assertNotIn(body, masked)
        self.assertNotIn("PRIVATE KEY", masked)
        self.assertIn("***", masked)
        self.assertEqual(find_forbidden_forms(masked), [])
        spec, _ = build_task_spec(result_payload(reasons=[f"diff has {pem}"]))
        if spec is not None:
            rendered = json.dumps(spec, ensure_ascii=False)
            self.assertNotIn(body, rendered)
            self.assertNotIn("PRIVATE KEY", rendered)

    def test_error_messages_never_repeat_values(self) -> None:
        with self.assertRaises(TaskSpecError) as ctx:
            build_task_spec(result_payload(), cap=0)
        self.assertNotIn(HEAD_SHA, str(ctx.exception))
        self.assertNotIn(REPO, str(ctx.exception))


class ContractTest(unittest.TestCase):
    def setUp(self) -> None:
        spec, _ = build_task_spec(result_payload())
        assert spec is not None
        self.spec = spec

    def assert_invalid(self, spec: object, contains: str = "") -> None:
        with self.assertRaises(TaskSpecError) as ctx:
            validate_contract(spec)
        if contains:
            self.assertIn(contains, str(ctx.exception))

    def test_emitted_spec_is_valid(self) -> None:
        validate_contract(self.spec)

    def test_unknown_top_level_field(self) -> None:
        self.spec["extra"] = True
        self.assert_invalid(self.spec, "unknown field")

    def test_unknown_secret_like_key_is_not_echoed(self) -> None:
        key = "ghp_" + "A" * 36
        self.spec[key] = True
        with self.assertRaises(TaskSpecError) as ctx:
            validate_contract(self.spec)
        self.assertNotIn(key, str(ctx.exception))
        self.assertIn("<redacted key>", str(ctx.exception))

    def test_unknown_non_identifier_key_is_not_echoed(self) -> None:
        key = "not a field: with spaces и юникодом"
        self.spec[key] = True
        with self.assertRaises(TaskSpecError) as ctx:
            validate_contract(self.spec)
        self.assertNotIn(key, str(ctx.exception))
        self.assertIn("<non-identifier key>", str(ctx.exception))

    def test_wrong_kind(self) -> None:
        self.spec["kind"] = "issue"
        self.assert_invalid(self.spec, "kind")

    def test_bad_head_sha(self) -> None:
        self.spec["head_sha"] = HEAD_SHA[:12]
        self.assert_invalid(self.spec, "head_sha")

    def test_missing_base_sha(self) -> None:
        del self.spec["base_sha"]
        self.assert_invalid(self.spec, "base_sha")

    def test_unknown_spec_field(self) -> None:
        self.spec["spec"]["ordinal"] = 1
        self.assert_invalid(self.spec, "unknown field")

    def test_missing_spec_field(self) -> None:
        del self.spec["spec"]["details_url"]
        self.assert_invalid(self.spec, "missing")

    def test_contents_write_not_allowed_for_meta_review(self) -> None:
        self.spec["token_scope"]["contents"] = "write"
        self.assert_invalid(self.spec, "contents")

    def test_capped_must_be_boolean(self) -> None:
        self.spec["spec"]["capped"] = "false"
        self.assert_invalid(self.spec, "capped")

    def test_no_repeat_sha_must_be_true(self) -> None:
        self.spec["constraints"]["no_repeat_sha"] = False
        self.assert_invalid(self.spec, "no_repeat_sha")

    def test_forbidden_form_in_points(self) -> None:
        self.spec["spec"]["points"].append("ghp_" + "A" * 36)
        self.assert_invalid(self.spec, "forbidden")

    def test_capped_spec_is_structurally_valid_but_not_runnable(self) -> None:
        prior = [
            {"pr": 7, "head_sha": HEAD_SHA, "run_id": 100},
            {"pr": 7, "head_sha": OTHER_SHA, "run_id": 101},
        ]
        capped, _ = build_task_spec(result_payload(), prior=prior)
        assert capped is not None
        validate_contract(capped)
        self.assertFalse(is_runnable(capped))
        self.assertTrue(is_runnable(self.spec))


class CliTest(unittest.TestCase):
    def run_cli(self, argv: list[str], stdin_text: str = "") -> tuple[int, str, str]:
        stdout, stderr = io.StringIO(), io.StringIO()
        stdin = io.StringIO(stdin_text)
        with mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch("sys.stdin", stdin), \
                redirect_stdout(stdout), redirect_stderr(stderr):
            code = meta_review_task.main(argv)
        return code, stdout.getvalue(), stderr.getvalue()

    def test_stdin_to_stdout(self) -> None:
        code, out, err = self.run_cli(
            [], stdin_text=json.dumps(result_payload())
        )
        self.assertEqual(code, 0, err)
        spec = json.loads(out)
        self.assertEqual(spec["kind"], "meta-review")

    def test_out_file_and_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            inp = Path(tmp) / "in.json"
            out = Path(tmp) / "out" / "task.json"
            inp.write_text(json.dumps(result_payload(head_sha=None)), encoding="utf-8")
            code, _, err = self.run_cli(
                ["--input", str(inp), "--out", str(out), "--head-sha", HEAD_SHA]
            )
            self.assertEqual(code, 0, err)
            spec = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual(spec["head_sha"], HEAD_SHA)

    def test_approve_leaves_no_out_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            inp = Path(tmp) / "in.json"
            out = Path(tmp) / "task.json"
            inp.write_text(json.dumps(result_payload(verdict="approve")), encoding="utf-8")
            code, stdout, stderr = self.run_cli(
                ["--input", str(inp), "--out", str(out)]
            )
            self.assertEqual(code, 0)
            self.assertEqual(stdout, "")
            self.assertIn("no task", stderr)
            self.assertFalse(out.exists())

    def test_invalid_json_exits_2(self) -> None:
        code, _, err = self.run_cli([], stdin_text="{not json")
        self.assertEqual(code, 2)
        self.assertIn("cannot read input", err)

    def test_extra_points_and_reasons(self) -> None:
        code, out, _ = self.run_cli(
            [
                "--verdict",
                "reject",
                "--repo",
                REPO,
                "--pr",
                "7",
                "--head-sha",
                HEAD_SHA,
                "--base-sha",
                BASE_SHA,
                "--point",
                "from argument",
                "--reason",
                "from reason flag",
            ]
        )
        self.assertEqual(code, 0)
        points = json.loads(out)["spec"]["points"]
        self.assertIn("from argument", points)
        self.assertIn("from reason flag", points)

    def test_state_accumulates_and_dedupes_next_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state.json"
            inp = Path(tmp) / "in.json"
            inp.write_text(json.dumps(result_payload()), encoding="utf-8")
            code, out, _ = self.run_cli(
                ["--input", str(inp), "--state", str(state)]
            )
            self.assertEqual(code, 0)
            self.assertTrue(out)
            self.assertEqual(len(json.loads(state.read_text())), 1)
            code, out, err = self.run_cli(
                ["--input", str(inp), "--state", str(state)]
            )
            self.assertEqual(code, 0)
            self.assertEqual(out, "")
            self.assertIn("duplicate", err)

    def test_prior_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            prior = Path(tmp) / "prior.json"
            prior.write_text(
                json.dumps([{"pr": 7, "head_sha": HEAD_SHA, "run_id": 12345}]),
                encoding="utf-8",
            )
            code, out, err = self.run_cli(["--prior", str(prior)],
                                          stdin_text=json.dumps(result_payload()))
            self.assertEqual(code, 0)
            self.assertEqual(out, "")
            self.assertIn("duplicate", err)

    def test_secret_env_is_masked(self) -> None:
        secret = "cli-secret-value-0123456789"
        env = {"DEPLOY_TOKEN": secret}
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch("sys.stdin", io.StringIO(json.dumps(result_payload(
                    reasons=[f"leak {secret}"]
                )))), \
                redirect_stdout(stdout), redirect_stderr(stderr):
            code = meta_review_task.main([])
        self.assertEqual(code, 0)
        self.assertNotIn(secret, stdout.getvalue())


class BoundedInputTest(unittest.TestCase):
    """Bounded чтение JSON-входов CLI: oversize/симлинк — ошибка входа (код 2)."""

    def run_cli(self, argv: list[str]) -> tuple[int, str, str]:
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch("sys.stdin", io.StringIO("")), \
                redirect_stdout(stdout), redirect_stderr(stderr):
            code = meta_review_task.main(argv)
        return code, stdout.getvalue(), stderr.getvalue()

    def test_at_limit_input_is_accepted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            inp = Path(tmp) / "in.json"
            raw = json.dumps(result_payload())
            inp.write_text(raw, encoding="utf-8")
            with mock.patch.object(
                meta_review_task, "MAX_INPUT_FILE_BYTES", len(raw)
            ):
                code, out, err = self.run_cli(["--input", str(inp)])
            self.assertEqual(code, 0, err)
            self.assertEqual(json.loads(out)["kind"], "meta-review")

    def test_oversized_input_exits_2(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            inp = Path(tmp) / "in.json"
            raw = json.dumps(result_payload())
            inp.write_text(raw, encoding="utf-8")
            with mock.patch.object(
                meta_review_task, "MAX_INPUT_FILE_BYTES", len(raw) - 1
            ):
                code, out, err = self.run_cli(["--input", str(inp)])
            self.assertEqual(code, 2)
            self.assertIn("cannot read input", err)
            self.assertEqual(out, "")

    def test_symlink_input_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            real = Path(tmp) / "real.json"
            real.write_text(json.dumps(result_payload()), encoding="utf-8")
            link = Path(tmp) / "in.json"
            try:
                link.symlink_to(real)
            except (OSError, NotImplementedError):
                self.skipTest("symlinks are not supported on this platform")
            code, out, err = self.run_cli(["--input", str(link)])
            self.assertEqual(code, 2)
            self.assertIn("cannot read input", err)
            self.assertEqual(out, "")

    def test_oversized_prior_exits_2(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            inp = Path(tmp) / "in.json"
            inp.write_text(json.dumps(result_payload()), encoding="utf-8")
            prior = Path(tmp) / "prior.json"
            prior.write_text("[" * 20 + "]" * 20, encoding="utf-8")
            with mock.patch.object(meta_review_task, "MAX_INPUT_FILE_BYTES", 10):
                code, out, err = self.run_cli(
                    ["--input", str(inp), "--prior", str(prior)]
                )
            # Вход читается первым и тоже упирается в лимит -> та же ошибка
            # входа (код 2), без трейсбека.
            self.assertEqual(code, 2)
            self.assertIn("cannot read input", err)
            self.assertEqual(out, "")

if __name__ == "__main__":
    unittest.main()
