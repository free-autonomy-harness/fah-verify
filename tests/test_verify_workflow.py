"""Контракт workflow `external / verify`.

Live root cause: `workflow_dispatch`/`repository_dispatch` check run не
попадает в rollup PR. Поэтому обязательный job `verify` должен запускаться и
на `pull_request` в этом же репозитории: режим `ref` на exact head PR, target
`core`, target repo — `github.repository`, без agent artifact.

Форк НЕ пропускается через job-level `if`: тогда branch protection получал бы
отсутствующий контекст. Вместо этого preflight падает до создания
App-токенов, поэтому required check честно становится failure, а секреты не
выдаются.

Dispatch-поведение (`repository_dispatch` payload и `workflow_dispatch`
inputs) при этом не меняется: внешние вызовы по-прежнему приходят с
`mode`/`target`/`target_repo`/`head_sha`. Значения из событий и inputs идут
только через `env`, в `run`-блоки не интерполируются, секреты не печатаются.
"""
from __future__ import annotations

import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "verify.yml"

PR_GUARD = "(github.event_name == 'pull_request' && 'ref')"
DISPATCH_MODE_FALLBACK = (
    "((github.event.action == 'verify-live' || "
    "github.event.action == 'verify-ref') && 'ref')"
)


def _workflow() -> dict:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8")) or {}


def _triggers(doc: dict) -> dict:
    # PyYAML 1.1 парсит ключ `on` как True.
    return doc.get("on", doc.get(True)) or {}


def _job(doc: dict) -> dict:
    return (doc.get("jobs") or {})["verify"]


def _steps(doc: dict) -> list[dict]:
    return list(_job(doc).get("steps") or [])


def _step(doc: dict, name: str) -> dict:
    return next(step for step in _steps(doc) if step.get("name") == name)


