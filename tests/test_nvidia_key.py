from __future__ import annotations

import contextlib
import io
import os
import unittest
from pathlib import Path
from unittest import mock

from scripts.nvidia_key import (
    main,
    numbered_family_names,
    select_review_key_name,
    select_secret_name,
)


class NvidiaKeyConfigTest(unittest.TestCase):
    def test_explicit_repo_alias_wins(self) -> None:
        name = select_secret_name(
            {"providers": {"nvidia": {"secret": "VERIFY_NVIDIA_API_KEY"}}},
            {"VERIFY_NVIDIA_API_KEY": "q2-value", "NVIDIA_API_KEY_2": "other"},
            "service",
        )
        self.assertEqual(name, "VERIFY_NVIDIA_API_KEY")

    def test_missing_alias_falls_back_to_dynamic_even_rotation(self) -> None:
        secrets = {
            "NVIDIA_API_KEY": "q1-value",
            "NVIDIA_API_KEY_1": "odd",
            "NVIDIA_API_KEY_2": "even-2",
            "NVIDIA_API_KEY_3": "odd-3",
            "NVIDIA_API_KEY_4": "even-4",
            "FAIN_NVIDIA_API_KEY": "not-generic",
        }
        config = {"providers": {"nvidia": {"secret": "VERIFY_NVIDIA_API_KEY"}}}
        self.assertEqual(select_secret_name(config, secrets, "service", 0), "NVIDIA_API_KEY_2")
        self.assertEqual(select_secret_name(config, secrets, "service", 1), "NVIDIA_API_KEY_4")
        self.assertEqual(select_secret_name(config, secrets, "service", 2), "NVIDIA_API_KEY_2")

    def test_new_even_key_is_discovered_without_config_changes(self) -> None:
        config = {"providers": {"nvidia": {"queue": "service"}}}
        before = {"NVIDIA_API_KEY_2": "two"}
        after = {**before, "NVIDIA_API_KEY_4": "four"}
        self.assertEqual(select_secret_name(config, before, "service", 1), "NVIDIA_API_KEY_2")
        self.assertEqual(select_secret_name(config, after, "service", 1), "NVIDIA_API_KEY_4")

    def test_q2_never_falls_back_to_q1_and_error_hides_values(self) -> None:
        with self.assertRaises(ValueError) as caught:
            select_secret_name({}, {"NVIDIA_API_KEY": "secret-q1", "NVIDIA_API_KEY_1": "odd"}, "service")
        self.assertNotIn("secret-q1", str(caught.exception))
        self.assertNotIn("odd", str(caught.exception))

    def test_q1_uses_odd_then_legacy_base(self) -> None:
        self.assertEqual(
            select_secret_name({}, {"NVIDIA_API_KEY_1": "one", "NVIDIA_API_KEY_3": "three"}, "issue", 1),
            "NVIDIA_API_KEY_3",
        )
        self.assertEqual(select_secret_name({}, {"NVIDIA_API_KEY": "base"}, "issue"), "NVIDIA_API_KEY")

    def test_config_queue_mismatch_is_fail_closed(self) -> None:
        config = {"providers": {"nvidia": {"secret": "VERIFY_NVIDIA_API_KEY", "queue": "issue"}}}
        with self.assertRaises(ValueError):
            select_secret_name(config, {"VERIFY_NVIDIA_API_KEY": "q2"}, "service")

    def test_main_reads_bounded_env_not_all_secrets_json(self) -> None:
        env = {
            "NVIDIA_API_KEY_2": "two",
            "NVIDIA_API_KEY_4": "four",
            "UNRELATED_SECRET": "must-not-be-read",
        }
        with mock.patch.dict(os.environ, env, clear=True), mock.patch(
            "sys.argv", ["nvidia_key.py", "--queue", "service", "--discriminator", "1"]
        ), contextlib.redirect_stdout(io.StringIO()) as stdout:
            self.assertEqual(main(), 0)
        self.assertEqual(stdout.getvalue().strip(), "NVIDIA_API_KEY_4")
        self.assertNotIn("must-not-be-read", stdout.getvalue())

    def test_main_uses_explicit_alias_from_config(self) -> None:
        env = {"VERIFY_NVIDIA_API_KEY": "q2", "NVIDIA_API_KEY_2": "two"}
        with mock.patch.dict(os.environ, env, clear=True), mock.patch(
            "sys.argv", ["nvidia_key.py", "--queue", "service"]
        ), contextlib.redirect_stdout(io.StringIO()) as stdout:
            self.assertEqual(main(), 0)
        self.assertEqual(stdout.getvalue().strip(), "VERIFY_NVIDIA_API_KEY")

    def test_main_auto_adds_key_4_for_multi_key(self) -> None:
        # Acceptance A-30: добавление NVIDIA_API_KEY_4 не требует правок
        # кода/переменных — следующий run видит его в Q2-rotation.
        env = {"NVIDIA_API_KEY_2": "two", "NVIDIA_API_KEY_4": "four"}
        with mock.patch.dict(os.environ, env, clear=True), mock.patch(
            "sys.argv",
            ["nvidia_key.py", "--queue", "service", "--discriminator", "1"],
        ), contextlib.redirect_stdout(io.StringIO()) as stdout:
            self.assertEqual(main(), 0)
        self.assertEqual(stdout.getvalue().strip(), "NVIDIA_API_KEY_4")

    def test_malformed_numbered_names_are_ignored(self) -> None:
        # Мусорные имена не становятся кандидатами: опрашивается только
        # канонический allowlist NVIDIA_API_KEY_1..16 (без _0/_02/_18/чужих).
        env = {
            "NVIDIA_API_KEY": "q1-base",
            "NVIDIA_API_KEY_0": "zero",
            "NVIDIA_API_KEY_02": "leading-zero",
            "NVIDIA_API_KEY_18": "out-of-range",
            "NVIDIA_API_KEY_X": "not-numeric",
            "FAIN_NVIDIA_API_KEY": "other-repo",
            "NVIDIA_API_KEY_2": "two",
        }
        with mock.patch.dict(os.environ, env, clear=True), mock.patch(
            "sys.argv", ["nvidia_key.py", "--queue", "service"]
        ), contextlib.redirect_stdout(io.StringIO()) as stdout:
            self.assertEqual(main(), 0)
        self.assertEqual(stdout.getvalue().strip(), "NVIDIA_API_KEY_2")

    def test_non_canonical_names_are_ignored_by_selector(self) -> None:
        secrets = {
            "NVIDIA_API_KEY_X": "x",
            "nvidia_api_key_2": "lower",
            "FAIN_NVIDIA_API_KEY": "other",
            "NVIDIA_API_KEY_4": "four",
        }
        self.assertEqual(
            select_secret_name({}, secrets, "service"), "NVIDIA_API_KEY_4"
        )

    def test_main_empty_q2_fails_closed_without_q1_and_hides_values(self) -> None:
        env = {"NVIDIA_API_KEY": "q1-value", "NVIDIA_API_KEY_1": "odd-value"}
        with mock.patch.dict(os.environ, env, clear=True), mock.patch(
            "sys.argv", ["nvidia_key.py", "--queue", "service"]
        ), contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(ValueError) as caught:
                main()
        self.assertIn("Q2", str(caught.exception))
        self.assertNotIn("q1-value", str(caught.exception))
        self.assertNotIn("odd-value", str(caught.exception))


