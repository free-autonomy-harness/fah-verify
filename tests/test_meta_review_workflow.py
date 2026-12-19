"""Контракт workflow независимого meta-review.

Manual-channel включается только явным payload mode. Все значения payload
проходят через env; exact SHA извлекается без интерполяции в ``run``.
Reviewer App отделён от App merger'а, а token остаётся repo-scoped.
"""
from __future__ import annotations

import re
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "meta-review.yml"


def _workflow() -> dict:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8")) or {}


def _steps(doc: dict) -> list[dict]:
    return list((doc.get("jobs") or {}).get("review", {}).get("steps") or [])


def _step(doc: dict, name: str) -> dict:
    return next(step for step in _steps(doc) if step.get("name") == name)


def _executed_after_failure(doc: dict, failed_name: str) -> list[str]:
    """Шаги, которые Actions исполнит, если ``failed_name`` упадёт.

    Модель семантики: шаг без ``if`` идёт только при success() предыдущих,
    ``always()`` идёт независимо, но его output-условия проверяются по
    сценарию. Сценарий: Select review stream падает до записи lease_id, а
    Review PR не стартует, поэтому ``steps.stream.outputs.lease_id`` и
    ``steps.review.outputs.check_posted`` пусты.
    """
    scenario = {("stream", "lease_id"): "", ("review", "check_posted"): ""}
    executed: list[str] = []
    failed = False
    for step in _steps(doc):
        name = step.get("name")
        condition = str(step.get("if") or "")
        if failed:
            if "always()" not in condition:
                continue
            blocked = any(
                scenario.get((step_id, output), "") == expected
                for step_id, output, expected in re.findall(
                    r"steps\.(\w+)\.outputs\.(\w+) != '([^']*)'", condition
                )
            )
            if blocked:
                continue
        executed.append(name)
        if name == failed_name:
            failed = True
    return executed


