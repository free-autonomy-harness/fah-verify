"""Контракт workflow `external / verify` после hardening (H2/H3, V1-V7).

Ключевые инварианты:
- pull_request self-verify остаётся (обязательный external/verify в rollup PR),
  но checkout идёт из BASE PR: скрипты и policy не из кода PR;
- код target'а исполняется только в job `checks`, где нет TARGET_TOKEN,
  secrets.* и head SHA; статус ставит отдельный доверенный job `status`;
- координаты валидируются ДО шагов с App-токенами, имена нормализуются
  один раз, `repositories` никогда не пустой;
- dispatch-контракт (mode/target/target_repo/...) не меняется.
"""
from __future__ import annotations

import os
import subprocess
import tempfile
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
BASE_REF = "${{ github.event.pull_request.base.sha || github.event.repository.default_branch }}"
DISPATCH_GUARD = (
    "github.event_name != 'workflow_dispatch' || github.ref == 'refs/heads/main'"
)


def _workflow() -> dict:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8")) or {}


def _triggers(doc: dict) -> dict:
    # PyYAML 1.1 парсит ключ `on` как True.
    return doc.get("on", doc.get(True)) or {}


def _jobs(doc: dict) -> dict:
    return doc.get("jobs") or {}


def _job(doc: dict, name: str) -> dict:
    return _jobs(doc)[name]


def _steps(job: dict) -> list[dict]:
    return list(job.get("steps") or [])


def _step(job: dict, name: str) -> dict:
    return next(step for step in _steps(job) if step.get("name") == name)


def _uses(step: dict) -> str:
    return str(step.get("uses") or "")


