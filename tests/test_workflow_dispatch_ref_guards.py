"""Ref-guard для ``workflow_dispatch`` в workflow с секретами.

Аудит 2026-12-19: ``workflow_dispatch`` исполняет workflow-файл выбранного
ref, а job'ы ``verify / meta-review`` и ``external / verify`` держат
App-секреты и ключи провайдеров. В external/verify после split'а секреты
живут в ``prepare`` и ``status``. Ручной запуск поэтому разрешён только с
default branch:

    github.event_name != 'workflow_dispatch' || github.ref == 'refs/heads/main'

Guard стоит в job-level ``if`` (начало job), поэтому покрывает все шаги,
включая выпуск App-токена. Для ``pull_request`` и ``repository_dispatch``
выражение истинно по первому операнду: у PR свой ref (merge-ref), у
repository_dispatch — default branch; их семантика не меняется.
"""
from __future__ import annotations

import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"

# Точное выражение guard'а: не ослаблять до `github.ref_name == 'main'`
# (тег/иная форма ref) и не переставлять операнды.
DISPATCH_GUARD = (
    "github.event_name != 'workflow_dispatch' || github.ref == 'refs/heads/main'"
)


def _doc(name: str) -> dict:
    return yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8")) or {}


def _triggers(doc: dict) -> dict:
    # PyYAML 1.1 парсит ключ `on` как True.
    return doc.get("on", doc.get(True)) or {}


def _job(doc: dict, name: str) -> dict:
    return (doc.get("jobs") or {})[name]


def _job_if(doc: dict, name: str) -> str:
    # `>-` склеивает строки: нормализуем пробелы для сравнения.
    return " ".join(str(_job(doc, name).get("if") or "").split())


class WorkflowDispatchRefGuardTest(unittest.TestCase):
    def test_meta_review_dispatch_is_pinned_to_default_branch(self) -> None:
        doc = _doc("meta-review.yml")
        triggers = _triggers(doc)
        self.assertIn("workflow_dispatch", triggers)
        condition = _job_if(doc, "review")
        # Guard первым операндом job-if: dispatch-ветка закрыта до
        # label-фильтра и до любых шагов с секретами.
        self.assertTrue(
            condition.startswith(f"({DISPATCH_GUARD}) &&"),
            condition,
        )
        # Прежняя семантика pull_request сохранена: тот же label-фильтр и
        # same-repo проверка, guard их не заменяет.
        self.assertIn("github.event_name != 'pull_request'", condition)
        self.assertIn("github.event.label.name == 'harness:meta-edit'", condition)
        self.assertIn(
            "github.event.pull_request.head.repo.full_name == "
            "github.event.pull_request.base.repo.full_name",
            condition,
        )

    def test_verify_dispatch_is_pinned_to_default_branch(self) -> None:
        doc = _doc("verify.yml")
        triggers = _triggers(doc)
        self.assertIn("workflow_dispatch", triggers)
        self.assertIn("pull_request", triggers)
        self.assertIn("repository_dispatch", triggers)
        # Split-раскладка: секреты живут в prepare и status, guard стоит в
        # обоих job'ах (агрегатор `verify` секретов не держит и остаётся
        # always(), чтобы required check не исчезал при падении фаз).
        self.assertEqual(_job_if(doc, "prepare"), DISPATCH_GUARD)
        self.assertIn(DISPATCH_GUARD, _job_if(doc, "status"))

    def test_guard_semantics_by_event(self) -> None:
        """Таблица истинности описанного в workflow контракта."""

        def allowed(event_name: str, ref: str) -> bool:
            return (
                event_name != "workflow_dispatch" or ref == "refs/heads/main"
            )

        # Не-dispatch события guard пропускает при любом ref.
        self.assertTrue(allowed("pull_request", "refs/pull/12/merge"))
        self.assertTrue(allowed("repository_dispatch", "refs/heads/main"))
        # Dispatch разрешён только с main.
        self.assertTrue(allowed("workflow_dispatch", "refs/heads/main"))
        self.assertFalse(allowed("workflow_dispatch", "refs/heads/fix/other"))
        self.assertFalse(allowed("workflow_dispatch", "refs/tags/v1.0.0"))

    def test_secret_bearing_jobs_are_the_guarded_jobs(self) -> None:
        """Все секреты workflow лежат в job'е, закрытом guard'ом.

        Job-level ``if`` применяется ко всем шагам job'а, поэтому
        отдельный guard на шагах выпуска App-токена не нужен; тест
        фиксирует, что секреты не вынесены в другой, незакрытый job.
        """
        cases = (
            (
                "meta-review.yml",
                ("review",),
                (
                    "secrets.REVIEWER_APP_ID",
                    "secrets.APP_PRIVATE_KEY",
                    "secrets.SUBQ_API_KEY",
                ),
            ),
            (
                # Split-раскладка external/verify: prepare держит target-токен
                # и App-секреты, status — App-токен для публикации статуса.
                "verify.yml",
                ("prepare", "status"),
                ("secrets.APP_ID", "secrets.APP_PRIVATE_KEY"),
            ),
        )
        for workflow, guarded_jobs, secret_refs in cases:
            doc = _doc(workflow)
            jobs = doc.get("jobs") or {}
            for secret in secret_refs:
                holders = [
                    job_name
                    for job_name, job in jobs.items()
                    if secret in yaml.safe_dump(job)
                ]
                self.assertEqual(
                    sorted(holders),
                    sorted(guarded_jobs),
                    f"{workflow}: {secret} должен жить только в guarded job'ах "
                    f"{guarded_jobs}",
                )
            for guarded_job in guarded_jobs:
                self.assertIn(DISPATCH_GUARD, _job_if(doc, guarded_job))


if __name__ == "__main__":
    unittest.main()
