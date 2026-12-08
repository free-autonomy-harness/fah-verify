"""Регрессия: harness-verify гоняет тесты на push/PR, а workflow — строгий YAML.

Дыра P0-пакета CI-оптимизаций: в `harness-verify` не было workflow, который
запускает тесты на `push`/`pull_request` — PR в репо не получал прогон от
самого репо (все workflow были только `workflow_dispatch`/`schedule`).

Этот файл фиксирует контракт `verify/.github/workflows/ci.yml`:
  * триггеры `push` + `pull_request` (не только dispatch);
  * `actions/setup-python` с 3.12 и установка `requirements.txt`;
  * запуск `python -m unittest discover -s tests`;
  * строгий YAML для ВСЕХ workflow репо: дубликат ключа GitHub отвергает файл
    целиком (живой баг 2026-12-06, `core@b0a349b`) — PyYAML при этом молча
    оставляет последний дубликат.

Репозиторий иммунитетный (`tests/test_immunity.py`): workflow не должны
использовать `pull_request_target` и токены без явного списка репозиториев —
эта проверка остаётся в иммунитетном тесте.
"""
from __future__ import annotations

import re
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
WF_DIR = ROOT / ".github" / "workflows"
CI_YML = WF_DIR / "ci.yml"

# CV103: пользовательские inputs нельзя интерполировать прямо в run-скрипт —
# GitHub подставит значение до запуска bash, и `$()`/backticks выполнятся.
BAD_INPUT_INTERPOLATION = re.compile(r"\$\{\{\s*(inputs\.|github\.event\.inputs\.)")


class _StrictLoader(yaml.SafeLoader):
    pass


def _construct_mapping(loader: yaml.SafeLoader, node: yaml.Node, deep: bool = False):
    seen: set[str] = set()
    for key_node, _ in node.value:
        key = getattr(key_node, "value", key_node)
        if key in seen:
            raise yaml.YAMLError(f"duplicate mapping key {key!r}")
        seen.add(key)
    return yaml.SafeLoader.construct_mapping(loader, node, deep)


_StrictLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_mapping
)


def _steps(doc: dict) -> list[dict]:
    steps: list[dict] = []
    for job in (doc.get("jobs") or {}).values():
        if not isinstance(job, dict):
            continue
        for step in job.get("steps") or []:
            if isinstance(step, dict):
                steps.append(step)
    return steps


class VerifyCiWorkflowTest(unittest.TestCase):
    def test_ci_workflow_exists(self) -> None:
        self.assertTrue(CI_YML.is_file(), f"нет {CI_YML}: PR в verify не получают тестов")

    def test_triggers_push_and_pull_request(self) -> None:
        doc = yaml.safe_load(CI_YML.read_text(encoding="utf-8")) or {}
        # PyYAML 1.1 парсит ключ `on` как True.
        triggers = doc.get("on", doc.get(True))
        self.assertIsInstance(triggers, dict, "ci.yml: нет блока on:")
        self.assertIn("push", triggers, "ci.yml: нет триггера push")
        self.assertIn("pull_request", triggers, "ci.yml: нет триггера pull_request")

    def test_installs_dependencies_and_runs_tests(self) -> None:
        doc = yaml.safe_load(CI_YML.read_text(encoding="utf-8")) or {}
        steps = _steps(doc)
        uses = [str(step.get("uses") or "") for step in steps]
        runs = [str(step.get("run") or "") for step in steps]
        self.assertTrue(
            any(u.startswith("actions/checkout@") for u in uses),
            "ci.yml: нет checkout",
        )
        self.assertTrue(
            any(u.startswith("actions/setup-python@") for u in uses),
            "ci.yml: нет setup-python — версия интерпретатора не зафиксирована",
        )
        self.assertTrue(
            any("pip install -r requirements.txt" in r for r in runs),
            "ci.yml: нет установки requirements.txt — тесты держатся на пакетах "
            "предустановленного образа runner'а",
        )
        self.assertTrue(
            any("unittest discover -s tests" in r for r in runs),
            "ci.yml: нет прогона unittest discover -s tests",
        )

    def test_all_workflows_parse_without_duplicate_keys(self) -> None:
        problems: list[str] = []
        for wf in sorted(WF_DIR.glob("*.yml")):
            try:
                yaml.load(wf.read_text(encoding="utf-8"), Loader=_StrictLoader)
            except yaml.YAMLError as exc:
                problems.append(f"{wf.name}: {exc}")
        self.assertEqual(
            problems,
            [],
            "дубликаты ключей GitHub отвергает целиком: " + "; ".join(problems),
        )

    def test_no_input_interpolation_in_run_blocks(self) -> None:
        """CV103: inputs → env, никаких прямых `${{ inputs.* }}` в run."""
        problems: list[str] = []
        for wf in sorted(WF_DIR.glob("*.yml")):
            doc = yaml.safe_load(wf.read_text(encoding="utf-8")) or {}
            for job_name, job in (doc.get("jobs") or {}).items():
                if not isinstance(job, dict):
                    continue
                for step in job.get("steps") or []:
                    if not isinstance(step, dict):
                        continue
                    run = step.get("run")
                    if isinstance(run, str):
                        for match in BAD_INPUT_INTERPOLATION.finditer(run):
                            problems.append(f"{wf.name}: {job_name}: {match.group(0)}")
        self.assertEqual(
            problems,
            [],
            "inputs должны идти через env, не через интерполяцию в run: " + "; ".join(problems),
        )


if __name__ == "__main__":
    unittest.main()
