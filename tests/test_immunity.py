"""Иммунитет слоя проверки (P-H2.7).

fah-verify — независимый слой: агент харнеса не должен иметь пути туда.
Эти тесты фиксируют, что слой не втягивает доверие от чужих репозиториев,
токенов или событий, контролируемых агентом.
"""
from __future__ import annotations

import re
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]


class VerifyImmunityTest(unittest.TestCase):
    def test_no_pull_request_target(self) -> None:
        # pull_request_target дал бы чужому коду доступ к секретам репо.
        for wf in (ROOT / ".github" / "workflows").glob("*.yml"):
            self.assertNotIn(
                "pull_request_target",
                wf.read_text(encoding="utf-8"),
                f"{wf.name}: pull_request_target запрещён в immune-слое",
            )

    def test_app_token_steps_are_repo_scoped(self) -> None:
        # create-github-app-token: только явный список репозиториев,
        # никогда "all"/"*".
        for wf in (ROOT / ".github" / "workflows").glob("*.yml"):
            text = wf.read_text(encoding="utf-8")
            for m in re.finditer(r"create-github-app-token", text):
                block = text[m.start():m.start() + 1500]
                m2 = re.search(r"repositories:\s*(\S+)", block)
                self.assertIsNotNone(m2, f"{wf.name}: token step без repositories")
                self.assertNotIn(m2.group(1).strip("\"'"), ("all", "*"),
                                 f"{wf.name}: token step без ограничения репозиториев")

    def test_meta_review_token_has_pr_comment_permissions(self) -> None:
        # GitHub App публикует комментарий к PR через issue-comment API.
        # Без effective pull_requests:write workflow получает 403, поэтому
        # причины вердикта не видны в PR.
        workflow = yaml.safe_load(
            (ROOT / ".github" / "workflows" / "meta-review.yml").read_text(
                encoding="utf-8"
            )
        )
        steps = workflow["jobs"]["review"]["steps"]
        token_step = next(
            step
            for step in steps
            if step.get("uses", "").startswith("actions/create-github-app-token@")
        )
        token_with = token_step["with"]
        self.assertEqual(token_with["permission-contents"], "read")
        self.assertEqual(token_with["permission-checks"], "write")
        self.assertEqual(token_with["permission-issues"], "write")
        self.assertEqual(token_with["permission-pull-requests"], "write")

    def test_scripts_do_not_import_core_or_work(self) -> None:
        # verify не должен импортировать код харнеса: иначе правка core
        # агентом меняла бы и проверяющего.
        for src in (ROOT / "scripts").glob("*.py"):
            text = src.read_text(encoding="utf-8")
            for needle in ("harness-core", "harness-work", "free-autonomy-harness/core",
                           "free-autonomy-harness/work", "../core", "../work"):
                self.assertNotIn(needle, text, f"{src.name}: зависимость от {needle}")

    def test_checks_yml_lists_checks(self) -> None:
        checks = yaml.safe_load((ROOT / "checks.yml").read_text(encoding="utf-8"))
        self.assertIsInstance(checks, dict)
        targets = checks.get("targets")
        self.assertTrue(targets, "checks.yml: нет targets")
        for name, checks_list in targets.items():
            self.assertTrue(checks_list, f"checks.yml: target {name} без проверок")
            for check in checks_list:
                self.assertTrue(check.get("name"), "check без имени")
                self.assertTrue(check.get("run"), f"check {check.get('name')} без run")


if __name__ == "__main__":
    unittest.main()