class ReviewerKeyChainTest(unittest.TestCase):
    """Декларативная цепочка reviewer-ключа.

    Приоритет: explicit REVIEW_API_KEY -> SUBQ_API_KEY ->
    SUBQ_API_KEY_2..16 -> NVIDIA Q2. Возвращается только имя, никогда
    значение; пустая цепочка — fail-closed без подстановки чужого ключа.
    """

    CONFIG = {
        "providers": {
            "nvidia": {"secret": "VERIFY_NVIDIA_API_KEY", "queue": "service"},
            "subq": {"secret": "SUBQ_API_KEY", "key_index_start": 2},
        }
    }

    def test_explicit_review_key_wins_over_every_provider(self) -> None:
        secrets = {
            "REVIEW_API_KEY": "explicit",
            "SUBQ_API_KEY": "subq-base",
            "SUBQ_API_KEY_2": "subq-2",
            "VERIFY_NVIDIA_API_KEY": "nvidia-q2",
        }
        self.assertEqual(
            select_review_key_name(self.CONFIG, secrets), "REVIEW_API_KEY"
        )

    def test_subq_base_wins_over_numbered_and_nvidia(self) -> None:
        secrets = {
            "SUBQ_API_KEY": "subq-base",
            "SUBQ_API_KEY_2": "subq-2",
            "VERIFY_NVIDIA_API_KEY": "nvidia-q2",
        }
        self.assertEqual(select_review_key_name(self.CONFIG, secrets), "SUBQ_API_KEY")

    def test_subq_numbered_wins_when_base_missing(self) -> None:
        secrets = {"SUBQ_API_KEY_2": "subq-2", "VERIFY_NVIDIA_API_KEY": "nvidia-q2"}
        self.assertEqual(
            select_review_key_name(self.CONFIG, secrets), "SUBQ_API_KEY_2"
        )

    def test_nvidia_q2_is_last_fallback(self) -> None:
        secrets = {"NVIDIA_API_KEY_2": "nvidia-2", "NVIDIA_API_KEY_4": "nvidia-4"}
        self.assertEqual(
            select_review_key_name(self.CONFIG, secrets, discriminator=1),
            "NVIDIA_API_KEY_4",
        )

    def test_empty_chain_fails_closed_with_reason_and_no_values(self) -> None:
        with self.assertRaises(ValueError) as caught:
            select_review_key_name(self.CONFIG, {})
        message = str(caught.exception)
        self.assertIn("no available reviewer key", message)
        self.assertIn("Q2", message)

    def test_garbage_subq_names_are_ignored(self) -> None:
        # Опрашивается только канонический allowlist: _1 не существует,
        # _0/_02/_17/суффиксы/чужие префиксы не становятся кандидатами.
        secrets = {
            "SUBQ_API_KEY_1": "garbage-1",
            "SUBQ_API_KEY_0": "garbage-0",
            "SUBQ_API_KEY_02": "garbage-leading-zero",
            "SUBQ_API_KEY_17": "garbage-17",
            "SUBQ_API_KEY_X": "garbage-x",
            "SUBQ_API_KEY_2_EXTRA": "garbage-suffix",
            "FAIN_SUBQ_API_KEY": "other-repo",
            "SUBQ_API_KEY_4": "subq-4",
        }
        self.assertEqual(
            select_review_key_name(self.CONFIG, secrets), "SUBQ_API_KEY_4"
        )

    def test_alias_values_are_counted_once(self) -> None:
        # Одно ЗНАЧЕНИЕ под двумя именами — один ключ: второе имя не
        # становится отдельным кандидатом.
        secrets = {"SUBQ_API_KEY": "same", "SUBQ_API_KEY_2": "same"}
        self.assertEqual(
            numbered_family_names(secrets, "SUBQ_API_KEY", 2), ["SUBQ_API_KEY"]
        )

    def test_declarative_start_index_is_honored_not_lowered(self) -> None:
        secrets = {"SUBQ_API_KEY_2": "two", "SUBQ_API_KEY_3": "three"}
        config = {"providers": {"subq": {"secret": "SUBQ_API_KEY", "key_index_start": 3}}}
        self.assertEqual(
            numbered_family_names(secrets, "SUBQ_API_KEY", 3), ["SUBQ_API_KEY_3"]
        )
        # Старт ниже канона (1) не опускает опрос до _1.
        self.assertEqual(
            numbered_family_names({"SUBQ_API_KEY_1": "one", "SUBQ_API_KEY_2": "two"}, "SUBQ_API_KEY", 1),
            ["SUBQ_API_KEY_2"],
        )

    def test_chain_main_reads_bounded_env_only(self) -> None:
        env = {
            "SUBQ_API_KEY_2": "subq-two",
            "UNRELATED_SECRET": "must-not-be-read",
        }
        with mock.patch.dict(os.environ, env, clear=True), mock.patch(
            "sys.argv", ["nvidia_key.py", "--chain", "review"]
        ), contextlib.redirect_stdout(io.StringIO()) as stdout:
            self.assertEqual(main(), 0)
        self.assertEqual(stdout.getvalue().strip(), "SUBQ_API_KEY_2")
        self.assertNotIn("must-not-be-read", stdout.getvalue())


