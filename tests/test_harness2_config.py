"""Тесты декларативной секции ``review.harness2`` (Harness², fah-verify#77).

Покрываются:
- секция отсутствует = ок (валидатор молчит, схема выключена);
- валидная секция парсится в конфиг-объект (enabled — выключатель схемы:
  false валидирует секцию, но движок не включает; в реальном конфиге
  схема включена владельцем);
- каждое нарушение (тип, диапазон, enum, кросс-поля, неизвестный/лишний
  ключ, существование потоков в review.streams) — StreamConfigError
  с ясным сообщением: fail-closed, без молчаливых default'ов;
- env-оверрайды REVIEW_HARNESS2_* перекрывают файл тем же правилом
  мусора: невалидное значение — ошибка, не тихий дефолт.
"""
from __future__ import annotations

import copy
import sys
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import review_streams  # noqa: E402
from review_streams import (  # noqa: E402
    StreamConfigError,
    harness2_config,
    load_config,
    validate_harness2,
)


def _good_section() -> dict:
    """Валидная секция (значения владельца из fah.config.yml, fah-verify#77)."""
    return {
        "enabled": False,
        "candidates": 2,
        "min_candidates": 1,
        "candidate_streams": [1, 2],
        "assembler_stream": 3,
        "strategies": ["focused", "adversarial"],
        "memory_modes": ["retrieved", "baseline"],
        "assembler_reserve_seconds": 300,
        "merge_policy": "synthesis",
        "fallback_policy": "consensus_or_reject",
        "scope": ["single_call"],
    }


def _config_with(section: dict | None) -> dict:
    streams = load_config()["review"]["streams"]
    review: dict = {"streams": streams}
    if section is not None:
        review["harness2"] = section
    return {"review": review}


class Harness2SectionAbsentTest(unittest.TestCase):
    def test_no_section_is_ok_and_means_disabled(self) -> None:
        # Секция целиком опциональна: нет секции — валидатор молчит,
        # поведение по умолчанию — схема выключена (None, не дефолт).
        for config in ({"review": {"streams": [
            {"stream_id": 1, "models": ["a/b"]},
        ]}}, {}):
            self.assertIsNone(harness2_config(config, env={}))

    def test_real_config_has_no_harness2_drift(self) -> None:
        # Реальный fah.config.yml валиден и схема включена (PR3: движок PR2
        # уже в стеке, включение — один флаг enabled; opt-out через
        # enabled: false или env REVIEW_HARNESS2_ENABLED=0).
        parsed = harness2_config(load_config(), env={})
        self.assertIsNotNone(parsed)
        self.assertTrue(parsed["enabled"])
        self.assertEqual(parsed["candidates"], 2)
        self.assertEqual(parsed["min_candidates"], 1)
        self.assertEqual(list(parsed["candidate_streams"]), [1, 2])
        self.assertEqual(parsed["assembler_stream"], 3)
        self.assertEqual(list(parsed["strategies"]), ["focused", "adversarial"])
        self.assertEqual(
            list(parsed["memory_modes"]), ["retrieved", "baseline"]
        )
        self.assertEqual(parsed["assembler_reserve_seconds"], 300)
        self.assertEqual(parsed["merge_policy"], "synthesis")
        self.assertEqual(parsed["fallback_policy"], "consensus_or_reject")
        self.assertEqual(list(parsed["scope"]), ["single_call"])


class Harness2ValidSectionTest(unittest.TestCase):
    def test_valid_section_roundtrip(self) -> None:
        parsed = harness2_config(_config_with(_good_section()), env={})
        self.assertEqual(parsed["enabled"], False)
        self.assertEqual(parsed["candidates"], 2)
        self.assertEqual(parsed["min_candidates"], 1)
        self.assertEqual(parsed["candidate_streams"], (1, 2))
        self.assertEqual(parsed["assembler_stream"], 3)
        self.assertEqual(parsed["strategies"], ("focused", "adversarial"))
        self.assertEqual(parsed["memory_modes"], ("retrieved", "baseline"))
        self.assertEqual(parsed["assembler_reserve_seconds"], 300)
        self.assertEqual(parsed["merge_policy"], "synthesis")
        self.assertEqual(parsed["fallback_policy"], "consensus_or_reject")
        self.assertEqual(parsed["scope"], ("single_call",))

    def test_enabled_true_is_accepted(self) -> None:
        section = {**_good_section(), "enabled": True}
        self.assertTrue(harness2_config(_config_with(section), env={})["enabled"])

    def test_validate_harness2_returns_same_shape(self) -> None:
        # Прямой вызов валидатора (без config) не сверяет потоки, но
        # типы/enum'ы/кросс-поля проверяет так же.
        parsed = validate_harness2(_good_section(), env={})
        self.assertEqual(parsed["candidates"], 2)
        self.assertEqual(parsed["candidate_streams"], (1, 2))

    def test_disabled_section_is_validated_but_engine_stays_off(self) -> None:
        # enabled=false: секция валидируется полностью (мусор в любом
        # поле — ошибка), а включение движка решает только поле enabled.
        section = {**_good_section(), "merge_policy": "garbage"}
        with self.assertRaises(StreamConfigError):
            harness2_config(_config_with(section), env={})
        self.assertFalse(harness2_config(_config_with(_good_section()), env={})["enabled"])