class VerifyWorkflowTest(unittest.TestCase):
    def test_triggers_keep_pr_and_dispatch(self) -> None:
        triggers = _triggers(_workflow())
        self.assertIn("pull_request", triggers)
        self.assertEqual(triggers["pull_request"].get("branches"), ["main"])
        self.assertIn("workflow_dispatch", triggers)
        self.assertEqual(
            triggers["repository_dispatch"]["types"],
            ["verify-patch", "verify-ref", "verify-live"],
        )
        self.assertNotIn("pull_request_target", triggers)

    def test_pull_request_checkout_uses_base_not_pr_code(self) -> None:
        # H3: скрипты/политика из base; head PR исполняется только в checks.
        doc = _workflow()
        checkouts = [
            step
            for job in _jobs(doc).values()
            for step in _steps(job)
            if _uses(step).startswith("actions/checkout@")
        ]
        self.assertTrue(checkouts)
        for step in checkouts:
            self.assertEqual(step["with"]["ref"], BASE_REF)
            self.assertFalse(step["with"]["persist-credentials"])

    def test_pull_request_maps_ref_core_self_and_pr_head(self) -> None:
        env = _job(_workflow(), "prepare")["env"]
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
        self.assertIn(PR_GUARD, env["MODE"])
        self.assertIn(DISPATCH_MODE_FALLBACK, env["MODE"])

    def test_pull_request_env_ignores_inputs_and_client_payload(self) -> None:
        env = _job(_workflow(), "prepare")["env"]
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

    def test_dispatch_ref_guard_on_secret_jobs(self) -> None:
        # workflow_dispatch исполняет workflow-файл выбранного ref: job'ы с
        # App-секретами (prepare, status) закрыты guard'ом default branch.
        doc = _workflow()
        self.assertEqual(
            " ".join(str(_job(doc, "prepare").get("if") or "").split()),
            DISPATCH_GUARD,
        )
        status_if = " ".join(str(_job(doc, "status").get("if") or "").split())
        self.assertIn(DISPATCH_GUARD, status_if)
        # Guard не должен подменять штатный always() status-фазы.
        self.assertIn("always()", status_if)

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

    def test_dispatch_contract_is_unchanged(self) -> None:
        doc = _workflow()
        triggers = _triggers(doc)
        inputs = triggers["workflow_dispatch"]["inputs"]
        self.assertEqual(inputs["mode"]["options"], ["patch", "ref"])
        self.assertEqual(inputs["mode"]["default"], "patch")
        for name in ("target", "target_repo", "head_sha"):
            self.assertTrue(inputs[name]["required"], f"{name} must stay required")

        env = _job(doc, "prepare")["env"]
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

    def test_preflight_validates_before_any_token(self) -> None:
        doc = _workflow()
        prepare = _job(doc, "prepare")
        names = [step.get("name") for step in _steps(prepare)]
        self.assertLess(
            names.index("Preflight coordinates"),
            names.index("Work token (artifact read)"),
        )
        self.assertLess(
            names.index("Preflight coordinates"),
            names.index("Target token (contents read)"),
        )
        run = _step(prepare, "Preflight coordinates")["run"]
        # V2: все события (не только pull_request) валидируются.
        self.assertIn("unsupported mode", run)
        self.assertIn('${#HEAD_SHA}', run)
        self.assertIn('*[!0-9a-f]*', run)
        self.assertIn("target is required", run)
        self.assertIn("must be owner/name", run)
        # V3: нормализация bare-имён в owner/name.
        self.assertIn("normalize_repo()", run)
        self.assertIn("must not contain '..'", run)
        # V1: пустой repositories запрещён до токена.
        self.assertIn("empty target repository name", run)
        self.assertIn("empty work repository name", run)
        # pull_request scope остаётся строгим.
        self.assertIn('"$HEAD_REPO" = "$REPOSITORY"', run)
        self.assertIn('"$target_repo" = "$REPOSITORY"', run)
        self.assertIn('"$MODE" = "ref"', run)
        self.assertIn('"$TARGET" = "core"', run)

    def test_token_steps_are_repo_scoped_from_preflight_outputs(self) -> None:
        doc = _workflow()
        prepare = _job(doc, "prepare")
        work_token = _step(prepare, "Work token (artifact read)")
        self.assertEqual(
            work_token["with"]["repositories"],
            "${{ steps.coords.outputs.work_name }}",
        )
        target_token = _step(prepare, "Target token (contents read)")
        self.assertEqual(
            target_token["with"]["repositories"],
            "${{ steps.coords.outputs.target_name }}",
        )
        # Артефакт и --target-repo получают уже нормализованное имя.
        download = _step(prepare, "Download agent artifact")
        self.assertEqual(
            download["with"]["repository"], "${{ steps.coords.outputs.work_repo }}"
        )
        # F4: провал download не глотается (continue-on-error убран): ref-режим
        # скипается условием if, а в patch-режиме missing artifact честно валит
        # prepare — статус external/verify всё равно ставит доверенный job.
        self.assertNotIn("continue-on-error", download)
        self.assertNotEqual(download.get("if"), "")
        prepare_step = _step(prepare, "Prepare target checkout")
        self.assertIn(
            '"$TARGET_REPO_FULL"', prepare_step["run"]
        )
        self.assertEqual(
            prepare_step["env"]["TARGET_REPO_FULL"],
            "${{ steps.coords.outputs.target_repo }}",
        )

    def test_checks_job_has_no_secrets_or_token(self) -> None:
        # H2/H3: недоверенный код target'а не живёт в одном job'е с токеном.
        doc = _workflow()
        checks = _job(doc, "checks")
        text = yaml.safe_dump(checks, sort_keys=False)
        self.assertNotIn("secrets.", text)
        self.assertNotIn("TARGET_TOKEN", text)
        self.assertNotIn("create-github-app-token", text)
        self.assertNotIn("HEAD_SHA", text)
        for step in _steps(checks):
            self.assertFalse(
                _uses(step).startswith("actions/checkout@") and "token" in str(step),
                "checks job не должен получать токены",
            )
        run_step = _step(checks, "Run verification checks")
        self.assertIn("run-checks", run_step["run"])
        self.assertNotIn("head-sha", run_step["run"])
        # Скрипты и policy в checks job берутся из base checkout'а.
        checkout = next(s for s in _steps(checks) if _uses(s).startswith("actions/checkout@"))
        self.assertEqual(checkout["with"]["ref"], BASE_REF)

    def test_jobs_request_no_actions_permissions(self) -> None:
        # Межрепный artifact download идёт App-токеном
        # (permission-actions: read), а artifact upload/download внутри
        # прогона — runtime-токеном Actions. GITHUB_TOKEN не должен получать
        # actions: read/write ни в одном job'е, тем более в `checks` с
        # недоверенным кодом target'а.
        doc = _workflow()
        self.assertEqual(doc["permissions"], {"contents": "read"})
        for name, job in _jobs(doc).items():
            permissions = job.get("permissions") or {}
            self.assertNotIn("actions", permissions, f"{name}: actions не нужен")
        # Явный минимум для доверенных фаз: contents read (+ pull-requests
        # read в status для API-резолва head PR). В checks (код target'а)
        # write-прав нет вовсе.
        for name in ("prepare", "checks"):
            permissions = _job(doc, name).get("permissions") or {}
            self.assertEqual(set(permissions), {"contents"}, name)
            self.assertEqual(permissions["contents"], "read", name)
        status_permissions = _job(doc, "status").get("permissions") or {}
        self.assertEqual(
            status_permissions,
            {"contents": "read", "pull-requests": "read"},
        )

    def test_status_job_always_posts_and_owns_token(self) -> None:
        # V4/M2: failure ставится в любом терминальном исходе, токен создаётся
        # в самом status job'е (не в упавшем prepare).
        doc = _workflow()
        status = _job(doc, "status")
        self.assertEqual(sorted(status["needs"]), ["checks", "prepare"])
        # always() сохраняется для штатного пути; bootstrap-режим пропускает
        # status, потому что статус ставит legacy-прогон в prepare.
        self.assertIn("always()", status["if"])
        self.assertIn("needs.prepare.outputs.legacy", status["if"])
        token = _step(status, "Target token (statuses)")
        self.assertEqual(
            token["with"]["repositories"], "${{ steps.coords.outputs.target_name }}"
        )
        self.assertEqual(token["with"]["permission-statuses"], "write")
        post = _step(status, "Post external/verify status")
        self.assertIn("post-status", post["run"])
        self.assertIn('--fallback-head-sha-file "$RUNNER_TEMP/head-sha"', post["run"])
        # Координаты статуса идут только из доверенного env job'а.
        self.assertIn('--fallback-target-repo "$TARGET_REPO_FULL"', post["run"])
        # PR-номер передаётся, чтобы head брался из API, а событие сверялось.
        self.assertIn('--pull-request-number "${PR_NUMBER:-}"', post["run"])
        # Только файл fallback: обычного --head-sha argv нет.
        self.assertNotIn("--head-sha", post["run"])
        self.assertEqual(
            post["env"]["TARGET_TOKEN"], "${{ steps.target.outputs.token }}"
        )
        # Success разрешён только по доверенному результату checks job.
        self.assertEqual(
            post["env"]["CHECKS_RESULT"], "${{ needs.checks.result }}"
        )
        # Fallback SHA пишется в файл с узкими правами, не в argv.
        resolve = _step(status, "Resolve status coordinates")
        self.assertIn("umask 077", resolve["run"])
        self.assertIn('"$RUNNER_TEMP/head-sha"', resolve["run"])
        # Last-resort failure, если сам post-status упал; success он не ставит.
        fallback = _step(status, "Fallback failure status")
        self.assertEqual(fallback["if"], "failure()")
        self.assertIn("--head-sha-file", fallback["run"])
        self.assertNotIn("--head-sha ", fallback["run"])

    def test_status_job_resolves_pr_head_from_api(self) -> None:
        # Событие PR может устареть, а verify-report.json пишет недоверенный
        # checks job: head для статуса резолвится через API по номеру PR
        # read-only GITHUB_TOKEN'ом, App-токен в запрос не попадает.
        doc = _workflow()
        status = _job(doc, "status")
        env = status["env"]
        self.assertIn(
            "github.event.pull_request.number", env["PR_NUMBER"]
        )
        self.assertIn("github.event_name == 'pull_request'", env["PR_NUMBER"])
        self.assertEqual(env["GITHUB_TOKEN"], "${{ github.token }}")
        self.assertIn("pull-requests", status["permissions"])
        self.assertEqual(status["permissions"]["pull-requests"], "read")
        # App-токен статуса и GITHUB_TOKEN остаются разными вещами.
        post = _step(status, "Post external/verify status")
        self.assertEqual(
            post["env"]["TARGET_TOKEN"], "${{ steps.target.outputs.token }}"
        )

    def test_checks_budget_fits_job_timeout_with_reserve(self) -> None:
        # V7/M2: бюджет проверок ниже job timeout с резервом.
        doc = _workflow()
        checks = _job(doc, "checks")
        budget = int(checks["env"]["VERIFY_BUDGET_SECONDS"])
        timeout_seconds = int(checks["timeout-minutes"]) * 60
        self.assertGreaterEqual(timeout_seconds - budget, 300)

    def test_concurrency_is_keyed_by_target_and_head(self) -> None:
        concurrency = _workflow()["concurrency"]
        group = concurrency["group"]
        self.assertIn("target_repo", group)
        self.assertIn("head_sha", group)
        self.assertIn("github.event.pull_request.head.sha", group)
        self.assertIs(concurrency["cancel-in-progress"], False)

    def test_pip_is_invoked_through_python_m(self) -> None:
        # V6: `pip` из образа может быть привязан к другому интерпретатору.
        for job in _jobs(_workflow()).values():
            for step in _steps(job):
                run = str(step.get("run") or "")
                if "pip install" in run:
                    self.assertIn("python -m pip install", run)

    def test_actions_are_pinned_to_sha(self) -> None:
        for job in _jobs(_workflow()).values():
            for step in _steps(job):
                uses = _uses(step)
                if uses:
                    self.assertRegex(
                        uses,
                        r"^[^@]+@[0-9a-f]{40}$",
                        f"{step.get('name')}: action must be pinned to a SHA",
                    )

    def test_no_event_or_secret_interpolation_in_run_blocks(self) -> None:
        problems: list[str] = []
        for job in _jobs(_workflow()).values():
            for step in _steps(job):
                run = str(step.get("run") or "")
                for needle in (
                    "${{ inputs.",
                    "${{ github.event.inputs.",
                    "${{ github.event.client_payload",
                    "${{ github.event.pull_request",
                    "${{ steps.coords.outputs",
                    "secrets.",
                ):
                    if needle in run:
                        problems.append(f"{step.get('name')}: {needle}")
        self.assertEqual(
            problems,
            [],
            "события/inputs/секреты/outputs должны идти через env: "
            + "; ".join(problems),
        )

    def test_bootstrap_detects_legacy_cli_and_skips_split_jobs(self) -> None:
        # Workflow приходит из head, скрипты - из base. Пока split CLI не в
        # main, base legacy: prepare выполняет старый одношаговый путь, а
        # checks/status не дублируют работу.
        doc = _workflow()
        prepare = _job(doc, "prepare")
        cli = _step(prepare, "Detect base verify CLI")
        # Детект по списку подкоманд в --help: `prepare --help` выходит 0 и на
        # legacy-скрипте (argparse обрабатывает --help до ошибки).
        self.assertIn("verify.py --help", cli["run"])
        self.assertIn("grep -q 'run-checks'", cli["run"])
        self.assertIn('legacy=true', cli["run"])
        run = _step(prepare, "Prepare target checkout")["run"]
        self.assertIn('--head-sha "$HEAD_SHA"', run)
        self.assertIn('if [ "$LEGACY" = "true" ]', run)
        self.assertIn("needs.prepare.outputs.legacy", _job(doc, "checks")["if"])
        self.assertIn("needs.prepare.outputs.legacy", _job(doc, "status")["if"])
        # Bootstrap-токен с statuses: write создаётся только в legacy-ветке.
        token = _step(prepare, "Target token (statuses, bootstrap)")
        self.assertEqual(token["if"], "steps.cli.outputs.legacy == 'true'")
        self.assertEqual(token["with"]["permission-statuses"], "write")

    def test_required_verify_job_aggregates_split_result(self) -> None:
        # Branch protection требует check run "verify": после split его даёт
        # агрегирующий job, зелёный только при реальном external/verify=success.
        doc = _workflow()
        verify_job = _job(doc, "verify")
        self.assertEqual(sorted(verify_job["needs"]), ["checks", "prepare", "status"])
        self.assertEqual(verify_job["if"], "always()")
        run = verify_job["steps"][0]["run"]
        self.assertIn('[ "$PREPARE" = "success" ]', run)
        self.assertIn('[ "$CHECKS" = "success" ]', run)
        self.assertIn('[ "$STATUS" = "success" ]', run)
        self.assertIn('[ "$VERDICT" = "true" ]', run)
        self.assertIn('[ "$STATUS_POSTED" = "true" ]', run)
        # status публикует вердикт для агрегатора.
        self.assertIn(
            "steps.post.outputs.verify_ok", _job(doc, "status")["outputs"]["verdict"]
        )


