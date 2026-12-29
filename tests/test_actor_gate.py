"""T33: actor-гейт ручного workflow_dispatch (fah-verify meta-review).

``scripts/actor_gate.py`` разрешает ручной запуск harness-боту,
``HARNESS_OPERATOR`` или логину из версионируемого allowlist ``operators``
в ``fah.config.yml``; остальные акторы отклоняются fail-closed. Матрица
кейсов паритетна twin-тестам ``actor_gate`` в других trust-доменах (один
контракт). Гейт применяется ТОЛЬКО к workflow_dispatch: автоматический
``repository_dispatch`` [meta-review] от merger/train не затрагивается.
Проводка гейта в ``meta-review.yml`` зафиксирована в
``ActorGateWorkflowTest`` ниже.
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import actor_gate  # noqa: E402

SCRIPT = ROOT / "scripts" / "actor_gate.py"
CONFIG = ROOT / "fah.config.yml"
WORKFLOW = ROOT / ".github" / "workflows" / "meta-review.yml"
BOT = "free-autonomy-harness-bot[bot]"
OPERATOR = "octocat"
# Синтетический логин для временных конфигов: реальные операторы живут
# только в fah.config.yml (C0: никаких логинов в коде/тестах).
CFG_LOGIN = "config-operator"
ABSENT_CONFIG = str(ROOT / "__no_such_actor_gate_config__.yml")
GATE_ENV = (
    "ACTOR",
    "TRIGGERING_ACTOR",
    "OPERATOR",
    "BOT_ACTOR",
    "ACTOR_GATE_CONFIG",
)


def run_gate(**env: str) -> subprocess.CompletedProcess[str]:
    clean = {key: value for key, value in os.environ.items() if key not in GATE_ENV}
    # На первом запуске github.triggering_actor равен github.actor; re-run
    # тесты передают TRIGGERING_ACTOR явно.
    env.setdefault("TRIGGERING_ACTOR", env.get("ACTOR", ""))
    # По умолчанию изолируем от реального fah.config.yml: базовые кейсы
    # проверяют контракт vars-only (как до появления operators).
    env.setdefault("ACTOR_GATE_CONFIG", ABSENT_CONFIG)
    clean.update(env)
    return subprocess.run(
        [sys.executable, str(SCRIPT)],
        capture_output=True,
        text=True,
        env=clean,
        check=False,
    )


def write_config(directory: str, text: str) -> str:
    path = Path(directory) / "fah.config.yml"
    path.write_text(text, encoding="utf-8")
    return str(path)


class ActorGateTest(unittest.TestCase):
    # --- разрешённые акторы ------------------------------------------------

    def test_harness_bot_is_allowed(self) -> None:
        result = run_gate(ACTOR=BOT, BOT_ACTOR=BOT)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(BOT, result.stdout)

    def test_operator_is_allowed(self) -> None:
        result = run_gate(ACTOR=OPERATOR, OPERATOR=OPERATOR, BOT_ACTOR=BOT)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_custom_bot_actor_is_allowed(self) -> None:
        """Форк с переименованным ботом настраивает HARNESS_BOT_ACTOR."""
        custom = "fork-owner-bot[bot]"
        result = run_gate(ACTOR=custom, BOT_ACTOR=custom)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_login_match_is_case_insensitive(self) -> None:
        result = run_gate(ACTOR="OctoCat", OPERATOR=OPERATOR, BOT_ACTOR=BOT)
        self.assertEqual(result.returncode, 0, result.stderr)
        result = run_gate(ACTOR=BOT.upper(), BOT_ACTOR=BOT)
        self.assertEqual(result.returncode, 0, result.stderr)

    # --- отказы (fail-closed) ---------------------------------------------

    def test_outsider_is_rejected(self) -> None:
        result = run_gate(ACTOR="random-user", OPERATOR=OPERATOR, BOT_ACTOR=BOT)
        self.assertEqual(result.returncode, 1)
        self.assertIn("::error::", result.stderr)

    def test_empty_actor_is_rejected(self) -> None:
        result = run_gate(OPERATOR=OPERATOR, BOT_ACTOR=BOT)
        self.assertEqual(result.returncode, 1)

    def test_missing_operator_blocks_manual_runs(self) -> None:
        """OPERATOR не задан - ручной актор не проходит (только бот)."""
        result = run_gate(ACTOR=OPERATOR, BOT_ACTOR=BOT)
        self.assertEqual(result.returncode, 1)
        result = run_gate(ACTOR=BOT, BOT_ACTOR=BOT)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_missing_bot_actor_blocks_bot(self) -> None:
        """BOT_ACTOR не задан - бот не проходит по логину (только оператор)."""
        result = run_gate(ACTOR=BOT, OPERATOR=OPERATOR)
        self.assertEqual(result.returncode, 1)
        result = run_gate(ACTOR=OPERATOR, OPERATOR=OPERATOR)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_nothing_allowed_without_config(self) -> None:
        for actor in (BOT, OPERATOR, "github-actions[bot]"):
            with self.subTest(actor=actor):
                self.assertEqual(run_gate(ACTOR=actor).returncode, 1)

    def test_operator_of_another_repo_is_not_special(self) -> None:
        """Гейт сравнивает актора с OPERATOR, а не с любым «человеком»."""
        result = run_gate(ACTOR="someone-else", OPERATOR=OPERATOR, BOT_ACTOR=BOT)
        self.assertEqual(result.returncode, 1)

    # --- re-run: actor остаётся исходным, triggering_actor - новый --------

    def test_rerun_of_bot_run_by_outsider_is_rejected(self) -> None:
        """Re-run бот-прогона человеком с write: actor=бот, triggering=человек."""
        result = run_gate(
            ACTOR=BOT,
            TRIGGERING_ACTOR="random-user",
            OPERATOR=OPERATOR,
            BOT_ACTOR=BOT,
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("::error::", result.stderr)

    def test_rerun_of_bot_run_by_operator_is_allowed(self) -> None:
        result = run_gate(
            ACTOR=BOT,
            TRIGGERING_ACTOR=OPERATOR,
            OPERATOR=OPERATOR,
            BOT_ACTOR=BOT,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_rerun_by_operator_of_outsider_run_is_rejected(self) -> None:
        """Проверяются оба логина: оператор не «отмывает» исходного актора."""
        result = run_gate(
            ACTOR="random-user",
            TRIGGERING_ACTOR=OPERATOR,
            OPERATOR=OPERATOR,
            BOT_ACTOR=BOT,
        )
        self.assertEqual(result.returncode, 1)

    def test_empty_triggering_actor_is_rejected(self) -> None:
        """triggering_actor не пришёл - fail-closed, даже если actor бот."""
        result = run_gate(ACTOR=BOT, TRIGGERING_ACTOR="", BOT_ACTOR=BOT)
        self.assertEqual(result.returncode, 1)

    # --- operators из fah.config.yml (версионируемый allowlist) ------------

    def test_config_operator_is_allowed(self) -> None:
        """Логин из operators конфига проходит без vars OPERATOR."""
        with tempfile.TemporaryDirectory() as tmp:
            cfg = write_config(tmp, f"operators:\n  - {CFG_LOGIN}\n")
            result = run_gate(
                ACTOR=CFG_LOGIN, BOT_ACTOR=BOT, ACTOR_GATE_CONFIG=cfg
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(CFG_LOGIN, result.stdout)

    def test_config_operator_match_is_case_insensitive(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = write_config(tmp, f"operators:\n  - {CFG_LOGIN}\n")
            result = run_gate(
                ACTOR=CFG_LOGIN.upper(), BOT_ACTOR=BOT, ACTOR_GATE_CONFIG=cfg
            )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_config_operator_strip_and_casefold(self) -> None:
        """normalize (strip + casefold) у логина из конфига и из env."""
        with tempfile.TemporaryDirectory() as tmp:
            cfg = write_config(tmp, f"operators:\n  - '  {CFG_LOGIN}  '\n")
            result = run_gate(
                ACTOR=f"  {CFG_LOGIN.upper()} ",
                BOT_ACTOR=BOT,
                ACTOR_GATE_CONFIG=cfg,
            )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_config_operator_in_triggering_only_is_rejected(self) -> None:
        """Re-run чужого прогона оператором из конфига: оба логина проверяются."""
        with tempfile.TemporaryDirectory() as tmp:
            cfg = write_config(tmp, f"operators:\n  - {CFG_LOGIN}\n")
            result = run_gate(
                ACTOR="random-user",
                TRIGGERING_ACTOR=CFG_LOGIN,
                BOT_ACTOR=BOT,
                ACTOR_GATE_CONFIG=cfg,
            )
            self.assertEqual(result.returncode, 1)
            self.assertIn("::error::", result.stderr)
            result = run_gate(
                ACTOR=BOT,
                TRIGGERING_ACTOR=CFG_LOGIN,
                BOT_ACTOR=BOT,
                ACTOR_GATE_CONFIG=cfg,
            )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_missing_config_falls_back_to_vars_only(self) -> None:
        """Нет fah.config.yml -> поведение как раньше: только vars."""
        result = run_gate(
            ACTOR=CFG_LOGIN,
            OPERATOR=OPERATOR,
            BOT_ACTOR=BOT,
            ACTOR_GATE_CONFIG=ABSENT_CONFIG,
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("::error::", result.stderr)
        result = run_gate(
            ACTOR=OPERATOR,
            OPERATOR=OPERATOR,
            BOT_ACTOR=BOT,
            ACTOR_GATE_CONFIG=ABSENT_CONFIG,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_garbage_config_falls_back_to_vars_only(self) -> None:
        """Битый YAML / не список / мусорные элементы -> vars-only, не доступ."""
        cases = {
            "broken-yaml": "operators: [unclosed\n",
            "scalar": f"operators: {CFG_LOGIN}\n",
            "mapping": f"operators:\n  {CFG_LOGIN}: true\n",
            "null": "operators:\n",
            "empty-list": "operators: []\n",
            "int-item": "operators:\n  - 123\n",
            "empty-item": "operators:\n  - ''\n",
            "null-item": "operators:\n  - null\n",
            "bool-item": "operators:\n  - true\n",
            "mixed-item": f"operators:\n  - {CFG_LOGIN}\n  - 42\n",
            "root-list": f"- {CFG_LOGIN}\n",
            "absent-key": "providers: {}\n",
        }
        for name, text in cases.items():
            with self.subTest(case=name), tempfile.TemporaryDirectory() as tmp:
                cfg = write_config(tmp, text)
                rejected = run_gate(
                    ACTOR=CFG_LOGIN,
                    OPERATOR=OPERATOR,
                    BOT_ACTOR=BOT,
                    ACTOR_GATE_CONFIG=cfg,
                )
                self.assertEqual(rejected.returncode, 1)
                # vars-оператор и бот продолжают работать.
                allowed = run_gate(
                    ACTOR=OPERATOR,
                    OPERATOR=OPERATOR,
                    BOT_ACTOR=BOT,
                    ACTOR_GATE_CONFIG=cfg,
                )
                self.assertEqual(allowed.returncode, 0, allowed.stderr)

    def test_config_empty_list_denies_without_vars(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = write_config(tmp, "operators: []\n")
            result = run_gate(ACTOR=CFG_LOGIN, ACTOR_GATE_CONFIG=cfg)
        self.assertEqual(result.returncode, 1)

    def test_vars_operator_still_allowed_with_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = write_config(tmp, f"operators:\n  - {CFG_LOGIN}\n")
            result = run_gate(
                ACTOR=OPERATOR,
                OPERATOR=OPERATOR,
                BOT_ACTOR=BOT,
                ACTOR_GATE_CONFIG=cfg,
            )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_outsider_rejected_with_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = write_config(tmp, f"operators:\n  - {CFG_LOGIN}\n")
            result = run_gate(
                ACTOR=CFG_LOGIN + "2",
                OPERATOR=OPERATOR,
                BOT_ACTOR=BOT,
                ACTOR_GATE_CONFIG=cfg,
            )
        self.assertEqual(result.returncode, 1)

    def test_config_operators_helper_semantics(self) -> None:
        self.assertEqual(
            actor_gate.config_operators(
                {"operators": [f" {CFG_LOGIN.upper()} "]}
            ),
            frozenset({CFG_LOGIN}),
        )
        # None = загрузить реальный fah.config.yml (семантика twin'а).
        self.assertEqual(
            actor_gate.config_operators(None),
            actor_gate.config_operators(),
        )
        for bad in (
            [],
            {},
            {"operators": None},
            {"operators": "config-operator"},
            {"operators": [CFG_LOGIN, ""]},
            {"operators": [CFG_LOGIN, 7]},
        ):
            with self.subTest(bad=bad):
                self.assertEqual(actor_gate.config_operators(bad), frozenset())

    def test_real_config_declares_operators(self) -> None:
        """fah.config.yml содержит непустой список валидных логинов."""
        logins = actor_gate.config_operators()
        self.assertTrue(logins, "operators в fah.config.yml пуст/не прочитан")
        for login in logins:
            self.assertRegex(
                login,
                r"^[a-z0-9](?:[a-z0-9-]{0,37}[a-z0-9])?(?:\[bot\])?$",
            )

    def test_real_config_operator_passes_gate(self) -> None:
        """Хотя бы один оператор из реального fah.config.yml проходит гейт."""
        login = sorted(actor_gate.config_operators())[0]
        result = run_gate(
            ACTOR=login, BOT_ACTOR=BOT, ACTOR_GATE_CONFIG=str(CONFIG)
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_no_operator_login_literals_in_code(self) -> None:
        """C0: логины операторов живут только в fah.config.yml, не в коде."""
        source = SCRIPT.read_text(encoding="utf-8").casefold()
        for login in actor_gate.config_operators():
            with self.subTest(login=login):
                self.assertNotIn(login, source)

    # --- exact match и strip -----------------------------------------------

    def test_match_is_exact_not_prefix(self) -> None:
        """Логин сравнивается целиком: префикс оператора/бота не проходит."""
        for actor, operator, bot_actor in (
            (OPERATOR + "2", OPERATOR, BOT),
            (BOT + "x", OPERATOR, BOT),
        ):
            with self.subTest(actor=actor):
                result = run_gate(
                    ACTOR=actor, OPERATOR=operator, BOT_ACTOR=bot_actor
                )
                self.assertEqual(result.returncode, 1)

    def test_surrounding_whitespace_is_stripped(self) -> None:
        """Пробелы вокруг логина из env не ломают сравнение (normalize strip)."""
        result = run_gate(
            ACTOR=f"  {OPERATOR}  ", OPERATOR=OPERATOR, BOT_ACTOR=BOT
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        result = run_gate(ACTOR=f" {BOT} ", BOT_ACTOR=BOT)
        self.assertEqual(result.returncode, 0, result.stderr)


class ActorGateWorkflowTest(unittest.TestCase):
    """Проводка гейта в ``verify / meta-review`` (workflow_dispatch only).

    Гейт стоит до «Preflight reviewer App identity» и до «Reviewer App
    token», приходит из неинтерполированного env, не имеет
    ``continue-on-error`` и условлен ровно ``github.event_name ==
    'workflow_dispatch'``, чтобы автоматический ``repository_dispatch``
    [meta-review] от merger/train не менял поведение.
    """

    GATE_NAME = "Actor gate"
    GATE_IF = "github.event_name == 'workflow_dispatch'"
    GATE_RUN = "python scripts/actor_gate.py"
    EXPECTED_ENV = {
        "ACTOR": "${{ github.actor }}",
        "TRIGGERING_ACTOR": "${{ github.triggering_actor }}",
        "OPERATOR": "${{ vars.HARNESS_OPERATOR }}",
        "BOT_ACTOR": "${{ vars.HARNESS_BOT_ACTOR || 'free-autonomy-harness-bot[bot]' }}",
    }

    @staticmethod
    def _doc() -> dict:
        return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8")) or {}

    def _steps(self) -> list[dict]:
        return list(self._doc()["jobs"]["review"]["steps"])

    def _gate(self) -> dict:
        gates = [s for s in self._steps() if s.get("name") == self.GATE_NAME]
        self.assertEqual(len(gates), 1, "ровно один шаг Actor gate")
        return gates[0]

    def test_gate_present_once_and_dispatch_only(self) -> None:
        gate = self._gate()
        self.assertEqual(gate.get("if"), self.GATE_IF)
        self.assertEqual(gate.get("env"), self.EXPECTED_ENV)
        self.assertEqual(gate.get("run"), self.GATE_RUN)
        self.assertFalse(
            gate.get("continue-on-error"),
            "падение гейта обязано валить job",
        )
        self.assertTrue(
            (ROOT / "scripts" / "actor_gate.py").is_file(),
            "scripts/actor_gate.py отсутствует",
        )
        text = str(gate.get("env")) + str(gate.get("run"))
        self.assertNotIn("${{ inputs.", text)
        self.assertNotIn("secrets.", text)

    def test_gate_runs_before_preflight_tokens_and_installs(self) -> None:
        steps = self._steps()
        gate_index = steps.index(self._gate())
        names = [s.get("name") for s in steps]
        preflight_index = names.index("Preflight reviewer App identity")
        self.assertLess(
            gate_index,
            preflight_index,
            "гейт обязан идти до preflight reviewer App",
        )
        token_steps = [
            index
            for index, step in enumerate(steps)
            if str(step.get("uses", "")).startswith(
                "actions/create-github-app-token"
            )
        ]
        self.assertTrue(token_steps)
        for index in token_steps:
            self.assertLess(
                gate_index, index, "гейт обязан идти до создания App-токена"
            )
        installs = [
            index
            for index, step in enumerate(steps)
            if "pip install" in str(step.get("run") or "")
        ]
        for index in installs:
            self.assertLess(gate_index, index)
        # Гейт идёт после checkout и setup-python, до всех шагов с секретами.
        self.assertLess(
            names.index("Preflight reviewer App identity"),
            names.index("Reviewer App token"),
        )
        checkout_index = next(
            index
            for index, step in enumerate(steps)
            if str(step.get("uses", "")).startswith("actions/checkout@")
        )
        setup_index = next(
            index
            for index, step in enumerate(steps)
            if str(step.get("uses", "")).startswith("actions/setup-python@")
        )
        self.assertLess(checkout_index, gate_index)
        self.assertLess(setup_index, gate_index)

    def test_gate_skips_repository_dispatch_and_dispatch_stays_unchanged(self) -> None:
        doc = self._doc()
        triggers = doc.get("on", doc.get(True)) or {}
        # Автоматический путь merger/train не тронут.
        self.assertEqual(
            triggers["repository_dispatch"], {"types": ["meta-review"]}
        )
        self.assertIn("workflow_dispatch", triggers)
        self.assertNotIn("pull_request", triggers)
        # Job-level ref-guard для ручного dispatch сохранён как был.
        job_if = " ".join(
            str(doc["jobs"]["review"].get("if") or "").split()
        )
        self.assertEqual(
            job_if,
            "(github.event_name != 'workflow_dispatch' || "
            "github.ref == 'refs/heads/main')",
        )
        # Триггер-условие шага гейта: выполняем только на workflow_dispatch.
        gate_if = str(self._gate().get("if") or "")

        def gate_runs(event_name: str) -> bool:
            return (
                event_name == "workflow_dispatch"
                if gate_if == self.GATE_IF
                else True
            )

        self.assertTrue(gate_runs("workflow_dispatch"))
        self.assertFalse(gate_runs("repository_dispatch"))
        # Остальные шаги не получили workflow_dispatch-only условие гейта.
        for step in self._steps():
            if step.get("name") == self.GATE_NAME:
                continue
            self.assertNotEqual(
                str(step.get("if") or ""),
                self.GATE_IF,
                f"{step.get('name')}: условие гейта не должно расползаться",
            )


if __name__ == "__main__":
    unittest.main()