class WorkflowKeyContractTest(unittest.TestCase):
    def test_meta_review_uses_declarative_key_chain_without_secret_dump(self) -> None:
        # Reviewer-ключ выбирается единым селектором nvidia_key.py по цепочке
        # REVIEW_API_KEY -> SubQ family -> NVIDIA Q2; значение приходит
        # динамически по имени из outputs. Полный toJSON(secrets) запрещён.
        workflow = (
            Path(__file__).parents[1] / ".github" / "workflows" / "meta-review.yml"
        ).read_text()
        self.assertNotIn("toJSON(secrets)", workflow)
        self.assertNotIn("ALL_SECRETS_JSON", workflow)
        self.assertIn("python scripts/nvidia_key.py", workflow)
        self.assertIn("--chain review", workflow)
        self.assertIn("secrets[steps.review-key.outputs.name]", workflow)
        # Base NVIDIA_API_KEY (Q1, без суффикса) не передаётся нигде.
        self.assertNotRegex(workflow, r"secrets\.NVIDIA_API_KEY(?!_)")
        # Значение не идёт через env-файл и не разыменовывается в shell.
        self.assertNotIn('>> "$GITHUB_ENV"', workflow)
        self.assertNotIn("REVIEW_API_KEY=${!", workflow)

    def test_config_is_declarative_and_has_no_values(self) -> None:
        config = (Path(__file__).parents[1] / "fah.config.yml").read_text()
        self.assertIn("providers:", config)
        self.assertIn("secret: VERIFY_NVIDIA_API_KEY", config)
        self.assertIn("queue: service", config)
        self.assertIn("secret: SUBQ_API_KEY", config)
        self.assertNotIn("NVIDIA_API_KEY_2\"", config)


if __name__ == "__main__":
    unittest.main()