class Harness2InvalidSectionTest(unittest.TestCase):
    def test_missing_key_fails_closed(self) -> None:
        # Отсутствующий ключ — fail-closed ошибка, а не молчаливый дефолт.
        for field in _good_section():
            section = {
                key: value
                for key, value in _good_section().items()
                if key != field
            }
            with self.subTest(missing=field):
                with self.assertRaises(StreamConfigError) as caught:
                    harness2_config(_config_with(section), env={})
                self.assertIn(field, str(caught.exception))

    def test_unknown_key_fails_closed(self) -> None:
        # Лишний ключ = дрейф схемы: отклоняется явно (схема будет
        # меняться, совместимость «по умолчанию» запрещена).
        section = {**_good_section(), "unknown_field": 1}
        with self.assertRaises(StreamConfigError) as caught:
            harness2_config(_config_with(section), env={})
        self.assertIn("unknown_field", str(caught.exception))

    def test_garbage_values_fail_closed(self) -> None:
        base = _good_section()
        cases = {
            "enabled": ("yes", 1, "true", None),
            "candidates": (0, -1, "2", 1.5, True, None),
            "min_candidates": (0, True, "1", None),
            "assembler_stream": (0, "3", True, None),
            "assembler_reserve_seconds": (0, -5, "300", True, None),
            "candidate_streams": ([], [0], [-1], ["1"], ["1", 1], "1,2", None),
            "strategies": ([], ["", "x"], ["a", 1], "focused", None),
            "memory_modes": ([], [""], [None], "retrieved", None),
            "scope": ([], "single_call", [3], None),
            "merge_policy": ("blind_vote", "", 7, None),
            "fallback_policy": ("reject", "", None),
        }
        for field, bad_values in cases.items():
            for bad in bad_values:
                with self.subTest(field=field, value=bad):
                    section = {**base, field: bad}
                    with self.assertRaises(StreamConfigError):
                        harness2_config(_config_with(section), env={})

    def test_enum_policies_accept_only_canonical_values(self) -> None:
        # Расширение enum'а — явная правка кода, а не тихое принятие.
        for field, allowed in (
            ("merge_policy", ("synthesis", "blind")),
            ("fallback_policy", ("consensus_or_reject",)),
        ):
            for value in allowed:
                section = {**_good_section(), field: value}
                harness2_config(_config_with(section), env={})
            with self.subTest(field=field):
                section = {**_good_section(), field: "definitely-not-a-policy"}
                with self.assertRaises(StreamConfigError) as caught:
                    harness2_config(_config_with(section), env={})
                self.assertIn(field, str(caught.exception))

    def test_min_candidates_above_candidates_fails_closed(self) -> None:
        section = {**_good_section(), "candidates": 2, "min_candidates": 3}
        with self.assertRaises(StreamConfigError) as caught:
            harness2_config(_config_with(section), env={})
        self.assertIn("min_candidates", str(caught.exception))

    def test_section_not_a_mapping_fails_closed(self) -> None:
        for bad in ([1], "yes", 3):
            with self.subTest(value=bad):
                with self.assertRaises(StreamConfigError):
                    harness2_config(_config_with(bad), env={})

    def test_unknown_streams_fail_closed(self) -> None:
        # candidate_streams/assembler_stream обязаны существовать в
        # review.streams (сверка с декларативным конфигом, не с константой).
        for field, value in (
            ("candidate_streams", [1, 99]),
            ("candidate_streams", [42]),
            ("assembler_stream", 99),
            ("assembler_stream", 11),
        ):
            with self.subTest(field=field, value=value):
                section = {**_good_section(), field: value}
                with self.assertRaises(StreamConfigError) as caught:
                    harness2_config(_config_with(section), env={})
                self.assertIn("review.streams", str(caught.exception))

    def test_assembler_stream_must_not_be_a_candidate(self) -> None:
        section = {**_good_section(), "candidate_streams": [1, 3]}
        with self.assertRaises(StreamConfigError) as caught:
            harness2_config(_config_with(section), env={})
        self.assertIn("assembler_stream", str(caught.exception))

    def test_duplicate_candidate_streams_fail_closed(self) -> None:
        section = {**_good_section(), "candidate_streams": [1, 1]}
        with self.assertRaises(StreamConfigError) as caught:
            harness2_config(_config_with(section), env={})
        self.assertIn("duplicate", str(caught.exception))


