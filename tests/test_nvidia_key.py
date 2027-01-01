from __future__ import annotations

import contextlib
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from scripts.nvidia_key import (
    bounded_secret_values,
    main,
    numbered_family_names,
    review_key_chain,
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

    def test_non_ascii_digits_are_rejected_by_selector(self) -> None:
        with self.assertRaises(ValueError):
            select_secret_name(
                {},
                {"NVIDIA_API_KEY_²": "superscript", "NVIDIA_API_KEY_٢": "arabic"},
                "service",
            )
        self.assertEqual(
            select_secret_name(
                {},
                {
                    "NVIDIA_API_KEY_²": "superscript",
                    "NVIDIA_API_KEY_٢": "arabic",
                    "NVIDIA_API_KEY_4": "four",
                },
                "service",
            ),
            "NVIDIA_API_KEY_4",
        )

    def test_huge_numbered_secret_name_is_ignored_not_crash(self) -> None:
        # P4 аудит: int('9'*10000) бросает ValueError (лимит int_max_str_digits);
        # мусорное имя с гигантским номером не должно ронять выбор ключа.
        huge = "9" * 10000
        secrets = {
            f"NVIDIA_API_KEY_{huge}": "evil-giant",
            "NVIDIA_API_KEY_2": "two",
        }
        self.assertEqual(
            select_secret_name({}, secrets, "service"), "NVIDIA_API_KEY_2"
        )

    def test_bounded_secret_values_includes_config_provider_secrets_and_checks_queue(self) -> None:
        env = {
            "CUSTOM_NVIDIA_SECRET": "custom-nvidia",
            "CUSTOM_OTHER_SECRET": "custom-other",
            "UNRELATED_SECRET": "must-not-be-read",
        }
        config_service = {
            "providers": {
                "nvidia": {"secret": "CUSTOM_NVIDIA_SECRET", "queue": "service"},
                "other": {"secret": "CUSTOM_OTHER_SECRET"},
            }
        }
        self.assertEqual(
            bounded_secret_values(env, config_service, queue="service"),
            {
                "CUSTOM_NVIDIA_SECRET": "custom-nvidia",
                "CUSTOM_OTHER_SECRET": "custom-other",
            },
        )
        # При несовпадении providers.nvidia.queue с целевой очередью секрет не берётся.
        self.assertEqual(
            bounded_secret_values(env, config_service, queue="issue"),
            {"CUSTOM_OTHER_SECRET": "custom-other"},
        )

    def test_main_uses_custom_nvidia_secret_from_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "fah.config.yml"
            path.write_text(
                "providers:\n  nvidia:\n    secret: CUSTOM_NVIDIA_SECRET\n    queue: service\n",
                encoding="utf-8",
            )
            env = {
                "CUSTOM_NVIDIA_SECRET": "custom-q2",
                "NVIDIA_API_KEY_2": "two",
                "UNRELATED_SECRET": "must-not-be-read",
            }
            with mock.patch.dict(os.environ, env, clear=True), mock.patch(
                "sys.argv",
                ["nvidia_key.py", "--queue", "service", "--config", str(path)],
            ), contextlib.redirect_stdout(io.StringIO()) as stdout:
                self.assertEqual(main(), 0)
        self.assertEqual(stdout.getvalue().strip(), "CUSTOM_NVIDIA_SECRET")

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

    Порядок и имена задаёт владелец в ``review.key_chain``: сейчас
    ``subq-6 -> subq-5 -> nvidia`` (НЕ ascending). Возвращается только имя,
    никогда значение; пустая цепочка/мусор не подменяются чужим ключом.
    """

    CONFIG = {
        "providers": {
            "nvidia": {"secret": "VERIFY_NVIDIA_API_KEY", "queue": "service"},
            "subq": {"secret": "SUBQ_API_KEY", "key_index_start": 2},
        },
        "review": {"key_chain": ["subq-6", "subq-5", "nvidia"]},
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

    def test_explicit_override_wins_even_with_empty_chain(self) -> None:
        # Override проверяется до чтения цепочки: пустой конфиг не мешает.
        self.assertEqual(
            select_review_key_name(
                {"review": {"key_chain": []}}, {"REVIEW_API_KEY": "explicit"}
            ),
            "REVIEW_API_KEY",
        )

    def test_owner_order_six_then_five_not_ascending(self) -> None:
        # Порядок из конфига, а не ascending семейства: _6 раньше _5,
        # хотя _5 «меньше». Base не в цепочке и не подменяет её.
        secrets = {
            "SUBQ_API_KEY": "subq-base",
            "SUBQ_API_KEY_5": "subq-5",
            "SUBQ_API_KEY_6": "subq-6",
        }
        self.assertEqual(
            select_review_key_name(self.CONFIG, secrets), "SUBQ_API_KEY_6"
        )

    def test_missing_six_falls_to_five(self) -> None:
        secrets = {
            "SUBQ_API_KEY_6": "",
            "SUBQ_API_KEY_5": "subq-5",
            "VERIFY_NVIDIA_API_KEY": "nvidia-q2",
        }
        self.assertEqual(
            select_review_key_name(self.CONFIG, secrets), "SUBQ_API_KEY_5"
        )

    def test_missing_six_and_five_falls_to_nvidia(self) -> None:
        secrets = {
            "SUBQ_API_KEY_6": "",
            "SUBQ_API_KEY_5": "",
            "VERIFY_NVIDIA_API_KEY": "nvidia-q2",
        }
        self.assertEqual(
            select_review_key_name(self.CONFIG, secrets), "VERIFY_NVIDIA_API_KEY"
        )

    def test_nvidia_entry_is_last_fallback_even_if_declared_first(self) -> None:
        config = {**self.CONFIG, "review": {"key_chain": ["nvidia", "subq-6"]}}
        self.assertEqual(
            review_key_chain(config), ["SUBQ_API_KEY_6", "nvidia"]
        )
        secrets = {"SUBQ_API_KEY_6": "subq-6", "VERIFY_NVIDIA_API_KEY": "nvidia-q2"}
        self.assertEqual(
            select_review_key_name(config, secrets), "SUBQ_API_KEY_6"
        )

    def test_declared_subq_base_wins_when_listed(self) -> None:
        config = {**self.CONFIG, "review": {"key_chain": ["subq", "subq-6", "nvidia"]}}
        secrets = {
            "SUBQ_API_KEY": "subq-base",
            "SUBQ_API_KEY_6": "subq-6",
            "VERIFY_NVIDIA_API_KEY": "nvidia-q2",
        }
        self.assertEqual(
            select_review_key_name(config, secrets), "SUBQ_API_KEY"
        )

    def test_declared_numbered_wins_when_base_missing(self) -> None:
        config = {**self.CONFIG, "review": {"key_chain": ["subq", "subq-6", "nvidia"]}}
        secrets = {"SUBQ_API_KEY_6": "subq-6", "VERIFY_NVIDIA_API_KEY": "nvidia-q2"}
        self.assertEqual(
            select_review_key_name(config, secrets), "SUBQ_API_KEY_6"
        )

    def test_nvidia_q2_is_last_fallback(self) -> None:
        secrets = {"NVIDIA_API_KEY_2": "nvidia-2", "NVIDIA_API_KEY_4": "nvidia-4"}
        self.assertEqual(
            select_review_key_name(self.CONFIG, secrets, discriminator=1),
            "NVIDIA_API_KEY_4",
        )

    def test_nvidia_entry_never_substitutes_subq_key(self) -> None:
        config = {**self.CONFIG, "review": {"key_chain": ["nvidia"]}}
        with self.assertRaises(ValueError) as caught:
            select_review_key_name(config, {"SUBQ_API_KEY_6": "subq-six"})
        self.assertNotIn("subq-six", str(caught.exception))

    def test_empty_chain_fails_closed_with_reason_and_no_values(self) -> None:
        with self.assertRaises(ValueError) as caught:
            select_review_key_name(self.CONFIG, {})
        message = str(caught.exception)
        self.assertIn("no available reviewer key", message)
        self.assertIn("Q2", message)
        self.assertIn("SUBQ_API_KEY_6", message)

    def test_explicit_empty_chain_fails_closed(self) -> None:
        config = {"review": {"key_chain": []}}
        with self.assertRaises(ValueError) as caught:
            select_review_key_name(config, {"SUBQ_API_KEY_6": "subq-six"})
        message = str(caught.exception)
        self.assertIn("no available reviewer key", message)
        self.assertIn("empty", message)
        self.assertNotIn("subq-six", message)

    def test_missing_key_chain_fails_closed(self) -> None:
        with self.assertRaises(ValueError) as caught:
            select_review_key_name({}, {"SUBQ_API_KEY_6": "subq-six"})
        message = str(caught.exception)
        self.assertIn("no available reviewer key", message)
        self.assertIn("review.key_chain", message)
        self.assertNotIn("subq-six", message)

    def test_non_list_chain_fails_closed(self) -> None:
        with self.assertRaises(ValueError) as caught:
            select_review_key_name(
                {"review": {"key_chain": "subq-6"}}, {"SUBQ_API_KEY_6": "subq-six"}
            )
        message = str(caught.exception)
        self.assertIn("must be a list", message)
        self.assertNotIn("subq-six", message)

    def test_chain_honors_declarative_start_index(self) -> None:
        # key_index_start=7: _6 ниже старта не опрашивается, _7 — да.
        config = {
            "providers": {"subq": {"secret": "SUBQ_API_KEY", "key_index_start": 7}},
            "review": {"key_chain": ["subq-6", "subq-7"]},
        }
        secrets = {"SUBQ_API_KEY_6": "six", "SUBQ_API_KEY_7": "seven"}
        self.assertEqual(
            select_review_key_name(config, secrets), "SUBQ_API_KEY_7"
        )

    def test_non_canonical_family_prefix_fails_closed(self) -> None:
        config = {
            "providers": {"subq": {"secret": "OTHER_API_KEY"}},
            "review": {"key_chain": ["subq-6"]},
        }
        with self.assertRaises(ValueError) as caught:
            select_review_key_name(config, {"OTHER_API_KEY_6": "other-six"})
        message = str(caught.exception)
        self.assertIn("SUBQ_API_KEY", message)
        self.assertNotIn("other-six", message)

    def test_nvidia_entry_rejects_cross_provider_alias(self) -> None:
        # Конфиг с nvidia.secret, указывающим на SubQ-ключ, не подменяет
        # провайдера: fail-closed, значение не утекает.
        config = {
            "providers": {"nvidia": {"secret": "SUBQ_API_KEY", "queue": "service"}},
            "review": {"key_chain": ["nvidia"]},
        }
        with self.assertRaises(ValueError) as caught:
            select_review_key_name(config, {"SUBQ_API_KEY": "subq-base"})
        message = str(caught.exception)
        self.assertIn("cross-provider", message)
        self.assertNotIn("subq-base", message)

    def test_garbage_chain_names_are_ignored(self) -> None:
        # Канон allowlist: _1 не существует, _0/_02/_17/чужие формы/не-строки
        # не становятся кандидатами; валидная запись после мусора работает.
        config = {
            "review": {
                "key_chain": [
                    "subq-1",
                    "subq-0",
                    "subq-02",
                    "subq-17",
                    "SUBQ_API_KEY_6",
                    "subq_6",
                    "",
                    "nvidia-2",
                    6,
                    None,
                    "subq-6",
                ]
            }
        }
        self.assertEqual(review_key_chain(config), ["SUBQ_API_KEY_6"])
        self.assertEqual(
            select_review_key_name(config, {"SUBQ_API_KEY_6": "subq-six"}),
            "SUBQ_API_KEY_6",
        )

    def test_huge_subq_index_fails_closed_without_valueerror(self) -> None:
        # P4 аудит: subq-<10000 цифр> не должен валить review_key_chain
        # сырым ValueError из int(raw) — запись считается мусором и
        # игнорируется, валидная после неё продолжает работать.
        huge = "9" * 10000
        config = {
            "review": {"key_chain": [f"subq-{huge}", "subq-6", "nvidia"]}
        }
        self.assertEqual(review_key_chain(config), ["SUBQ_API_KEY_6", "nvidia"])
        self.assertEqual(
            select_review_key_name(config, {"SUBQ_API_KEY_6": "subq-six"}),
            "SUBQ_API_KEY_6",
        )
        with self.assertRaises(ValueError) as caught:
            review_key_chain({"review": {"key_chain": [f"subq-{huge}"]}})
        self.assertIn("no valid entries", str(caught.exception))
        self.assertNotIn(huge, str(caught.exception))

    def test_chain_with_only_garbage_fails_closed(self) -> None:
        config = {"review": {"key_chain": ["subq-1", "subq-17", "nope", ""]}}
        with self.assertRaises(ValueError) as caught:
            select_review_key_name(config, {"SUBQ_API_KEY_6": "subq-six"})
        self.assertIn("no valid entries", str(caught.exception))

    def test_garbage_subq_names_are_ignored(self) -> None:
        # Опрашивается только канонический allowlist: _1 не существует,
        # _0/_02/_17/суффиксы/чужие префиксы не становятся кандидатами.
        config = {"review": {"key_chain": ["subq-4"]}}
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
            select_review_key_name(config, secrets), "SUBQ_API_KEY_4"
        )

    def test_declared_chain_does_not_substitute_unlisted_family_key(self) -> None:
        # Нет _6 в цепочке из одного имени: _5 НЕ подставляется.
        config = {"review": {"key_chain": ["subq-6"]}}
        with self.assertRaises(ValueError) as caught:
            select_review_key_name(config, {"SUBQ_API_KEY_5": "subq-five"})
        message = str(caught.exception)
        self.assertIn("SUBQ_API_KEY_6", message)
        self.assertNotIn("subq-five", message)

    def test_duplicate_entries_are_collapsed(self) -> None:
        config = {
            "review": {"key_chain": ["subq-6", "nvidia", "subq-6", "nvidia"]}
        }
        self.assertEqual(review_key_chain(config), ["SUBQ_API_KEY_6", "nvidia"])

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
            "NVIDIA_API_KEY_2": "nvidia-two",
            "UNRELATED_SECRET": "must-not-be-read",
        }
        with mock.patch.dict(os.environ, env, clear=True), mock.patch(
            "sys.argv", ["nvidia_key.py", "--chain", "review"]
        ), contextlib.redirect_stdout(io.StringIO()) as stdout:
            self.assertEqual(main(), 0)
        self.assertEqual(stdout.getvalue().strip(), "NVIDIA_API_KEY_2")
        self.assertNotIn("must-not-be-read", stdout.getvalue())

    def test_main_reads_chain_order_from_config_file(self) -> None:
        # Порядок берётся из файла, а не из кода: [subq-5, subq-6] -> _5.
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "fah.config.yml"
            path.write_text(
                "review:\n  key_chain: [subq-5, subq-6]\n", encoding="utf-8"
            )
            env = {"SUBQ_API_KEY_5": "five", "SUBQ_API_KEY_6": "six"}
            with mock.patch.dict(os.environ, env, clear=True), mock.patch(
                "sys.argv",
                ["nvidia_key.py", "--chain", "review", "--config", str(path)],
            ), contextlib.redirect_stdout(io.StringIO()) as stdout:
                self.assertEqual(main(), 0)
        self.assertEqual(stdout.getvalue().strip(), "SUBQ_API_KEY_5")


class WorkflowKeyContractTest(unittest.TestCase):
    def test_meta_review_uses_declarative_key_chain_without_secret_dump(self) -> None:
        # Reviewer-ключ выбирается единым селектором nvidia_key.py по
        # декларативной цепочке review.key_chain; значение приходит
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
        # Порядок reviewer-цепочки задаёт владелец: только имена, не значения.
        self.assertIn("key_chain: [nvidia]", config)
        self.assertIn("key_env: NVIDIA_API_KEY_2", config)
        self.assertNotIn("NVIDIA_API_KEY_2\"", config)


class ConfigReadBoundsTest(unittest.TestCase):
    """Bounded чтение fah.config.yml: oversize/симлинк — fail-closed."""

    def test_at_limit_config_is_read(self) -> None:
        from scripts import nvidia_key

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "fah.config.yml"
            raw = "providers: {}\n"
            path.write_text(raw, encoding="utf-8")
            with mock.patch.object(nvidia_key, "MAX_CONFIG_BYTES", len(raw)):
                self.assertEqual(
                    nvidia_key._read_config_text(path), raw
                )

    def test_oversized_config_is_rejected(self) -> None:
        from scripts import nvidia_key

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "fah.config.yml"
            raw = "providers: {}\n"
            path.write_text(raw, encoding="utf-8")
            with mock.patch.object(
                nvidia_key, "MAX_CONFIG_BYTES", len(raw) - 1
            ):
                with self.assertRaisesRegex(OSError, "exceeds"):
                    nvidia_key._read_config_text(path)

    def test_symlink_config_is_rejected(self) -> None:
        from scripts import nvidia_key

        with tempfile.TemporaryDirectory() as tmp:
            real = Path(tmp) / "real.yml"
            real.write_text("providers: {}\n", encoding="utf-8")
            link = Path(tmp) / "fah.config.yml"
            try:
                link.symlink_to(real)
            except (OSError, NotImplementedError):
                self.skipTest("symlinks are not supported on this platform")
            with self.assertRaises(OSError):
                nvidia_key._read_config_text(link)

    def test_main_uses_bounded_config_read_at_limit(self) -> None:
        from scripts import nvidia_key

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "fah.config.yml"
            raw = "review:\n  key_chain: [subq-5]\n"
            path.write_text(raw, encoding="utf-8")
            env = {"SUBQ_API_KEY_5": "five"}
            with mock.patch.object(
                nvidia_key, "MAX_CONFIG_BYTES", len(raw)
            ), mock.patch.dict(os.environ, env, clear=True), mock.patch(
                "sys.argv",
                ["nvidia_key.py", "--chain", "review", "--config", str(path)],
            ), contextlib.redirect_stdout(io.StringIO()) as stdout:
                self.assertEqual(main(), 0)
            self.assertEqual(stdout.getvalue().strip(), "SUBQ_API_KEY_5")

    def test_main_rejects_oversized_config(self) -> None:
        from scripts import nvidia_key

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "fah.config.yml"
            raw = "review:\n  key_chain: [subq-5]\n"
            path.write_text(raw, encoding="utf-8")
            env = {"SUBQ_API_KEY_5": "five"}
            with mock.patch.object(
                nvidia_key, "MAX_CONFIG_BYTES", len(raw) - 1
            ), mock.patch.dict(os.environ, env, clear=True), mock.patch(
                "sys.argv",
                ["nvidia_key.py", "--chain", "review", "--config", str(path)],
            ):
                with self.assertRaisesRegex(OSError, "exceeds"):
                    main()

    def test_main_rejects_symlink_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            real = Path(tmp) / "real.yml"
            real.write_text("review:\n  key_chain: [subq-5]\n", encoding="utf-8")
            link = Path(tmp) / "fah.config.yml"
            try:
                link.symlink_to(real)
            except (OSError, NotImplementedError):
                self.skipTest("symlinks are not supported on this platform")
            env = {"SUBQ_API_KEY_5": "five"}
            with mock.patch.dict(os.environ, env, clear=True), mock.patch(
                "sys.argv",
                ["nvidia_key.py", "--chain", "review", "--config", str(link)],
            ):
                with self.assertRaises(OSError):
                    main()

if __name__ == "__main__":
    unittest.main()