class VerifyWorkflowTest(unittest.TestCase):
    def test_pull_request_trigger_feeds_pr_rollup(self) -> None:
        triggers = _triggers(_workflow())
        self.assertIn("pull_request", triggers)
        self.assertEqual(triggers["pull_request"].get("branches"), ["main"])
        # Dispatch-триггеры остаются на месте.
        self.assertIn("workflow_dispatch", triggers)
        self.assertIn("repository_dispatch", triggers)

    def test_pull_request_maps_ref_core_self_and_pr_head(self) -> None:
        env = _job(_workflow())["env"]
        self.assertEqual(
            env["MODE"],
            "${{ (github.event_name == 'pull_request' && 'ref') || "
            "github.event.client_payload.mode || inputs.mode || "
            "((github.event.action == 'verify-live' || "
            "github.event.action == 'verify-ref') && 'ref') || 'patch' }}",
        )
        self.assertEqual(
            env["TARGET"],
            "${{ (github.event_name == 'pull_request' && 'core') || "
            "github.event.client_payload.target || inputs.target }}",
        )
        self.assertEqual(
            env["TARGET_REPO"],
            "${{ (github.event_name == 'pull_request' && github.repository) || "
            "github.event.client_payload.target_repo || inputs.target_repo }}",
        )
        self.assertEqual(
            env["HEAD_SHA"],
            "${{ (github.event_name == 'pull_request' && "
            "github.event.pull_request.head.sha) || "
            "github.event.client_payload.head_sha || inputs.head_sha }}",
        )

    def test_checkout_pins_exact_pr_head(self) -> None:
        checkout = next(
            step
            for step in _steps(_workflow())
            if str(step.get("uses") or "").startswith("actions/checkout@")
        )
        with_values = checkout["with"]
        self.assertEqual(
            with_values["ref"],
            "${{ github.event.pull_request.head.sha || github.sha }}",
        )
        self.assertFalse(with_values["persist-credentials"])

    def test_pull_request_env_ignores_inputs_and_client_payload(self) -> None:
        env = _job(_workflow())["env"]
        # Для PR значения фиксированы и не падают в inputs/client_payload.
        for name, expected in (
            ("MODE", "'ref'"),
            ("TARGET", "'core'"),
            ("TARGET_REPO", "github.repository"),
            ("HEAD_SHA", "github.event.pull_request.head.sha"),
        ):
            value = env[name]
            self.assertIn("github.event_name == 'pull_request'", value)
            self.assertIn(expected, value)
            self.assertLess(
                value.index("github.event_name == 'pull_request'"),
                value.index("inputs."),
                f"{name}: inputs должны стоять после PR-ветки",
            )
        # Artifact/URL/profile inputs для PR не читаются вообще.
        for name in ("WORK_REPO", "RUN_ID", "LIVE_URL", "PROFILE"):
            value = env[name]
            self.assertIn("github.event_name != 'pull_request' && (", value)
            self.assertLess(
                value.index("github.event_name != 'pull_request' && ("),
                value.index("inputs."),
                f"{name}: PR должен обнулять inputs/client_payload",
            )

    def test_fork_pull_request_fails_preflight_instead_of_skipping(self) -> None:
        doc = _workflow()
        # Job-level `if` пропустил бы форк, и required check просто исчез бы
        # из rollup. Форк должен честно упасть. Единственный допустимый
        # job-if — dispatch ref-guard (см. tests/test_workflow_dispatch_ref_guards.py):
        # для pull_request он истинен и ничего не фильтрует.
        job_if = " ".join(str(_job(doc).get("if") or "").split())
        self.assertEqual(
            job_if,
            "github.event_name != 'workflow_dispatch' || "
            "github.ref == 'refs/heads/main'",
        )
        preflight = _step(doc, "Preflight PR coordinates")
        self.assertEqual(preflight.get("id"), "preflight")
        run = preflight["run"]
        self.assertIn('"$HEAD_REPO" != "$REPOSITORY"', run)
        self.assertIn('echo "error: pull_request head repo must equal', run)
        self.assertIn("exit 1", run)

    def test_preflight_validates_scope_before_secrets_and_status(self) -> None:
        doc = _workflow()
        steps = _steps(doc)
        names = [step.get("name") for step in steps]
        preflight = _step(doc, "Preflight PR coordinates")
        run = preflight["run"]
        self.assertIn('"$HEAD_REPO" != "$REPOSITORY"', run)
        self.assertIn('"$TARGET_REPO" != "$REPOSITORY"', run)
        self.assertIn('"$MODE" != "ref"', run)
        self.assertIn('"$TARGET" != "core"', run)
        self.assertIn("grep -Eq '^[0-9a-f]{40}$'", run)
        self.assertIn("git rev-parse HEAD", run)
        for token_step in ("Work token (artifact read)", "Target token (statuses)"):
            self.assertLess(
                names.index("Preflight PR coordinates"),
                names.index(token_step),
                f"preflight должен идти до шага с App-токеном {token_step}",
            )
        fallback = _step(doc, "Fallback failure status")
        self.assertIn("steps.preflight.outcome == 'success'", str(fallback["if"]))

    def test_input_descriptions_use_renamed_repositories(self) -> None:
        triggers = _triggers(_workflow())
        inputs = triggers["workflow_dispatch"]["inputs"]
        self.assertIn("fah-core", inputs["target_repo"]["description"])
        self.assertNotIn("harness-core", inputs["target_repo"]["description"])
        self.assertIn("fah-work", inputs["work_repo"]["description"])
        self.assertNotIn("harness-work", inputs["work_repo"]["description"])

    def test_no_pull_request_target(self) -> None:
        self.assertNotIn(
            "pull_request_target",
            WORKFLOW.read_text(encoding="utf-8"),
            "pull_request_target дал бы чужому коду доступ к секретам",
        )

    def test_ref_mode_skips_artifact_steps(self) -> None:
        doc = _workflow()
        validate = _step(doc, "Validate patch inputs")
        artifact = _step(doc, "Download agent artifact")
        self.assertEqual(validate["if"], "env.MODE != 'ref'")
        self.assertEqual(artifact["if"], "env.MODE != 'ref'")
        # В режиме ref нет artifact: verify.py проверяет exact SHA через
        # --skip-patch и выставляет external/verify сам.
        verify = _step(doc, "External verify")
        self.assertIn('[ "$MODE" = "ref" ]', verify["run"])
        self.assertIn("EXTRA_ARGS+=(--skip-patch)", verify["run"])

    def test_dispatch_contract_is_unchanged(self) -> None:
        doc = _workflow()
        triggers = _triggers(doc)
        self.assertEqual(
            triggers["repository_dispatch"]["types"],
            ["verify-patch", "verify-ref", "verify-live"],
        )
        inputs = triggers["workflow_dispatch"]["inputs"]
        self.assertEqual(inputs["mode"]["options"], ["patch", "ref"])
        self.assertEqual(inputs["mode"]["default"], "patch")
        for name in ("target", "target_repo", "head_sha"):
            self.assertTrue(inputs[name]["required"], f"{name} must stay required")

        env = _job(doc)["env"]
        for name in (
            "mode",
            "target",
            "target_repo",
            "work_repo",
            "run_id",
            "head_sha",
            "live_url",
            "profile",
        ):
            self.assertIn(
                f"github.event.client_payload.{name}", env[name.upper()],
                f"repository_dispatch payload {name} потерян",
            )
            self.assertIn(
                f"inputs.{name}", env[name.upper()],
                f"workflow_dispatch input {name} потерян",
            )
        self.assertIn(PR_GUARD, env["MODE"])
        self.assertIn(DISPATCH_MODE_FALLBACK, env["MODE"])

    def test_no_event_or_secret_interpolation_in_run_blocks(self) -> None:
        problems: list[str] = []
        for step in _steps(_workflow()):
            run = str(step.get("run") or "")
            for needle in (
                "${{ inputs.",
                "${{ github.event.inputs.",
                "${{ github.event.client_payload",
                "${{ github.event.pull_request",
                "secrets.",
            ):
                if needle in run:
                    problems.append(f"{step.get('name')}: {needle}")
        self.assertEqual(
            problems,
            [],
            "события/inputs/секреты должны идти через env: " + "; ".join(problems),
        )


if __name__ == "__main__":
    unittest.main()