class MetaReviewWorkflowTest(unittest.TestCase):
    def test_repository_dispatch_payload_is_extracted_through_env(self) -> None:
        doc = _workflow()
        triggers = doc.get("on", doc.get(True))
        self.assertIn("repository_dispatch", triggers)
        self.assertIn(
            "meta-review", triggers["repository_dispatch"]["types"]
        )

        resolve = _step(doc, "Resolve PR coordinates")
        env = resolve["env"]
        self.assertEqual(
            env["DISPATCH_REPO"],
            "${{ github.event.client_payload.repo || github.event.client_payload.work_repo }}",
        )
        self.assertEqual(
            env["DISPATCH_PR"],
            "${{ github.event.client_payload.pr || github.event.client_payload.pr_number }}",
        )
        self.assertEqual(
            env["DISPATCH_SHA"],
            "${{ github.event.client_payload.head_sha || github.event.client_payload.sha }}",
        )
        self.assertEqual(
            env["DISPATCH_MODE"], "${{ github.event.client_payload.mode }}"
        )
        self.assertEqual(
            env["DISPATCH_CHANNEL_ID"],
            "${{ github.event.client_payload.channel_id }}",
        )
        self.assertEqual(
            env["DISPATCH_ISSUE_REPO"],
            "${{ github.event.client_payload.issue_repo }}",
        )
        self.assertEqual(
            env["DISPATCH_ISSUE_NUMBER"],
            "${{ github.event.client_payload.issue_number }}",
        )

        review = _step(doc, "Review PR")
        self.assertEqual(review["env"]["HEAD_SHA"], "${{ steps.pr.outputs.sha }}")
        self.assertEqual(review["env"]["MODE"], "${{ steps.pr.outputs.mode }}")
        self.assertEqual(
            review["env"]["CHANNEL_ID"], "${{ steps.pr.outputs.channel_id }}"
        )
        self.assertIn('--mode "$MODE"', review["run"])
        self.assertIn('--channel-id "$CHANNEL_ID"', review["run"])
        self.assertIn('--issue-repo "$ISSUE_REPO"', review["run"])
        self.assertIn('--issue-number "$ISSUE_NUMBER"', review["run"])

    def test_payload_is_not_interpolated_into_run_blocks(self) -> None:
        doc = _workflow()
        for step in _steps(doc):
            run = str(step.get("run") or "")
            self.assertNotIn("${{ github.event.client_payload", run)
            self.assertNotIn("${{ inputs.", run)
            self.assertNotIn("${{ github.event.inputs.", run)

    def test_review_stream_selection_step_contract(self) -> None:
        """Схема потоков владельца: lease-резервирование свободного потока."""
        doc = _workflow()
        # checks:write — lease check run на anchor-коммите fah-verify;
        # lease-код работает только с check-runs API, actions:read не нужен.
        # Токен reviewer App эти права не получает.
        permissions = doc["permissions"]
        self.assertEqual(permissions["contents"], "read")
        self.assertNotIn("actions", permissions)
        self.assertEqual(permissions["checks"], "write")

        stream_step = _step(doc, "Select review stream")
        env = stream_step["env"]
        self.assertEqual(env["RUNS_REPO"], "${{ github.repository }}")
        # Токен — собственный GITHUB_TOKEN fah-verify, не App и не секреты.
        self.assertEqual(env["GH_TOKEN"], "${{ github.token }}")
        self.assertEqual(
            env["PAYLOAD_STREAM"], "${{ steps.pr.outputs.stream }}"
        )
        run = stream_step["run"]
        # Выбор — через lease-скрипт (единый источник правды потоков);
        # низкоуровневой возни с curl/jq в шаге нет.
        self.assertIn("python scripts/stream_lease.py acquire", run)
        self.assertIn("--payload-stream", run)
        self.assertIn("--run-id", run)
        # Никаких shared-потоков и count-аппроксимаций в шаге.
        self.assertNotIn("stream_shared", run)
        self.assertNotIn("active_others", run)

        # Освобождение lease после ревью — always(), по lease_id.
        release = _step(doc, "Release review stream lease")
        self.assertIn("always()", str(release["if"]))
        self.assertEqual(
            release["env"]["LEASE_ID"], "${{ steps.stream.outputs.lease_id }}"
        )
        self.assertIn("python scripts/stream_lease.py release", release["run"])

        review = _step(doc, "Review PR")
        self.assertEqual(
            review["env"]["STREAM"], "${{ steps.stream.outputs.stream }}"
        )
        self.assertEqual(
            review["env"]["FALLBACK_STREAMS"],
            "${{ steps.stream.outputs.fallback_streams }}",
        )
        self.assertIn('--stream "$STREAM"', review["run"])
        self.assertIn('--fallback-streams "$FALLBACK_STREAMS"', review["run"])

    def test_release_stream_lease_runs_after_review(self) -> None:
        """Release lease — в КОНЦЕ job, после ревью и upload.

        Иначе lease освобождается до ревью и взаимного исключения потоков
        нет (P0 ревью T43). Проверяем именно порядок шагов, а не только
        наличие release-шага.
        """
        doc = _workflow()
        names = [step.get("name") for step in _steps(doc)]
        release = names.index("Release review stream lease")
        self.assertGreater(
            release, names.index("Select review stream")
        )
        self.assertGreater(release, names.index("Review PR"))
        self.assertGreater(release, names.index("Fallback failure check run"))
        self.assertGreater(release, names.index("Upload meta-review report"))
        # Последний шаг job: lease не может освободиться, пока идёт ревью.
        self.assertEqual(release, len(names) - 1)

    def test_capacity_exhaustion_fails_closed_to_fallback_check(self) -> None:
        """Исчерпание потоков: шаг падает → fallback failure check run."""
        doc = _workflow()
        fallback = _step(doc, "Fallback failure check run")
        # always() + check_posted != true: capacity-ошибка выбора потока
        # даёт явный unavailable check run на exact SHA (никаких approve).
        self.assertIn("always()", str(fallback["if"]))
        self.assertIn("steps.review.outputs.check_posted != 'true'", str(fallback["if"]))
        self.assertIn("reviewer unavailable: meta-review did not complete", fallback["run"])

    def test_stream_selection_failure_still_publishes_failure_check(self) -> None:
        """Сбой Select не оставляет merger без failure check (P0 ревью T43).

        Если Select review stream падает (capacity exhausted или ошибка
        lease API), Fallback failure check run обязан всё равно
        опубликовать unavailable check run на exact SHA. Для этого
        Reviewer App token должен быть выпущен ДО Select: иначе шаг
        пропускается и GH_TOKEN fallback'а пуст, а merger ждёт таймаут.
        Проверяем исход по графу шагов, а не только статический текст.
        """
        doc = _workflow()
        executed = _executed_after_failure(doc, "Select review stream")
        self.assertIn("Reviewer App token", executed)
        self.assertIn("Fallback failure check run", executed)
        self.assertLess(
            executed.index("Reviewer App token"),
            executed.index("Fallback failure check run"),
        )
        # Fallback публикует именно токеном уже исполненного шага token.
        fallback = _step(doc, "Fallback failure check run")
        self.assertEqual(
            fallback["env"]["GH_TOKEN"], "${{ steps.work.outputs.token }}"
        )
        # Фикс — перестановка, а не always() на выпуске токена: при сбое
        # preflight токен по-прежнему не выдаётся.
        self.assertNotIn(
            "always()", str(_step(doc, "Reviewer App token").get("if") or "")
        )

    def test_review_stream_payload_flows_through_env(self) -> None:
        """Payload stream/fallback_streams идут через env без интерполяции."""
        doc = _workflow()
        resolve = _step(doc, "Resolve PR coordinates")
        env = resolve["env"]
        self.assertEqual(
            env["DISPATCH_STREAM"],
            "${{ github.event.client_payload.stream }}",
        )
        self.assertEqual(
            env["DISPATCH_FALLBACK_STREAMS"],
            "${{ github.event.client_payload.fallback_streams }}",
        )
        self.assertEqual(env["MANUAL_STREAM"], "${{ inputs.stream }}")
        self.assertEqual(
            env["MANUAL_FALLBACK_STREAMS"], "${{ inputs.fallback_streams }}"
        )
        triggers = doc.get("on", doc.get(True))
        inputs = triggers["workflow_dispatch"]["inputs"]
        self.assertIn("stream", inputs)
        self.assertIn("fallback_streams", inputs)

    def test_single_shared_review_api_key_comment(self) -> None:
        """Один NVIDIA API key на все потоки: ключ ревьюера не от агента."""
        text = WORKFLOW.read_text(encoding="utf-8")
        self.assertIn("REVIEW_API_KEY", text)
        # Ключи агента/мерджера в ревьюере не используются.
        self.assertNotIn("AGENT_API_KEY", text)
        self.assertNotIn("MANAGE_APP_PRIVATE_KEY", text)

    def test_default_repo_uses_fah_work_after_rename(self) -> None:
        doc = _workflow()
        triggers = doc.get("on", doc.get(True))
        repo_input = triggers["workflow_dispatch"]["inputs"]["repo"]
        self.assertEqual(
            repo_input["default"],
            "free-autonomy-harness/fah-work",
        )
        resolve = _step(doc, "Resolve PR coordinates")
        self.assertIn(
            'repo="free-autonomy-harness/fah-work"',
            resolve["run"],
        )

    def test_manual_channel_requires_exact_sha_and_strict_channel(self) -> None:
        doc = _workflow()
        resolve = _step(doc, "Resolve PR coordinates")
        run = resolve["run"]
        self.assertIn('"$mode" = "manual-channel"', run)
        self.assertIn('^[0-9a-f]{40}$', run)
        self.assertIn("^[a-z0-9]([a-z0-9._-]{0,62}[a-z0-9])?$", run)
        self.assertIn("issue context requires issue_repo and issue_number", run)

    def test_failure_fallback_uses_exact_dispatched_sha(self) -> None:
        doc = _workflow()
        fallback = _step(doc, "Fallback failure check run")
        self.assertIn("always()", str(fallback["if"]))
        self.assertEqual(
            fallback["env"]["HEAD_SHA"], "${{ steps.pr.outputs.sha }}"
        )
        self.assertIn("--post-failure", fallback["run"])
        self.assertIn('--head-sha "$HEAD_SHA"', fallback["run"])
        self.assertIn("--mode \"$MODE\"", fallback["run"])

    def test_reviewer_app_is_separate_from_manager_app(self) -> None:
        text = WORKFLOW.read_text(encoding="utf-8")
        self.assertNotIn("MANAGE_APP_ID", text)
        self.assertNotIn("MANAGE_APP_PRIVATE_KEY", text)
        # Id — только REVIEWER_APP_ID, без fallback на организационный
        # APP_ID. Приватный ключ — существующий организационный
        # APP_PRIVATE_KEY (ключ reviewer App); отдельный секрет не нужен,
        # от подмены защищает pin id (preflight + GET /app ниже).
        self.assertNotIn("secrets.APP_ID", text)
        self.assertNotIn("REVIEWER_APP_PRIVATE_KEY", text)
        self.assertIn("secrets.APP_PRIVATE_KEY", text)

        doc = _workflow()
        token = _step(doc, "Reviewer App token")
        with_values = token["with"]
        self.assertEqual(
            with_values["app-id"],
            "${{ secrets.REVIEWER_APP_ID }}",
        )
        self.assertEqual(
            with_values["private-key"],
            "${{ secrets.APP_PRIVATE_KEY }}",
        )
        self.assertEqual(
            with_values["repositories"], "${{ steps.pr.outputs.repositories }}"
        )
        self.assertEqual(with_values["permission-contents"], "read")
        self.assertEqual(with_values["permission-checks"], "write")
        self.assertEqual(with_values["permission-issues"], "read")
        self.assertEqual(with_values["permission-pull-requests"], "write")

    def test_reviewer_token_identity_is_verified_after_issue(self) -> None:
        doc = _workflow()
        steps = _steps(doc)
        names = [step.get("name") for step in steps]
        identity_step = _step(doc, "Verify reviewer App token identity")

        self.assertLess(
            names.index("Reviewer App token"),
            names.index("Verify reviewer App token identity"),
            "identity-check обязан идти после выпуска токена",
        )
        self.assertLess(
            names.index("Verify reviewer App token identity"),
            names.index("Review PR"),
            "identity-check обязан блокировать review при несовпадении",
        )
        self.assertLess(
            names.index("Verify reviewer App token identity"),
            names.index("Fallback failure check run"),
            "fallback failure check остаётся страховкой после identity-check",
        )
        self.assertNotIn("always()", str(identity_step.get("if") or ""))

        env = identity_step["env"]
        self.assertEqual(
            env["EXPECTED_APP_ID"], "${{ vars.EXPECTED_REVIEWER_APP_ID }}"
        )
        self.assertEqual(
            env["APP_PRIVATE_KEY"],
            "${{ secrets.APP_PRIVATE_KEY }}",
        )
        # Выпущенный installation-токен для /app больше не используется.
        self.assertNotIn("GH_TOKEN", env)

        run = identity_step["run"]
        self.assertEqual(run.strip(), "python scripts/reviewer_app_identity.py")
        self.assertNotIn("${{", run)

        # Логика шага живёт в скрипте-помощнике: RS256 JWT из приватного
        # ключа (openssl subprocess, без новых зависимостей), GET /app,
        # сверка id; несуществующего /installation больше нет нигде.
        script = (ROOT / "scripts" / "reviewer_app_identity.py").read_text(
            encoding="utf-8"
        )
        self.assertIn("https://api.github.com/app", script)
        self.assertNotIn("api.github.com/installation", script)
        self.assertNotIn("/installation", script)
        self.assertIn("RS256", script)
        self.assertIn("openssl", script)
        self.assertIn("dgst", script)
        # Ключ читается из env APP_PRIVATE_KEY (существующий организационный
        # секрет reviewer App); выделенного секрета больше нет.
        self.assertIn('os.environ.get("APP_PRIVATE_KEY"', script)
        self.assertNotIn("REVIEWER_APP_PRIVATE_KEY", script)
        # В лог — только постоянные строки match/mismatch: ни id, ни ключ,
        # ни JWT, ни payload в print-выводе не участвуют.
        print_lines = [line for line in script.splitlines() if "print(" in line]
        self.assertTrue(print_lines)
        for line in print_lines:
            self.assertNotIn("expected", line)
            self.assertNotIn("actual", line)
            self.assertNotIn("payload", line)
            self.assertNotIn("os.environ", line)
            self.assertNotIn("{token}", line)
            self.assertNotIn("jwt_token", line)
            self.assertNotIn("private_key", line)

        # Fallback failure check по-прежнему fail-closed: always() +
        # публикация failure, если review не отчитался (в т.ч. упал
        # на identity-check до Review PR).
        fallback = _step(doc, "Fallback failure check run")
        self.assertIn("always()", str(fallback["if"]))
        self.assertIn("steps.review.outputs.check_posted", str(fallback["if"]))
        self.assertEqual(
            fallback["env"]["GH_TOKEN"], "${{ steps.work.outputs.token }}"
        )

    def test_review_pr_env_pins_qualitative_model_chain_defaults(self) -> None:
        doc = _workflow()
        review = _step(doc, "Review PR")
        env = review["env"]
        self.assertEqual(
            env["REVIEW_MODEL"],
            "${{ vars.REVIEW_MODEL || 'minimaxai/minimax-m3.1-flash' }}",
        )
        self.assertEqual(env["REVIEW_FALLBACK_MODELS"], "z-ai/glm-5.3-flash")
        self.assertEqual(env["REVIEW_MAX_ATTEMPTS"], "2")
        self.assertEqual(env["REVIEW_BUDGET_SECONDS"], "2100")
        self.assertEqual(env["REVIEW_LLM_TIMEOUT"], "900")
        self.assertEqual(env["REVIEW_PUBLISH_RESERVE_SECONDS"], "60")

    def test_review_budget_fits_job_timeout_and_lease_ttl(self) -> None:
        """Бюджет ревью укладывается в timeout job'а, а job — в lease TTL.

        Арифметика бюджета (``_run_attempt_chain``): timeout попытки =
        min(llm_timeout, remaining - reserve), reserve = 60s, цепочка
        останавливается при remaining < 60s. ``LEASE_TTL_SECONDS = 2700``
        объявлен в ``scripts/review_streams.py`` (PR #20); здесь TTL
        зафиксирован контрактом, потому что workflow-тесты не импортируют
        review-скрипты.
        """
        doc = _workflow()
        job_timeout = int(doc["jobs"]["review"]["timeout-minutes"]) * 60
        env = _step(doc, "Review PR")["env"]
        budget = int(env["REVIEW_BUDGET_SECONDS"])
        llm_timeout = int(env["REVIEW_LLM_TIMEOUT"])
        reserve = int(env["REVIEW_PUBLISH_RESERVE_SECONDS"])
        lease_ttl = 2700

        # Резерв публикации и минимум на одну попытку помещаются в бюджет.
        self.assertLessEqual(budget + reserve, job_timeout)
        self.assertLessEqual(llm_timeout, budget - reserve)
        # Две полные попытки (primary + fallback) без «огрызка» второй модели.
        self.assertLessEqual(2 * llm_timeout, budget - reserve)
        # Post-review шаги (failure check run, summary, release lease) ~300s:
        # даже в худшем случае job не переживает свой lease.
        self.assertLessEqual(job_timeout + 300, lease_ttl)

    def test_manual_workflow_input_cannot_enable_mode_by_branch(self) -> None:
        doc = _workflow()
        triggers = doc.get("on", doc.get(True))
        inputs = triggers["workflow_dispatch"]["inputs"]
        self.assertEqual(inputs["mode"]["options"], ["auto", "manual-channel"])
        self.assertEqual(inputs["mode"]["default"], "auto")
        self.assertEqual(inputs["channel_id"]["default"], "")


if __name__ == "__main__":
    unittest.main()