class VerifyPreflightScriptTest(unittest.TestCase):
    """Функциональный контракт preflight (V1/V2/V3), без сети и токенов."""

    def _run(self, **overrides: str) -> tuple[subprocess.CompletedProcess, str]:
        script = _step(_job(_workflow(), "prepare"), "Preflight coordinates")["run"]
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "GITHUB_REPOSITORY_OWNER": "free-autonomy-harness",
            "EVENT_NAME": "repository_dispatch",
            "REPOSITORY": "free-autonomy-harness/fah-verify",
            "HEAD_REPO": "",
            "MODE": "patch",
            "TARGET": "core",
            "TARGET_REPO": "fah-core",
            "WORK_REPO": "fah-work",
            "RUN_ID": "123",
            "HEAD_SHA": "a" * 40,
        }
        env.update(overrides)
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "output"
            output.write_text("")
            env["GITHUB_OUTPUT"] = str(output)
            proc = subprocess.run(
                ["bash", "-e", "-o", "pipefail", "-c", script],
                env=env,
                text=True,
                capture_output=True,
            )
            return proc, output.read_text()

    def test_valid_dispatch_normalizes_bare_repos(self) -> None:
        proc, outputs = self._run()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("target_repo=free-autonomy-harness/fah-core", outputs)
        self.assertIn("target_name=fah-core", outputs)
        self.assertIn("work_repo=free-autonomy-harness/fah-work", outputs)
        self.assertIn("work_name=fah-work", outputs)
        self.assertIn(f"head_sha={'a' * 40}", outputs)

    def test_invalid_mode_fails(self) -> None:
        proc, _ = self._run(MODE="bogus")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("unsupported mode", proc.stderr)

    def test_invalid_head_sha_fails(self) -> None:
        for bad in ("abc", "A" * 40, ""):
            with self.subTest(sha=bad):
                proc, _ = self._run(HEAD_SHA=bad)
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn("head_sha", proc.stderr)

    def test_patch_mode_requires_work_repo_and_run_id(self) -> None:
        for overrides in ({"WORK_REPO": ""}, {"RUN_ID": ""}):
            with self.subTest(**overrides):
                proc, _ = self._run(**overrides)
                self.assertNotEqual(proc.returncode, 0)

    def test_fork_or_wrong_scope_pull_request_fails(self) -> None:
        base = dict(
            EVENT_NAME="pull_request",
            MODE="ref",
            TARGET="core",
            TARGET_REPO="free-autonomy-harness/fah-verify",
            HEAD_REPO="free-autonomy-harness/fah-verify",
        )
        proc, _ = self._run(**base)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        for overrides in (
            {"HEAD_REPO": "fork/repo"},
            {"TARGET_REPO": "free-autonomy-harness/other"},
            {"MODE": "patch"},
            {"TARGET": "fain"},
        ):
            with self.subTest(**overrides):
                proc, _ = self._run(**{**base, **overrides})
                self.assertNotEqual(proc.returncode, 0)


if __name__ == "__main__":
    unittest.main()
