"""Контракт workflow независимого meta-review.

Manual-channel включается только явным payload mode. Все значения payload
проходят через env; exact SHA извлекается без интерполяции в ``run``.
Reviewer App отделён от App merger'а, а token остаётся repo-scoped.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "meta-review.yml"

sys.path.insert(0, str(ROOT / "scripts"))
import meta_review  # noqa: E402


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
    def test_only_dispatch_triggers_no_pull_request(self) -> None:
        # H1/M8: pull_request исполнял код PR с reviewer App token и
        # REVIEW_API_KEY, а meta-edit триггер был мёртв (snapshot из base
        # fah-verify). Остаются только явные dispatch-пути.
        doc = _workflow()
        triggers = doc.get("on", doc.get(True))
        self.assertNotIn("pull_request", triggers)
        self.assertNotIn("pull_request_target", triggers)
        self.assertEqual(triggers["repository_dispatch"]["types"], ["meta-review"])
        self.assertIn("workflow_dispatch", triggers)
        text = WORKFLOW.read_text(encoding="utf-8")
        self.assertNotIn("github.event.pull_request", text)
        self.assertNotIn("github.event.label", text)
        # Dispatch исполняет скрипты только из default branch, не из
        # произвольно выбранного ref.
        checkout = next(
            step
            for step in _steps(doc)
            if str(step.get("uses") or "").startswith("actions/checkout@")
        )
        self.assertEqual(
            checkout["with"]["ref"],
            "${{ github.event.repository.default_branch }}",
        )

    def test_review_key_and_model_do_not_fall_back(self) -> None:
        # Второй M2: ключ ревьюера не подменяется ключом агента. Reviewer-
        # ключ приходит по имени из декларативной цепочки селектора.
        review = _step(_workflow(), "Review PR")
        env = review["env"]
        self.assertEqual(
            env["REVIEW_API_KEY"], "${{ secrets[steps.review-key.outputs.name] }}"
        )
        self.assertNotIn("NVIDIA_API_KEY", env["REVIEW_API_KEY"])
        # Q1 (base/нечётные) не передаётся нигде: service-очередь без Q1-fallback.
        text = WORKFLOW.read_text(encoding="utf-8")
        self.assertNotRegex(text, r"secrets\.NVIDIA_API_KEY(?!_)")
        # M12: legacy-дефолт модели — стабильная Nemotron (владелец
        # 2026-12-22), не Kimi. Потоковые модели живут в fah.config.yml.
        self.assertEqual(
            env["REVIEW_MODEL"],
            "${{ vars.REVIEW_MODEL || 'nvidia/nemotron-3-ultra-550b-a55b' }}",
        )
        self.assertNotIn("kimi", env["REVIEW_MODEL"])

    def test_preflight_also_checks_private_key(self) -> None:
        # Второй M3: preflight проверяет и приватный ключ App. Main-архитектура:
        # ключ читается из APP_PRIVATE_KEY, а identity после выпуска токена
        # дополнительно сверяется с EXPECTED_REVIEWER_APP_ID.
        preflight = _step(_workflow(), "Preflight reviewer App identity")
        env = preflight["env"]
        self.assertEqual(env["APP_PRIVATE_KEY"], "${{ secrets.APP_PRIVATE_KEY }}")
        self.assertIn('[ -z "$APP_PRIVATE_KEY" ]', preflight["run"])
        identity = _step(_workflow(), "Verify reviewer App token identity")
        self.assertIn("reviewer_app_identity.py", identity["run"])

    def test_concurrency_includes_repo_and_pr(self) -> None:
        # Второй M5: группа сериализует один PR, а не случайные run_id.
        concurrency = _workflow()["concurrency"]
        group = concurrency["group"]
        self.assertIn("github.event.client_payload.pr", group)
        self.assertIn("inputs.pr", group)
        self.assertIn("github.event.client_payload.repo", group)
        self.assertIs(concurrency["cancel-in-progress"], False)

    def test_resolve_validates_before_writing_outputs(self) -> None:
        # Второй M6/M7: строгая валидация и безопасная запись GITHUB_OUTPUT;
        # пустой scope (токен на всю installation) запрещён.
        run = _step(_workflow(), "Resolve PR coordinates")["run"]
        self.assertIn('case "$pr" in', run)
        self.assertIn("*[!0-9]*", run)
        self.assertIn("^[0-9a-f]{40}$", run)  # sha для всех режимов
        self.assertIn("^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$", run)
        self.assertIn("repo must not contain '..'", run)
        self.assertIn("refusing to create an App token with an empty repository scope", run)
        self.assertIn("printf 'repo=%s\\n'", run)
        self.assertNotIn('echo "repo=$repo" >> "$GITHUB_OUTPUT"', run)

    def test_actions_are_pinned_to_sha(self) -> None:
        # C2: pinned SHA вместо мутабельного тега, особенно у meta-review
        # с приватным ключом App.
        for step in _steps(_workflow()):
            uses = str(step.get("uses") or "")
            if not uses:
                continue
            self.assertRegex(
                uses,
                r"^[^@]+@[0-9a-f]{40}$",
                f"{step.get('name')}: action must be pinned to a commit SHA",
            )

    def test_harness2_report_wiring_contract(self) -> None:
        """Harness² meta-review report: fah-shell reader после upload результата.

        Шаги отчёта идут строго после «Upload meta-review report»:
        checkout fah-shell по закреплённому SHA (owner из
        github.repository_owner, без токена), запуск чистого reader'а с
        continue-on-error, добавление markdown в summary и upload
        артефакта meta-review-report. Сбой отчёта не роняет job и не
        маскирует вердикт.
        """
        doc = _workflow()
        steps = _steps(doc)
        names = [step.get("name") for step in steps]
        upload_result = names.index("Upload meta-review report")
        checkout_name = "Checkout fah-shell meta-review report"
        build_name = "Build meta-review report"
        summary_name = "Append meta-review report to summary"
        upload_name = "Upload Harness2 meta-review report"
        for name in (checkout_name, build_name, summary_name, upload_name):
            self.assertIn(name, names)
        order = [
            upload_result,
            names.index(checkout_name),
            names.index(build_name),
            names.index(summary_name),
            names.index(upload_name),
        ]
        self.assertEqual(order, sorted(order))
        self.assertEqual(len(order), len(set(order)))

        checkout = _step(doc, checkout_name)
        with_values = checkout["with"]
        self.assertEqual(
            with_values["repository"],
            "${{ format('{0}/fah-shell', github.repository_owner) }}",
        )
        # Пин fah-shell main (контракт candidate/meta-review report):
        # exact 40-hex SHA, а не ветка/тег.
        self.assertRegex(with_values["ref"], r"^[0-9a-f]{40}$")
        self.assertEqual(
            with_values["ref"], "c46220ee1a94cb3619acda31d0e5c3885c96545d"
        )
        self.assertEqual(with_values["path"], "fah-shell-report")
        self.assertIs(with_values["persist-credentials"], False)
        self.assertNotIn("token", with_values)
        self.assertTrue(checkout["continue-on-error"])
        self.assertIn("always()", checkout["if"])
        self.assertIn("hashFiles('meta-review-result.json')", checkout["if"])
        self.assertNotIn("secrets.", json.dumps(checkout))

        build = _step(doc, build_name)
        self.assertIs(build["continue-on-error"], True)
        self.assertIn("always()", build["if"])
        self.assertIn("hashFiles('meta-review-result.json')", build["if"])
        run = build["run"]
        self.assertIn(
            "python3 fah-shell-report/scripts/meta_review_report.py", run
        )
        self.assertIn("--result meta-review-result.json", run)
        self.assertIn("--out out/meta-review-report", run)
        self.assertIn("::warning::", run)
        self.assertIn("fah-shell-report/scripts/meta_review_report.py", run)
        self.assertNotIn("secrets.", json.dumps(build))
        self.assertNotIn("${{", run)

        summary = _step(doc, summary_name)
        self.assertIn("always()", summary["if"])
        self.assertIn("out/meta-review-report/meta_review_report.md", summary["run"])
        self.assertIn("GITHUB_STEP_SUMMARY", summary["run"])
        self.assertIn("[ -f ", summary["run"])
        self.assertNotIn("secrets.", json.dumps(summary))

        upload = _step(doc, upload_name)
        self.assertIn("always()", upload["if"])
        # Тот же закреплённый upload-artifact, что у остальных артефактов.
        self.assertEqual(
            upload["uses"], _step(doc, "Upload meta-review report")["uses"]
        )
        upload_with = upload["with"]
        self.assertEqual(upload_with["name"], "meta-review-report")
        self.assertIn("out/meta-review-report/", upload_with["path"])
        self.assertEqual(upload_with["if-no-files-found"], "ignore")

        # Корневой checkout (default branch) остаётся первым и единственным
        # checkout'ом fah-verify; вложенный fah-shell не перекрывает его.
        root_checkout = next(
            step
            for step in steps
            if str(step.get("uses") or "").startswith("actions/checkout@")
        )
        self.assertEqual(
            root_checkout["with"]["ref"],
            "${{ github.event.repository.default_branch }}",
        )
        checkouts = [
            step
            for step in steps
            if str(step.get("uses") or "").startswith("actions/checkout@")
        ]
        self.assertEqual(len(checkouts), 2)
        self.assertEqual(checkouts[1]["with"]["path"], "fah-shell-report")

        # Шаги отчёта не трогают вердикт: verdict/task-шаги не изменены
        # порядком и остаются после отчёта.
        self.assertLess(
            names.index(upload_name), names.index("Read meta-review verdict")
        )
        # Хвост job'а: release lease, затем advisory wake merge-train
        # (lease освобождается до сетевого вызова wake'а).
        self.assertEqual(
            names[-4:],
            [
                "Release review stream lease",
                "Prepare train wake",
                "Train wake App token",
                "Wake merge-train",
            ],
        )

    def test_summary_parsing_cannot_fail_job(self) -> None:
        # Второй M11: парсинг отчёта в summary обёрнут в try/except.
        summary = _step(_workflow(), "Job summary")
        self.assertIn("try:", summary["run"])
        self.assertIn("except Exception", summary["run"])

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
        # Bounded retry capacity: бюджет ~10 минут с backoff передаётся
        # в скрипт, а не крутится tight-loop в shell.
        self.assertEqual(env["WAIT_SECONDS"], "600")
        self.assertEqual(env["WAIT_INITIAL_SECONDS"], "15")
        self.assertEqual(env["WAIT_MAX_SECONDS"], "120")
        self.assertIn('--wait-seconds "$WAIT_SECONDS"', run)
        self.assertIn('--wait-initial "$WAIT_INITIAL_SECONDS"', run)
        self.assertIn('--wait-max "$WAIT_MAX_SECONDS"', run)
        # Никаких shared-потоков и count-аппроксимаций в шаге.
        self.assertNotIn("stream_shared", run)
        self.assertNotIn("active_others", run)
        # Ожидание не перехватывает чужой lease силой.
        for forbidden in ("--force-release", "steal", "release-stream"):
            self.assertNotIn(forbidden, run)

        # Бюджет ревью уменьшается на фактическое ожидание (пол 1320s):
        # ожидание не растягивает job сверх timeout.
        budget = _step(doc, "Fit review budget to lease wait")
        self.assertEqual(
            budget["env"]["WAITED_SECONDS"],
            "${{ steps.stream.outputs.waited_seconds }}",
        )
        self.assertEqual(budget["env"]["REVIEW_BUDGET_SECONDS"], "1800")
        self.assertEqual(budget["env"]["REVIEW_MIN_BUDGET_SECONDS"], "1320")
        names = [step.get("name") for step in _steps(doc)]
        self.assertLess(
            names.index("Select review stream"), names.index("Fit review budget to lease wait")
        )
        self.assertLess(
            names.index("Fit review budget to lease wait"), names.index("Review PR")
        )
        self.assertEqual(
            _step(doc, "Review PR")["env"]["REVIEW_BUDGET_SECONDS"],
            "${{ steps.budget.outputs.review_budget_seconds }}",
        )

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

    def test_pyyaml_installed_before_stream_lease(self) -> None:
        """P0 outage: stream_lease.py читает fah.config.yml через PyYAML.

        review_streams.load_config импортирует yaml лениво; без установки
        зависимости Select review stream падал с exit 2 («PyYAML is
        required to read fah.config.yml»), и каждый meta-review уходил в
        unavailable. Установка обязана идти ДО acquire-шага.
        """
        doc = _workflow()
        steps = _steps(doc)
        names = [step.get("name") for step in steps]
        stream_index = names.index("Select review stream")
        installs = [
            (index, step)
            for index, step in enumerate(steps)
            if "pip install" in str(step.get("run") or "")
        ]
        self.assertTrue(installs, "meta-review: no pip install before stream lease")
        install_index, install = installs[0]
        self.assertLess(install_index, stream_index)
        run = install["run"]
        # Пин версии: либо requirements.txt (PyYAML>=6.0,<7), либо явный
        # диапазон из текста ошибки.
        if "requirements.txt" in run:
            requirements = (ROOT / "requirements.txt").read_text(encoding="utf-8")
            self.assertIn("PyYAML>=6.0,<7", requirements)
        else:
            self.assertIn("PyYAML>=6.0,<7", run)

    def test_reuse_step_contract(self) -> None:
        """T133 PR-V1: reuse-check идёт до потока/ключа, с App-токеном."""
        doc = _workflow()
        names = [step.get("name") for step in _steps(doc)]
        reuse = _step(doc, "Reuse completed meta-review")
        self.assertEqual(reuse["id"], "reuse")
        # Ручной dispatch -- тест-путь: reuse его не пропускает.
        self.assertIn(
            "github.event_name != 'workflow_dispatch'", str(reuse.get("if"))
        )
        # App-токен уже выпущен и сверен; поток/ключ ещё не тронуты.
        self.assertLess(
            names.index("Verify reviewer App token identity"),
            names.index("Reuse completed meta-review"),
        )
        self.assertLess(
            names.index("Reuse completed meta-review"),
            names.index("Select review stream"),
        )
        self.assertLess(
            names.index("Reuse completed meta-review"),
            names.index("Select reviewer key (declarative chain)"),
        )
        env = reuse["env"]
        # Чтение check runs PR-репозитория -- только App-токеном ревьюера.
        self.assertEqual(env["GH_TOKEN"], "${{ steps.work.outputs.token }}")
        self.assertEqual(env["REPO"], "${{ steps.pr.outputs.repo }}")
        self.assertEqual(env["PR"], "${{ steps.pr.outputs.pr }}")
        self.assertEqual(env["VERIFY_REPO"], "${{ github.repository }}")
        self.assertEqual(
            env["REVIEWER_APP_ID"], "${{ vars.EXPECTED_REVIEWER_APP_ID }}"
        )
        # В env только выражения/имена, никаких секретов-значений.
        self.assertNotIn("secrets.", json.dumps(reuse))
        run = reuse["run"]
        self.assertIn("python scripts/meta_review.py", run)
        for flag in (
            "--skip-existing",
            "--check-only",
            "--verify-repo",
            "--reviewer-app-id",
        ):
            self.assertIn(flag, run)
        # Exact SHA из payload передаётся, только если он есть.
        self.assertIn('args+=(--head-sha "$HEAD_SHA")', run)

    def test_reuse_skip_gates_stream_key_and_fallback(self) -> None:
        """При skip=true поток/ключ/ревью не запускаются, fallback молчит."""
        doc = _workflow()
        for name in (
            "Install review dependencies",
            "Select reviewer key (declarative chain)",
            "Select review stream",
            "Fit review budget to lease wait",
            "Review PR",
        ):
            self.assertIn(
                "steps.reuse.outputs.skip != 'true'",
                str(_step(doc, name).get("if")),
                name,
            )
        fallback = str(_step(doc, "Fallback failure check run").get("if"))
        self.assertIn("always()", fallback)
        self.assertIn("steps.reuse.outputs.skip != 'true'", fallback)

    def test_reuse_skip_is_success_noop(self) -> None:
        """Сценарий skip=true: ни ревью, ни failure check run не исполняются."""
        doc = _workflow()
        executed = [
            step.get("name")
            for step in _steps(doc)
            if "steps.reuse.outputs.skip != 'true'"
            not in str(step.get("if") or "")
        ]
        self.assertNotIn("Review PR", executed)
        self.assertNotIn("Fallback failure check run", executed)
        self.assertNotIn("Select review stream", executed)
        # Always-шаги остаются и не публикуют failure: lease/verdict пусты,
        # release гейтится lease_id, task-шаги -- reject.
        self.assertIn("Job summary", executed)
        release = _step(doc, "Release review stream lease")
        self.assertIn("steps.stream.outputs.lease_id != ''", str(release["if"]))
        summary = _step(doc, "Job summary")
        self.assertEqual(
            summary["env"]["REUSE_SKIP"], "${{ steps.reuse.outputs.skip }}"
        )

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
        # Lease освобождается до advisory wake-шагов merge-train: поток не
        # держится на время сетевого вызова wake'а. После release остаются
        # только wake-шаги (Prepare -> token -> Wake).
        self.assertEqual(
            names[release:],
            [
                "Release review stream lease",
                "Prepare train wake",
                "Train wake App token",
                "Wake merge-train",
            ],
        )

    def test_train_wake_contract(self) -> None:
        """Post-verdict wake merge-train: advisory, отдельный токен, env-only."""
        doc = _workflow()
        steps = _steps(doc)
        names = [step.get("name") for step in steps]

        prepare = _step(doc, "Prepare train wake")
        token = _step(doc, "Train wake App token")
        wake = _step(doc, "Wake merge-train")

        # Порядок: verdict/lease уже позади, wake — после release lease.
        order = [
            names.index("Release review stream lease"),
            names.index("Prepare train wake"),
            names.index("Train wake App token"),
            names.index("Wake merge-train"),
        ]
        self.assertEqual(order, sorted(order))
        self.assertEqual(order[-1], len(names) - 1)

        # Prepare: always(), запускает скрипт с координатами из env
        # (никакой интерполяции payload в run), без секретов в run.
        self.assertIn("always()", str(prepare.get("if")))
        self.assertEqual(prepare["env"]["WAKE_APP_ID"], "${{ secrets.APP_ID }}")
        self.assertEqual(
            prepare["env"]["WAKE_REPO"], "${{ steps.pr.outputs.repo }}"
        )
        self.assertEqual(prepare["env"]["WAKE_PR"], "${{ steps.pr.outputs.pr }}")
        self.assertEqual(prepare["env"]["WAKE_SHA"], "${{ steps.pr.outputs.sha }}")
        self.assertEqual(
            prepare["env"]["WAKE_TARGET_REPO"], "${{ vars.HARNESS_MANAGE_REPO }}"
        )
        self.assertEqual(
            wake["env"]["WAKE_TARGET_REPO"], "${{ vars.HARNESS_MANAGE_REPO }}"
        )
        prepare_run = prepare["run"]
        self.assertIn("python scripts/wake_train.py --prepare", prepare_run)
        self.assertIn('--repo "$WAKE_REPO"', prepare_run)
        self.assertIn('--pr "$WAKE_PR"', prepare_run)
        self.assertIn('--head-sha "$WAKE_SHA"', prepare_run)
        self.assertIn("--config fah.config.yml", prepare_run)
        self.assertNotIn("${{", prepare_run)

        # Отдельный токен harness-bot App (secrets.APP_ID, а не
        # REVIEWER_APP_ID): только target-репозиторий merge-train и только
        # contents: write (repository_dispatch требует contents write).
        self.assertIn("always()", str(token.get("if")))
        self.assertIn("steps.wake.outputs.enabled == 'true'", str(token.get("if")))
        self.assertEqual(token["uses"], _step(doc, "Reviewer App token")["uses"])
        with_values = token["with"]
        self.assertEqual(with_values["app-id"], "${{ secrets.APP_ID }}")
        self.assertEqual(with_values["private-key"], "${{ secrets.APP_PRIVATE_KEY }}")
        self.assertEqual(with_values["owner"], "${{ github.repository_owner }}")
        self.assertEqual(
            with_values["repositories"], "${{ steps.wake.outputs.target_name }}"
        )
        self.assertEqual(with_values["permission-contents"], "write")
        # Никаких лишних permissions у wake-токена.
        self.assertEqual(
            set(with_values),
            {
                "app-id",
                "private-key",
                "owner",
                "repositories",
                "permission-contents",
            },
        )
        # Сбой выпуска токена не валит job (fail-soft).
        self.assertTrue(token.get("continue-on-error"))

        # Wake: always(), advisory (continue-on-error), токен и координаты
        # только через env; payload не интерполируется в run.
        self.assertIn("always()", str(wake.get("if")))
        self.assertIn("steps.wake.outputs.enabled == 'true'", str(wake.get("if")))
        self.assertTrue(wake.get("continue-on-error"))
        wake_env = wake["env"]
        self.assertEqual(
            wake_env["WAKE_TOKEN"], "${{ steps.wake-token.outputs.token }}"
        )
        self.assertEqual(wake_env["REPO"], "${{ steps.pr.outputs.repo }}")
        self.assertEqual(wake_env["PR"], "${{ steps.pr.outputs.pr }}")
        self.assertEqual(wake_env["HEAD_SHA"], "${{ steps.pr.outputs.sha }}")
        wake_run = wake["run"]
        self.assertIn("python scripts/wake_train.py", wake_run)
        self.assertNotIn("--prepare", wake_run)
        self.assertIn('--repo "$REPO"', wake_run)
        self.assertIn('--pr "$PR"', wake_run)
        self.assertIn('--head-sha "$HEAD_SHA"', wake_run)
        self.assertNotIn("${{", wake_run)
        self.assertNotIn("secrets.", wake_run)
        # Reviewer-токен wake-шаги не используют.
        for name in ("Prepare train wake", "Train wake App token", "Wake merge-train"):
            blob = json.dumps(_step(doc, name))
            self.assertNotIn("REVIEWER_APP_ID", blob, name)
            self.assertNotIn("steps.work.outputs.token", blob, name)

        # Reviewer App token остался узким: прежние права и repo-scope.
        reviewer = _step(doc, "Reviewer App token")["with"]
        self.assertEqual(reviewer["app-id"], "${{ secrets.REVIEWER_APP_ID }}")
        self.assertEqual(reviewer["permission-contents"], "read")
        self.assertEqual(reviewer["permission-checks"], "write")
        self.assertEqual(reviewer["permission-issues"], "read")
        self.assertEqual(reviewer["permission-pull-requests"], "write")
        self.assertNotIn("permission-actions", reviewer)
        self.assertEqual(set(reviewer), {
            "app-id",
            "private-key",
            "owner",
            "repositories",
            "permission-contents",
            "permission-checks",
            "permission-issues",
            "permission-pull-requests",
        })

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

    def test_manual_stream_input_forces_lease_stream(self) -> None:
        """Ручной workflow_dispatch с inputs.stream: поток авторитетен.

        repository_dispatch payload остаётся предпочтением: force
        выставляется только для workflow_dispatch, и lease получает
        --force-stream. Номер потока не хардкодится -- только из input.
        """
        doc = _workflow()
        resolve = _step(doc, "Resolve PR coordinates")
        run = resolve["run"]
        self.assertIn('if [ "$EVENT_NAME" = "workflow_dispatch" ]', run)
        self.assertIn('force_stream="$MANUAL_STREAM"', run)
        self.assertIn("printf 'force_stream=%s\\n'", run)
        stream_step = _step(doc, "Select review stream")
        self.assertEqual(
            stream_step["env"]["FORCE_STREAM"],
            "${{ steps.pr.outputs.force_stream }}",
        )
        self.assertIn(
            'force_args+=(--force-stream "$FORCE_STREAM")', stream_step["run"]
        )
        text = WORKFLOW.read_text(encoding="utf-8")
        self.assertNotIn("--force-stream 5", text)

    def test_reviewer_key_selector_uses_explicit_allowlist(self) -> None:
        """Reviewer-цепочка: только явные имена секретов, без дампа."""
        selector = _step(_workflow(), "Select reviewer key (declarative chain)")
        env = selector["env"]
        # Никакого дампа секретов: только явные имена.
        self.assertNotIn("ALL_SECRETS_JSON", env)
        self.assertEqual(
            env["REVIEW_API_KEY"], "${{ secrets.REVIEW_API_KEY }}"
        )
        self.assertEqual(
            env["VERIFY_NVIDIA_API_KEY"], "${{ secrets.VERIFY_NVIDIA_API_KEY }}"
        )
        # SubQ убран 2026-12-21: ни одного SUBQ-имени в селекторе нет.
        self.assertNotIn("SUBQ_API_KEY", env)
        for index in range(2, 17):
            self.assertNotIn(f"SUBQ_API_KEY_{index}", env)
        # Чётные NVIDIA-имена 2..16: _4 становится видимым без правок workflow.
        for index in range(2, 17, 2):
            name = f"NVIDIA_API_KEY_{index}"
            self.assertEqual(env[name], "${{ secrets.%s }}" % name)
        # Q1 (base и нечётные) в шаг не попадает вовсе.
        self.assertNotIn("NVIDIA_API_KEY", env)
        for index in range(1, 17, 2):
            self.assertNotIn(f"NVIDIA_API_KEY_{index}", env)
        self.assertEqual(env["PR_NUMBER"], "${{ steps.pr.outputs.pr }}")

    def test_reviewer_key_selector_reuses_nvidia_key_script(self) -> None:
        selector = _step(_workflow(), "Select reviewer key (declarative chain)")
        run = selector["run"]
        # Единый selector-формат: тот же скрипт, что в fah-work/test-user,
        # а не второй inline-разбор приоритетов.
        self.assertIn("python scripts/nvidia_key.py", run)
        self.assertIn("--chain review", run)
        self.assertIn("--config fah.config.yml", run)
        self.assertIn('--discriminator "$PR_NUMBER"', run)
        self.assertNotIn("--queue", run)
        self.assertNotIn("% 2", run)
        self.assertNotIn("NVIDIA_API_KEY_4", run)

    def test_reviewer_key_selector_emits_only_name_and_never_value(self) -> None:
        selector = _step(_workflow(), "Select reviewer key (declarative chain)")
        run = selector["run"]
        self.assertIn('>> "$GITHUB_OUTPUT"', run)
        # Значение не проходит через env-файл, не маскируется и не
        # разыменовывается косвенно в shell: в output уходит только имя.
        self.assertNotIn("$GITHUB_ENV", run)
        self.assertNotIn("${!", run)
        self.assertNotIn("::add-mask::", run)
        text = WORKFLOW.read_text(encoding="utf-8")
        self.assertNotIn("toJSON(secrets)", text)
        self.assertNotIn("ALL_SECRETS_JSON", text)

    def test_reviewer_key_selector_runs_before_review_and_after_dependencies(self) -> None:
        steps = _steps(_workflow())
        names = [step.get("name") for step in steps]
        selector = names.index("Select reviewer key (declarative chain)")
        installs = [
            index
            for index, step in enumerate(steps)
            if "pip install" in str(step.get("run") or "")
        ]
        self.assertTrue(installs)
        self.assertLess(installs[0], selector)
        self.assertLess(selector, names.index("Review PR"))

    def test_reviewer_key_selector_failure_still_publishes_failure_check(self) -> None:
        executed = _executed_after_failure(
            _workflow(), "Select reviewer key (declarative chain)"
        )
        self.assertIn("Fallback failure check run", executed)

    def test_secret_literals_confined_to_selector_allowlist(self) -> None:
        # Литералы NVIDIA-имён допустимы в allowlist-шаге селектора и в
        # Review PR (код резолвит key_env потока из явной карты); остальные
        # шаги берут ключ через secrets[steps.review-key.outputs.name].
        doc = _workflow()
        for step in _steps(doc):
            if step.get("id") == "review-key":
                continue
            blob = json.dumps(step)
            if step.get("id") == "review":
                # Per-stream ключи: только явная allowlist-карта, без дампа.
                self.assertIn("secrets.VERIFY_NVIDIA_API_KEY", blob)
                for index in range(2, 17, 2):
                    self.assertIn(f"secrets.NVIDIA_API_KEY_{index}", blob)
                self.assertIn("secrets.FREELLMAPI_KEY", blob)
                self.assertIn("vars.HARNESS_FREELLMAPI_BASE_URL", blob)
            else:
                self.assertNotIn("secrets.VERIFY_NVIDIA_API_KEY", blob)
                for index in range(2, 17, 2):
                    self.assertNotIn(f"secrets.NVIDIA_API_KEY_{index}", blob)
                self.assertNotIn("secrets.FREELLMAPI_KEY", blob)
            self.assertNotIn("secrets.SUBQ_API_KEY", blob)
        # Ключи агента/мерджера в ревьюере не используются.
        text = WORKFLOW.read_text(encoding="utf-8")
        self.assertNotIn("AGENT_API_KEY", text)
        self.assertNotIn("MANAGE_APP_PRIVATE_KEY", text)

    def test_freellmapi_router_is_conditional_with_always_cleanup(self) -> None:
        doc = _workflow()
        names = [step.get("name") for step in _steps(doc)]
        resolve = _step(doc, "Resolve FreeLLMAPI endpoint")
        start = _step(doc, "Start FreeLLMAPI router")
        stop = _step(doc, "Stop FreeLLMAPI router")
        review = _step(doc, "Review PR")

        # Роутер стартует только когда stream_lease арендовал именно
        # freellmapi-поток (output key_env) и внешний URL loopback/пуст.
        self.assertIn("steps.stream.outputs.key_env", resolve["if"])
        self.assertIn("FREELLMAPI_KEY", resolve["if"])
        self.assertIn("steps.stream.outputs.key_env", start["if"])
        self.assertIn(
            "steps.freellmapi_endpoint.outputs.mode == 'local'", start["if"]
        )
        # Сбой роутера не ослабляет гейт: остальные потоки продолжаются.
        self.assertTrue(start["continue-on-error"])
        # Stop всегда (кроме случая, когда Start не шёл вовсе).
        self.assertIn("always()", stop["if"])
        self.assertIn("steps.router.outcome != 'skipped'", stop["if"])
        self.assertLess(
            names.index("Start FreeLLMAPI router"), names.index("Review PR")
        )
        self.assertLess(
            names.index("Review PR"), names.index("Stop FreeLLMAPI router")
        )

        # Loopback-разбор через urlparse, а не startsWith(http://localhost).
        resolve_run = resolve["run"]
        self.assertIn("from urllib.parse import urlparse", resolve_run)
        self.assertIn('host in ("localhost", "127.0.0.1", "::1")', resolve_run)

        # Start env: ровно имена upstream-ключей, каждое через secrets.*.
        upstream = [
            "ANYAPI_API_KEY_1", "KIWI_API_KEY_1", "TOKENREPLY_API_KEY_1",
            "TAVILY_API_KEY_1", "EXA_API_KEY_1", "COHERE_API_KEY_1",
            "GROQ_API_KEY_1", "MISTRAL_API_KEY_1", "ZAI_API_KEY_1",
            "FIRECRAWL_API_KEY_1", "OPENCODE_API_KEY_1", "AGNES_API_KEY_1",
            "ROUTEWAY_API_KEY_1", "BAZAARLINK_API_KEY_1", "NVIDIA_API_KEY_1",
        ]
        self.assertEqual(list(start["env"]), upstream)
        for name in upstream:
            self.assertEqual(start["env"][name], "${{ secrets.%s }}" % name)

        # Review PR: outputs роутера с fallback на vars/secrets, без значений.
        env = review["env"]
        self.assertEqual(
            env["FREELLMAPI_KEY"],
            "${{ steps.router.outputs.unified_key || secrets.FREELLMAPI_KEY }}",
        )
        self.assertEqual(
            env["HARNESS_FREELLMAPI_BASE_URL"],
            "${{ steps.router.outputs.base_url || vars.HARNESS_FREELLMAPI_BASE_URL }}",
        )

        # Образ digest-pinned, имена контейнера/volume привязаны к прогону,
        # логи редактируются и маскируются.
        start_run = start["run"]
        self.assertIn("docker pull \"$IMAGE\"", start_run)
        self.assertIn("@sha256:", start_run)
        self.assertIn('CONTAINER="freellmapi-runner-${RUN_ID}"', start_run)
        self.assertIn('VOLUME="freellmapi-data-${RUN_ID}"', start_run)
        self.assertIn("umask 077", start_run)
        self.assertIn("::add-mask::", start_run)
        # Редакция в Stop делегирована скрипту (N4), дубликата в workflow нет.
        self.assertIn("scripts/freellmapi_redact.py", stop["run"])

    def test_freellmapi_endpoint_resolution_loopback_vs_external(self) -> None:
        # Исполняем реальный сниппет: инвертированный тернарник поймается.
        resolve = _step(_workflow(), "Resolve FreeLLMAPI endpoint")
        cases = [
            ("", "local"),
            ("http://localhost:3001/v1", "local"),
            ("http://127.0.0.1:3001/v1", "local"),
            ("http://[::1]:3001/v1", "local"),
            ("https://router.example/v1", "external"),
        ]
        for base_url, expected in cases:
            with self.subTest(base_url=base_url):
                with tempfile.TemporaryDirectory() as tmp:
                    output = Path(tmp) / "output"
                    output.touch()
                    env = {
                        **os.environ,
                        "BASE_URL": base_url,
                        "GITHUB_OUTPUT": str(output),
                    }
                    proc = subprocess.run(
                        ["bash", "-c", resolve["run"]],
                        env=env,
                        capture_output=True,
                        text=True,
                    )
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                    self.assertIn(
                        f"mode={expected}", output.read_text(encoding="utf-8")
                    )
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "output"
            output.touch()
            proc = subprocess.run(
                ["bash", "-c", resolve["run"]],
                env={
                    **os.environ,
                    "BASE_URL": "ftp://router.example/v1",
                    "GITHUB_OUTPUT": str(output),
                },
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(proc.returncode, 0)

    def test_freellmapi_router_log_upload_is_edited_and_optional(self) -> None:
        doc = _workflow()
        names = [step.get("name") for step in _steps(doc)]
        upload = _step(doc, "Upload FreeLLMAPI router log")
        self.assertIn("always()", upload["if"])
        self.assertEqual(upload["with"]["path"], "out/freellmapi.log")
        self.assertEqual(upload["with"]["if-no-files-found"], "ignore")
        # Тот же закреплённый upload-artifact, что у остальных артефактов.
        self.assertEqual(
            upload["uses"], _step(doc, "Upload meta-review report")["uses"]
        )
        # Аплоадится только лог после Stop-редакции.
        self.assertLess(
            names.index("Stop FreeLLMAPI router"),
            names.index("Upload FreeLLMAPI router log"),
        )

    def test_freellmapi_redact_logic_has_one_source(self) -> None:
        doc = _workflow()
        for name in ("Start FreeLLMAPI router", "Stop FreeLLMAPI router"):
            self.assertIn(
                'scripts/freellmapi_redact.py "$DIR" "$ENV_FILE"',
                _step(doc, name)["run"],
            )
        # Тяжёлая логика редакции не дублируется в workflow.
        text = WORKFLOW.read_text(encoding="utf-8")
        self.assertNotIn("for secret in sorted(values", text)
        self.assertTrue((ROOT / "scripts" / "freellmapi_redact.py").is_file())

    def test_freellmapi_post_scan_uses_redact_script(self) -> None:
        # N9: пост-скан артефакта -- тоже единый источник: вызов
        # freellmapi_redact.py --scan вместо inline-heredoc с копией
        # логики (дрейф копии дал бы "редакт чист, скан слеп").
        doc = _workflow()
        stop = _step(doc, "Stop FreeLLMAPI router")
        self.assertIn(
            'python3 scripts/freellmapi_redact.py --scan out "$DIR" "$ENV_FILE"',
            stop["run"],
        )
        text = WORKFLOW.read_text(encoding="utf-8")
        # Inline-копия скана удалена: ни python-heredoc со сканом, ни
        # дублированного regex/списка имён в workflow больше нет.
        # (scan_status=0 -- легитимная shell-инициализация: при exit 0
        # скрипта ||-ветка не выполняется.)
        self.assertNotIn("unified_key_pattern", text)
        self.assertNotIn("_API_KEY(_[0-9]+)", text)
        self.assertNotIn("import subprocess", stop["run"])
        self.assertNotIn("<<'PY'", stop["run"])
        # Гейт не ослаблен: exit 1 скрипта роняет шаг через scan_status.
        self.assertIn("|| scan_status=$?", stop["run"])
        self.assertIn('exit "$scan_status"', stop["run"])
        # Скан идёт после редакции и до upload'а лога.
        names = [step.get("name") for step in _steps(doc)]
        self.assertLess(
            names.index("Stop FreeLLMAPI router"),
            names.index("Upload FreeLLMAPI router log"),
        )

    def test_default_repo_uses_fah_work_after_rename(self) -> None:
        # A-39: workflow-дефолт пуст; work собирается из owner репо
        # (env MANUAL_REPO + shell-fallback), полного литерала нет.
        doc = _workflow()
        triggers = doc.get("on", doc.get(True))
        repo_input = triggers["workflow_dispatch"]["inputs"]["repo"]
        self.assertEqual(repo_input["default"], "")
        resolve = _step(doc, "Resolve PR coordinates")
        self.assertEqual(
            resolve["env"]["MANUAL_REPO"],
            "${{ inputs.repo || format('{0}/fah-work', github.repository_owner) }}",
        )
        self.assertIn(
            'repo="${GITHUB_REPOSITORY_OWNER}/fah-work"',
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
        # secrets.APP_ID встречается в workflow РОВНО в одном месте —
        # отдельный узкий токен advisory wake merge-train (не reviewer).
        doc = _workflow()
        app_id_steps = [
            step.get("name")
            for step in _steps(doc)
            if "secrets.APP_ID" in json.dumps(step)
        ]
        self.assertEqual(app_id_steps, ["Prepare train wake", "Train wake App token"])
        self.assertNotIn("REVIEWER_APP_PRIVATE_KEY", text)
        self.assertIn("secrets.APP_PRIVATE_KEY", text)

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
            "${{ vars.REVIEW_MODEL || 'nvidia/nemotron-3-ultra-550b-a55b' }}",
        )
        self.assertEqual(
            env["REVIEW_FALLBACK_MODELS"], "nvidia/nemotron-3-ultra-550b-a55b"
        )
        # Живой fallback-дефолт workflow -- только Nemotron (владелец
        # 2026-12-22); чужие NVIDIA-модели не возвращаются.
        for foreign in ("inkling", "minimax", "glm", "kimi"):
            self.assertNotIn(foreign, env["REVIEW_FALLBACK_MODELS"])
        self.assertEqual(env["REVIEW_MAX_ATTEMPTS"], "2")
        # База бюджета живёт в шаге поправки на ожидание потока; Review PR
        # получает уже скорректированное значение (см. отдельный тест
        # арифметики timeout/lease TTL).
        self.assertEqual(
            env["REVIEW_BUDGET_SECONDS"],
            "${{ steps.budget.outputs.review_budget_seconds }}",
        )
        self.assertEqual(
            _step(doc, "Fit review budget to lease wait")["env"][
                "REVIEW_BUDGET_SECONDS"
            ],
            "1800",
        )
        self.assertEqual(env["REVIEW_LLM_TIMEOUT"], "600")
        self.assertEqual(env["REVIEW_PUBLISH_RESERVE_SECONDS"], "60")
        # Preflight доступности моделей/ключей включён в workflow и равен
        # константе кода: короткая проба, не полный attempt-timeout.
        self.assertEqual(
            env["REVIEW_PREFLIGHT_TIMEOUT"],
            str(meta_review.PREFLIGHT_TIMEOUT_SECONDS),
        )
        self.assertLess(
            int(env["REVIEW_PREFLIGHT_TIMEOUT"]), int(env["REVIEW_LLM_TIMEOUT"])
        )
        # FreeLLMAPI-резерв: outputs роутера с fallback на vars/secrets;
        # только имена/выражения, пусто -> graceful skip потока.
        self.assertEqual(
            env["FREELLMAPI_KEY"],
            "${{ steps.router.outputs.unified_key || secrets.FREELLMAPI_KEY }}",
        )
        self.assertEqual(
            env["HARNESS_FREELLMAPI_BASE_URL"],
            "${{ steps.router.outputs.base_url || vars.HARNESS_FREELLMAPI_BASE_URL }}",
        )

    def test_review_budget_fits_job_timeout_and_lease_ttl(self) -> None:
        """Бюджет ревью укладывается в timeout job'а, а job — в lease TTL.

        Арифметика бюджета (``_run_attempt_chain``): timeout попытки =
        min(llm_timeout, remaining - reserve), reserve = 60s, цепочка
        останавливается при remaining < 60s. Bounded ожидание потока
        (wait) вычитается из бюджета ревью с полом min_budget, поэтому
        конверт pre-review + review не растёт от ожидания.
        ``LEASE_TTL_SECONDS`` читается из ``scripts/review_streams.py``
        (без импорта review-скриптов), чтобы контракт TTL не дрейфовал
        от кода.
        """
        doc = _workflow()
        job_timeout = int(doc["jobs"]["review"]["timeout-minutes"]) * 60
        env = _step(doc, "Review PR")["env"]
        budget_env = _step(doc, "Fit review budget to lease wait")["env"]
        base_budget = int(budget_env["REVIEW_BUDGET_SECONDS"])
        min_budget = int(budget_env["REVIEW_MIN_BUDGET_SECONDS"])
        wait_max = int(_step(doc, "Select review stream")["env"]["WAIT_SECONDS"])
        llm_timeout = int(env["REVIEW_LLM_TIMEOUT"])
        reserve = int(env["REVIEW_PUBLISH_RESERVE_SECONDS"])
        lease_ttl = int(
            re.search(
                r'"lease_ttl_seconds":\s*(\d+)',
                (ROOT / "scripts" / "review_streams.py").read_text(encoding="utf-8"),
            ).group(1)
        )
        router = (
            int(_step(doc, "Start FreeLLMAPI router")["timeout-minutes"])
            + int(_step(doc, "Stop FreeLLMAPI router")["timeout-minutes"])
        ) * 60

        # Пол не ниже одной пары полных попыток + резерва.
        self.assertLessEqual(min_budget, base_budget)
        self.assertLessEqual(2 * llm_timeout + reserve, min_budget)
        # Худший случай ожидания: waited + max(min, base - waited).
        # При waited=wait_max это wait_max + min_budget; иначе base.
        worst = max(base_budget, wait_max + min_budget)
        # Роутер + худший конверт + резерв публикации помещаются в job
        # timeout: в худшем случае у job остаётся время на вердикт.
        self.assertLessEqual(router + worst + reserve, job_timeout)
        self.assertLessEqual(llm_timeout, min_budget - reserve)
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


class ReviewerKeySelectorScriptTest(unittest.TestCase):
    """Функциональный контракт шага селектора: имя в output, не значение."""

    STEP = "Select reviewer key (declarative chain)"
    # Явный allowlist шага: остальные секреты в прогон не попадают.
    ALLOWLIST = (
        ["REVIEW_API_KEY", "VERIFY_NVIDIA_API_KEY", "SUBQ_API_KEY"]
        + [f"SUBQ_API_KEY_{index}" for index in range(2, 17)]
        + [f"NVIDIA_API_KEY_{index}" for index in range(2, 17, 2)]
    )

    def _run(self, **overrides: str) -> tuple[subprocess.CompletedProcess, str]:
        script = _step(_workflow(), self.STEP)["run"]
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "output"
            output.write_text("")
            env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "GITHUB_OUTPUT": str(output),
                "PR_NUMBER": "1",
                **{name: "" for name in self.ALLOWLIST},
            }
            env.update(overrides)
            proc = subprocess.run(
                ["bash", "-e", "-o", "pipefail", "-c", script],
                cwd=ROOT,
                env=env,
                text=True,
                capture_output=True,
            )
            return proc, output.read_text()

    def test_dynamic_even_key_is_selected_without_workflow_edits(self) -> None:
        proc, outputs = self._run(NVIDIA_API_KEY_4="secret-value-4")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(outputs, "name=NVIDIA_API_KEY_4\n")
        self.assertNotIn("secret-value-4", proc.stdout + proc.stderr)

    def test_explicit_override_wins_but_only_name_is_emitted(self) -> None:
        proc, outputs = self._run(
            REVIEW_API_KEY="override-value", VERIFY_NVIDIA_API_KEY="alias-value"
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(outputs, "name=REVIEW_API_KEY\n")
        self.assertNotIn("override-value", proc.stdout + proc.stderr)
        self.assertNotIn("alias-value", proc.stdout + proc.stderr)

    def test_declared_nvidia_key_wins_and_subq_is_ignored(self) -> None:
        # Цепочка только nvidia (SubQ убран 2026-12-21): живой SUBQ-секрет
        # в env селектор больше не выбирает.
        proc, outputs = self._run(
            SUBQ_API_KEY_6="subq-six-value", NVIDIA_API_KEY_2="nvidia-value"
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(outputs, "name=NVIDIA_API_KEY_2\n")
        self.assertNotIn("subq-six-value", proc.stdout + proc.stderr)
        self.assertNotIn("nvidia-value", proc.stdout + proc.stderr)

    def test_nvidia_key_wins_when_subq_present(self) -> None:
        proc, outputs = self._run(
            SUBQ_API_KEY_5="subq-five-value", NVIDIA_API_KEY_2="nvidia-value"
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(outputs, "name=NVIDIA_API_KEY_2\n")
        self.assertNotIn("subq-five-value", proc.stdout + proc.stderr)

    def test_missing_chain_fails_closed_without_value_leak(self) -> None:
        proc, outputs = self._run()
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(outputs, "")
        self.assertIn("no available reviewer key", proc.stderr)
        self.assertIn("Q2", proc.stderr)
        self.assertNotIn("Token", proc.stderr)  # никаких значений/токенов

    def test_garbage_subq_names_do_not_fill_the_chain(self) -> None:
        proc, outputs = self._run(
            SUBQ_API_KEY_1="garbage",
            SUBQ_API_KEY_02="garbage",
            SUBQ_API_KEY_18="garbage",
            NVIDIA_API_KEY_2="nvidia-value",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(outputs, "name=NVIDIA_API_KEY_2\n")
        self.assertNotIn("garbage", proc.stdout + proc.stderr)


class ResolveCoordinatesScriptTest(unittest.TestCase):
    """Функциональный контракт resolve-шага (V1-подобная защита от инъекций)."""

    def _run(self, **overrides: str) -> tuple[subprocess.CompletedProcess, str]:
        script = _step(_workflow(), "Resolve PR coordinates")["run"]
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "EVENT_NAME": "repository_dispatch",
            "DISPATCH_REPO": "free-autonomy-harness/harness-work",
            "DISPATCH_PR": "7",
            "DISPATCH_SHA": "b" * 40,
            "DISPATCH_MODE": "auto",
            "DISPATCH_CHANNEL_ID": "",
            "DISPATCH_ISSUE_REPO": "",
            "DISPATCH_ISSUE_NUMBER": "",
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

    def test_valid_dispatch_writes_single_scope(self) -> None:
        proc, outputs = self._run()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("repo=free-autonomy-harness/harness-work", outputs)
        self.assertIn("pr=7", outputs)
        self.assertIn("mode=auto", outputs)
        self.assertIn("repositories=harness-work", outputs)

    def test_newline_injection_is_rejected(self) -> None:
        proc, outputs = self._run(DISPATCH_PR="7\nsha=deadbeef")
        self.assertNotEqual(proc.returncode, 0)
        self.assertNotIn("sha=deadbeef", outputs)

    def test_newline_in_stream_is_rejected(self) -> None:
        # fah-verify#30 нит 1: stream тоже пишется в $GITHUB_OUTPUT, поэтому
        # встроенный \n подделал бы соседние outputs (mode/channel_id).
        proc, outputs = self._run(DISPATCH_STREAM="1\nmode=manual-channel")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("invalid stream", proc.stderr)
        self.assertNotIn("mode=manual-channel", outputs)

    def test_newline_in_fallback_streams_is_rejected(self) -> None:
        proc, outputs = self._run(
            DISPATCH_FALLBACK_STREAMS="2\nchannel_id=forged"
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("invalid fallback_streams", proc.stderr)
        self.assertNotIn("channel_id=forged", outputs)

    def test_newline_in_mode_is_rejected(self) -> None:
        proc, outputs = self._run(DISPATCH_MODE="auto\nchannel_id=forged")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("invalid mode", proc.stderr)
        self.assertNotIn("channel_id=forged", outputs)

    def test_valid_stream_values_still_accepted(self) -> None:
        proc, outputs = self._run(
            DISPATCH_STREAM="1", DISPATCH_FALLBACK_STREAMS="2,3"
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("stream=1", outputs)
        self.assertIn("fallback_streams=2,3", outputs)

    def test_invalid_repo_and_sha_are_rejected(self) -> None:
        for overrides in (
            {"DISPATCH_REPO": "owner"},
            {"DISPATCH_REPO": "owner/../repo"},
            {"DISPATCH_SHA": "not-a-sha"},
            {"DISPATCH_PR": "0"},
            {"DISPATCH_MODE": "bogus"},
        ):
            with self.subTest(**overrides):
                proc, _ = self._run(**overrides)
                self.assertNotEqual(proc.returncode, 0)

    def test_manual_channel_requires_sha_and_channel(self) -> None:
        base = {"DISPATCH_MODE": "manual-channel"}
        proc, _ = self._run(**base)
        self.assertNotEqual(proc.returncode, 0)
        proc, outputs = self._run(
            **base, DISPATCH_CHANNEL_ID="fah-shell-1"
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("mode=manual-channel", outputs)

    def test_unsupported_event_fails(self) -> None:
        proc, _ = self._run(EVENT_NAME="pull_request")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("unsupported event", proc.stderr)

    def test_manual_stream_sets_force_only_for_workflow_dispatch(self) -> None:
        # Ручной запуск с явным inputs.stream: force_stream=5 (lease займёт
        # именно поток 5). repository_dispatch payload остаётся
        # предпочтением: force пуст, поведение прежнее.
        manual = {
            "EVENT_NAME": "workflow_dispatch",
            "MANUAL_REPO": "free-autonomy-harness/fah-work",
            "MANUAL_PR": "7",
            "MANUAL_SHA": "",
            "MANUAL_MODE": "auto",
            "MANUAL_CHANNEL_ID": "",
            "MANUAL_ISSUE_REPO": "",
            "MANUAL_ISSUE_NUMBER": "",
            "MANUAL_STREAM": "5",
            "MANUAL_FALLBACK_STREAMS": "",
        }
        proc, outputs = self._run(**manual)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("stream=5", outputs)
        self.assertIn("force_stream=5", outputs)

        # Dispatch/merger payload: force не выставляется.
        proc, outputs = self._run(DISPATCH_STREAM="5")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("stream=5", outputs)
        self.assertIn("force_stream=\n", outputs)

        # Ручной запуск без stream: прежний lowest-free, force пуст.
        proc, outputs = self._run(**{**manual, "MANUAL_STREAM": ""})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("force_stream=\n", outputs)


class MetaReviewTaskArtifactTest(unittest.TestCase):
    """T130-wiring: reject -> task-spec artifact, без issue и без секретов."""

    VERDICT = "Read meta-review verdict"
    BUILD = "Build meta-review task-spec"
    UPLOAD = "Upload meta-review task"

    def test_artifact_steps_run_only_on_reject(self) -> None:
        doc = _workflow()
        for name in (self.BUILD, self.UPLOAD):
            condition = str(_step(doc, name).get("if") or "")
            # always(): Review PR на reject завершается ненулевым кодом.
            self.assertIn("always()", condition, name)
            # Только reject: approve/unavailable шаг не запускают.
            self.assertIn(
                "steps.verdict.outputs.reject == 'true'", condition, name
            )

    def test_artifact_is_uploaded_with_contract_name(self) -> None:
        upload = _step(_workflow(), self.UPLOAD)
        with_values = upload["with"]
        self.assertEqual(with_values["name"], "meta-review-task")
        self.assertIn("out/meta-review-task.json", with_values["path"])
        # Нет spec'а (reject без findings) -- upload не падает.
        self.assertEqual(with_values["if-no-files-found"], "ignore")

    def test_build_step_invokes_producer_with_result_and_pr(self) -> None:
        build = _step(_workflow(), self.BUILD)
        run = build["run"]
        self.assertIn("python scripts/meta_review_task.py", run)
        self.assertIn("--input meta-review-result.json", run)
        self.assertIn('--repo "$REPO"', run)
        self.assertIn('--pr "$PR"', run)
        self.assertIn("--out out/meta-review-task.json", run)
        env = build["env"]
        self.assertEqual(env["REPO"], "${{ steps.pr.outputs.repo }}")
        self.assertEqual(env["PR"], "${{ steps.pr.outputs.pr }}")

    def test_base_sha_is_passed(self) -> None:
        doc = _workflow()
        verdict = _step(doc, self.VERDICT)
        # base_sha берётся из result JSON (PR-объект уже прочитан ревьюером)...
        self.assertIn("base_sha", verdict["run"])
        build = _step(doc, self.BUILD)
        # ...и передаётся producer'у явно: контракт work#81 требует base_sha.
        self.assertEqual(
            build["env"]["BASE_SHA"], "${{ steps.verdict.outputs.base_sha }}"
        )
        self.assertIn('--base-sha "$BASE_SHA"', build["run"])

    def test_no_issue_creation_or_labels(self) -> None:
        doc = _workflow()
        for name in (self.VERDICT, self.BUILD, self.UPLOAD):
            blob = json.dumps(_step(doc, name)).lower()
            self.assertNotIn("gh issue", blob, name)
            self.assertNotIn("/issues", blob, name)
            self.assertNotIn("issues: write", blob, name)
            self.assertNotIn("add-labels", blob, name)
        text = WORKFLOW.read_text(encoding="utf-8")
        self.assertNotIn("issues: write", text)
        self.assertNotIn("toJSON(secrets)", text)

    def test_task_steps_take_no_secrets_only_names(self) -> None:
        doc = _workflow()
        for name in (self.VERDICT, self.BUILD, self.UPLOAD):
            blob = json.dumps(_step(doc, name))
            self.assertNotIn("secrets.", blob, name)
            self.assertNotIn("${{ secrets", blob, name)


class MetaReviewVerdictScriptTest(unittest.TestCase):
    """Функциональный контракт verdict-шага: reject/base_sha в outputs."""

    BASE_SHA = "b" * 40

    def _run(self, result: object) -> dict[str, str]:
        script = _step(_workflow(), "Read meta-review verdict")["run"]
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            if result is not None:
                raw = result if isinstance(result, str) else json.dumps(result)
                (tmp_path / "meta-review-result.json").write_text(
                    raw, encoding="utf-8"
                )
            output = tmp_path / "output"
            output.write_text("")
            env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "GITHUB_OUTPUT": str(output),
            }
            proc = subprocess.run(
                ["bash", "-e", "-o", "pipefail", "-c", script],
                cwd=tmp_path,
                env=env,
                text=True,
                capture_output=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            return dict(
                line.split("=", 1)
                for line in output.read_text().splitlines()
                if "=" in line
            )

    def test_reject_sets_reject_and_base_sha(self) -> None:
        outputs = self._run(
            {"verdict": "reject", "base_sha": self.BASE_SHA, "reasons": ["x"]}
        )
        self.assertEqual(outputs, {"reject": "true", "base_sha": self.BASE_SHA})

    def test_approve_and_unavailable_do_not_trigger(self) -> None:
        for verdict in ("approve", "unavailable", ""):
            with self.subTest(verdict=verdict):
                outputs = self._run(
                    {"verdict": verdict, "base_sha": self.BASE_SHA}
                )
                self.assertEqual(outputs["reject"], "false")

    def test_missing_or_broken_result_is_safe(self) -> None:
        for result in (None, "not json", "[1, 2]"):
            with self.subTest(result=result):
                outputs = self._run(result)
                self.assertEqual(outputs, {"reject": "false", "base_sha": ""})

    def test_base_sha_injection_is_rejected(self) -> None:
        outputs = self._run(
            {"verdict": "reject", "base_sha": self.BASE_SHA + "\nreject=false"}
        )
        # Invalid base_sha отброшен целиком, подделанной строки в outputs нет.
        self.assertEqual(outputs, {"reject": "true", "base_sha": ""})


if __name__ == "__main__":
    unittest.main()
