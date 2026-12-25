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
        # причины вердикта не видны в PR. issues достаточно в read: он нужен
        # только для чтения issue-контекста, запись не требуется.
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
        self.assertEqual(
            token_with["app-id"], "${{ secrets.REVIEWER_APP_ID }}"
        )
        self.assertEqual(
            token_with["private-key"],
            "${{ secrets.APP_PRIVATE_KEY }}",
        )
        self.assertEqual(token_with["permission-contents"], "read")
        self.assertEqual(token_with["permission-checks"], "write")
        # issues: read достаточно для чтения issue; комментарий к PR идёт
        # через pull-requests: write.
        self.assertEqual(token_with["permission-issues"], "read")
        self.assertEqual(token_with["permission-pull-requests"], "write")

    def test_meta_review_app_identity_preflight(self) -> None:
        # Preflight обязан проверить явно заданный reviewer App до создания
        # токена: ID fallback на APP_ID не должен молча принять чужой App.
        # Приватный ключ — существующий организационный APP_PRIVATE_KEY
        # (ключ reviewer App); от его подмены защищает pin по id, а не
        # отдельный секрет.
        workflow = yaml.safe_load(
            (ROOT / ".github" / "workflows" / "meta-review.yml").read_text(
                encoding="utf-8"
            )
        )
        steps = workflow["jobs"]["review"]["steps"]
        names = [step.get("name") for step in steps]
        preflight = next(
            step for step in steps if step.get("name") == "Preflight reviewer App identity"
        )
        env = preflight["env"]
        self.assertEqual(
            env["SELECTED_APP_ID"],
            "${{ secrets.REVIEWER_APP_ID }}",
        )
        self.assertEqual(
            env["EXPECTED_APP_ID"],
            "${{ vars.EXPECTED_REVIEWER_APP_ID }}",
        )
        self.assertEqual(
            env["APP_PRIVATE_KEY"],
            "${{ secrets.APP_PRIVATE_KEY }}",
        )
        run = preflight["run"]
        self.assertIn('[ -z "$SELECTED_APP_ID" ] || [ -z "$EXPECTED_APP_ID" ]', run)
        self.assertIn('[ -z "$APP_PRIVATE_KEY" ]', run)
        self.assertIn('[ "$SELECTED_APP_ID" != "$EXPECTED_APP_ID" ]', run)
        self.assertIn("exit 1", run)
        # Секрет не печатается: значения идут только через env; приватный
        # ключ встречается в run ровно один раз — в проверке непустоты.
        self.assertNotIn("secrets.", run)
        self.assertNotIn("$SELECTED_APP_ID", run.replace('"$SELECTED_APP_ID"', ""))
        self.assertNotIn(
            "$APP_PRIVATE_KEY",
            run.replace('[ -z "$APP_PRIVATE_KEY" ]', ""),
        )
        token_step = next(
            step
            for step in steps
            if step.get("uses", "").startswith("actions/create-github-app-token@")
        )
        self.assertLess(
            names.index("Preflight reviewer App identity"),
            names.index(token_step["name"]),
            "preflight должен идти до создания App-токена",
        )

    def test_scripts_do_not_import_core_or_work(self) -> None:
        # verify не должен импортировать код харнеса: иначе правка core
        # агентом меняла бы и проверяющего.
        for src in (ROOT / "scripts").glob("*.py"):
            text = src.read_text(encoding="utf-8")
            if src.name == "review_streams.py":
                # A-39: REPO_ANCHOR-пин — данные карты owner/repos (bare-имена
                # ролей), не импорт/зависимость от core/work кода. Вырезаем
                # блок якоря и сканируем остаток файла как раньше.
                start = text.find("REPO_ANCHOR: dict[str, Any] = {")
                end = text.find("validate_repo_anchor(REPO_ANCHOR)")
                if start >= 0 and end > start:
                    text = text[:start] + text[end:]
            for needle in (
                "harness-core",
                "harness-work",
                "fah-core",
                "fah-work",
                "free-autonomy-harness/core",
                "free-autonomy-harness/work",
                "../core",
                "../work",
            ):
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