class Harness2EnvOverridesTest(unittest.TestCase):
    def test_env_overrides_file(self) -> None:
        config = _config_with(_good_section())
        parsed = harness2_config(config, env={"REVIEW_HARNESS2_ENABLED": "true"})
        self.assertTrue(parsed["enabled"])
        parsed = harness2_config(
            config, env={"REVIEW_HARNESS2_CANDIDATES": "4"}
        )
        self.assertEqual(parsed["candidates"], 4)
        parsed = harness2_config(
            config, env={"REVIEW_HARNESS2_CANDIDATE_STREAMS": "2,1"}
        )
        self.assertEqual(parsed["candidate_streams"], (2, 1))
        parsed = harness2_config(
            config, env={"REVIEW_HARNESS2_ASSEMBLER_STREAM": "6"}
        )
        self.assertEqual(parsed["assembler_stream"], 6)
        parsed = harness2_config(
            config, env={"REVIEW_HARNESS2_MERGE_POLICY": "blind"}
        )
        self.assertEqual(parsed["merge_policy"], "blind")
        parsed = harness2_config(
            config, env={"REVIEW_HARNESS2_FALLBACK_POLICY": "consensus_or_reject"}
        )
        self.assertEqual(parsed["fallback_policy"], "consensus_or_reject")
        parsed = harness2_config(
            config,
            env={
                "REVIEW_HARNESS2_CANDIDATES": "3",
                "REVIEW_HARNESS2_MIN_CANDIDATES": "2",
            },
        )
        self.assertEqual(parsed["candidates"], 3)
        self.assertEqual(parsed["min_candidates"], 2)

    def test_env_bool_is_strict(self) -> None:
        config = _config_with(_good_section())
        for raw, expected in (
            ("1", True),
            ("true", True),
            ("yes", True),
            ("0", False),
            ("false", False),
            ("no", False),
        ):
            with self.subTest(raw=raw):
                parsed = harness2_config(
                    config, env={"REVIEW_HARNESS2_ENABLED": raw}
                )
                self.assertEqual(parsed["enabled"], expected)

    def test_env_garbage_fails_closed(self) -> None:
        # Env-мусор — ошибка, а не тихий дефолт. Само значение env в
        # сообщении не возвращается (канон provider_limits: значения env
        # не логируются) — для заведомо секретоподобных значений.
        config = _config_with(_good_section())
        cases = {
            "REVIEW_HARNESS2_ENABLED": ("TRUE", "on", "2", "da"),
            "REVIEW_HARNESS2_CANDIDATES": ("two", "0", "-1", "+2"),
            "REVIEW_HARNESS2_MIN_CANDIDATES": ("zero", "0", "1.0"),
            "REVIEW_HARNESS2_CANDIDATE_STREAMS": ("1,,2", "1;2", "x", "0", "1,1", "1,"),
            "REVIEW_HARNESS2_ASSEMBLER_STREAM": ("third", "0", "-3"),
            "REVIEW_HARNESS2_MERGE_POLICY": ("SYNTHESIS", "vote"),
            "REVIEW_HARNESS2_FALLBACK_POLICY": ("consensus_or_rejects", "REJECT"),
        }
        for name, bad_values in cases.items():
            for bad in bad_values:
                with self.subTest(name=name, value=bad):
                    with self.assertRaises(StreamConfigError):
                        harness2_config(config, env={name: bad})

    def test_env_garbage_message_does_not_echo_value(self) -> None:
        # Канон provider_limits: значение env в ошибку не попадает —
        # в поле enum мог оказаться секрет.
        config = _config_with(_good_section())
        with self.assertRaises(StreamConfigError) as caught:
            harness2_config(
                config, env={"REVIEW_HARNESS2_MERGE_POLICY": "sk-secret-value"}
            )
        self.assertNotIn("sk-secret-value", str(caught.exception))

    def test_empty_env_value_means_unset(self) -> None:
        # Пустое значение env = переменная не задана (как в provider_limits),
        # значения берутся из файла; окружение с прочим мусором не мешает.
        config = _config_with(_good_section())
        parsed = harness2_config(
            config,
            env={"REVIEW_HARNESS2_CANDIDATES": "", "OTHER": "x"},
        )
        self.assertEqual(parsed["candidates"], 2)

    def test_env_garbage_fails_even_without_section(self) -> None:
        # Мусорный override не игнорируется молча, даже когда секции нет.
        for name, bad in (
            ("REVIEW_HARNESS2_ENABLED", "maybe"),
            ("REVIEW_HARNESS2_CANDIDATES", "0"),
            ("REVIEW_HARNESS2_MERGE_POLICY", "garbage"),
        ):
            with self.subTest(name=name):
                with self.assertRaises(StreamConfigError):
                    harness2_config(
                        {"review": {"streams": [
                            {"stream_id": 1, "models": ["a/b"]},
                        ]}},
                        env={name: bad},
                    )

    def test_unknown_harness2_env_name_fails_closed(self) -> None:
        # Неизвестный REVIEW_HARNESS2_* — опечатка, а не безвредный env:
        # отклоняется явно (как чужой HARNESS_KEY_LIMIT_* в provider_limits).
        with self.assertRaises(StreamConfigError) as caught:
            harness2_config(
                _config_with(_good_section()),
                env={"REVIEW_HARNESS2_CANDIDATE": "2"},
            )
        self.assertIn("REVIEW_HARNESS2_CANDIDATE", str(caught.exception))
        # И без секции тоже.
        with self.assertRaises(StreamConfigError):
            harness2_config({}, env={"REVIEW_HARNESS2_STRATEGY": "focused"})

    def test_env_can_close_missing_key_but_not_bypass_validation(self) -> None:
        # Env перекрывает файл и может закрыть отсутствующий ключ
        # (канон provider_limits), но тип/диапазон/enum проверяются и для
        # env-значения: мусор через env не проходит.
        section = _good_section()
        del section["candidates"]
        parsed = harness2_config(
            _config_with(section), env={"REVIEW_HARNESS2_CANDIDATES": "3"}
        )
        self.assertEqual(parsed["candidates"], 3)
        with self.assertRaises(StreamConfigError):
            harness2_config(
                _config_with(section), env={"REVIEW_HARNESS2_CANDIDATES": "0"}
            )
        # enabled через env не отменяет обязательность остальных ключей.
        section2 = _good_section()
        del section2["merge_policy"]
        with self.assertRaises(StreamConfigError) as caught:
            harness2_config(
                _config_with(section2), env={"REVIEW_HARNESS2_ENABLED": "1"}
            )
        self.assertIn("merge_policy", str(caught.exception))

    def test_env_override_must_keep_cross_field_rules(self) -> None:
        # min_candidates <= candidates проверяется и после env-перекрытия.
        config = _config_with(_good_section())
        with self.assertRaises(StreamConfigError):
            harness2_config(
                config, env={"REVIEW_HARNESS2_MIN_CANDIDATES": "5"}
            )

    def test_empty_env_value_means_unset(self) -> None:
        # Пустое значение env = переменная не задана (как в provider_limits),
        # значения берутся из файла.
        config = _config_with(_good_section())
        parsed = harness2_config(
            config, env={"REVIEW_HARNESS2_CANDIDATES": "", "OTHER": "x"}
        )
        self.assertEqual(parsed["candidates"], 2)

    def test_harness2_env_validation_is_exported_in_public_api(self) -> None:
        # Движок PR2 импортирует эти имена; они не приватные.
        for name in (
            "validate_harness2",
            "harness2_config",
        ):
            self.assertTrue(callable(getattr(review_streams, name)))


if __name__ == "__main__":
    unittest.main()
