"""Тесты декларативного списка потоков ревью (канон T43/UVA-12, 2026-12-17).

Покрываются:
- exact-конфиг потоков владельца (модели и порядок);
- строгая валидация (fail-closed без молчаливых default'ов);
- выбор lowest-numbered СВОБОДНОГО потока; исчерпание всех потоков —
  явная StreamCapacityError (никаких shared);
- lease-парсинг по фактическим занятым id (без count-аппроксимаций);
- детерминированный тай-брейк гонки lease (меньший id побеждает).
"""
from __future__ import annotations

import sys
import tempfile
import time
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import review_streams  # noqa: E402
from review_streams import (  # noqa: E402
    LEASE_ANCHOR_SHA,
    LEASE_CHECK_NAME,
    LEASE_MAX_ATTEMPTS,
    LEASE_PER_PAGE,
    LEASE_TTL_SECONDS,
    STREAM_ANCHOR,
    KeyUnavailableError,
    LeasePayloadError,
    ReviewStream,
    StreamCapacityError,
    StreamConfigError,
    busy_key_counts,
    busy_stream_ids,
    config_streams,
    default_streams,
    discover_key_envs,
    key_failover_chain,
    key_identity_map,
    load_config,
    next_live_key,
    ordered_stream_ids,
    parse_leases,
    parse_stream_ids,
    parse_streams,
    provider_capacity,
    provider_limits,
    resolve_lease_race,
    resolve_stream_key,
    select_review_stream,
    select_stream,
    stream_anchor_payload,
    stream_by_id,
    stream_key_env,
    stream_key_limits,
    stream_provider,
    validate_streams,
)


def _lease(
    lease_id: int,
    stream: int,
    *,
    age_seconds: float = 0.0,
    status: str = "in_progress",
    name: str = LEASE_CHECK_NAME,
    title: str | None = None,
) -> dict:
    import datetime as dt

    created = dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=age_seconds)
    return {
        "id": lease_id,
        "name": name,
        "status": status,
        "created_at": created.isoformat().replace("+00:00", "Z"),
        # Live API check-runs отдаёт заголовок вложенным в output.title
        # (top-level поля title не существует) — форма ровно как у API.
        "output": {"title": title if title is not None else f"stream={stream}"},
        "external_id": f"run-{lease_id}",
    }


class StreamAnchorTest(unittest.TestCase):
    def test_anchor_values_are_pinned(self) -> None:
        # Один источник lease-констант: точные значения запинены. Смена
        # anchor_sha/схемы обязана быть осознанной (drift трёх копий).
        self.assertEqual(
            STREAM_ANCHOR,
            {
                "anchor_sha": "886c68151da5851f26d4b49812c4dcaddc570253",
                "lease_check_name": "meta-review-stream-lease",
                "lease_ttl_seconds": 2700,
                "lease_per_page": 100,
                "lease_max_attempts": 3,
            },
        )
        # Производные имена читают anchor, а не свои литералы.
        self.assertEqual(LEASE_ANCHOR_SHA, STREAM_ANCHOR["anchor_sha"])
        self.assertEqual(LEASE_CHECK_NAME, STREAM_ANCHOR["lease_check_name"])
        self.assertEqual(LEASE_TTL_SECONDS, STREAM_ANCHOR["lease_ttl_seconds"])
        self.assertEqual(LEASE_PER_PAGE, STREAM_ANCHOR["lease_per_page"])
        self.assertEqual(LEASE_MAX_ATTEMPTS, STREAM_ANCHOR["lease_max_attempts"])

    def test_anchor_sha_has_no_second_literal_in_scripts(self) -> None:
        # anchor_sha задаёт ТОЛЬКО verify-копия (review_streams.py): в
        # остальных скриптах репозитория второго литерала быть не должно.
        scripts = Path(__file__).resolve().parents[1] / "scripts"
        holders = [
            path.name
            for path in sorted(scripts.glob("*.py"))
            if path.name != "review_streams.py"
            and LEASE_ANCHOR_SHA in path.read_text(encoding="utf-8")
        ]
        self.assertEqual(holders, [])

    def test_anchor_payload_pins_config_chain(self) -> None:
        # Полный снимок для кросс-репо сверки: lease-константы из anchor,
        # цепочка моделей/потоков — из единственного источника
        # (fah.config.yml review.streams; второй копии в коде нет).
        payload = stream_anchor_payload()
        active_chain = ["nvidia/nemotron-3-ultra-550b-a55b"]
        self.assertEqual(
            [(entry["stream"], entry["models"]) for entry in payload["streams"]],
            [
                (stream_id, active_chain) for stream_id in (1, 2, 3, 4)
            ]
            + [
                (5, ["freellmapi/auto"]),
            ]
            + [
                (stream_id, active_chain) for stream_id in (6, 7, 8, 9, 10)
            ],
        )
        for key in STREAM_ANCHOR:
            self.assertEqual(payload[key], STREAM_ANCHOR[key])

    def test_invalid_anchor_fails_closed(self) -> None:
        good = dict(STREAM_ANCHOR)
        cases = [
            None,
            {},
            {**good, "anchor_sha": "xyz"},
            {**good, "anchor_sha": good["anchor_sha"].upper()},
            {**good, "lease_check_name": ""},
            {**good, "lease_ttl_seconds": 0},
            {**good, "lease_per_page": True},
            {**good, "lease_max_attempts": "3"},
            {**good, "unknown": 1},
        ]
        for bad in cases:
            with self.assertRaises(StreamConfigError, msg=repr(bad)):
                review_streams.validate_stream_anchor(bad)
        review_streams.validate_stream_anchor(good)


class DefaultStreamsTest(unittest.TestCase):
    def test_owner_stream_scheme_exact_models_and_order(self) -> None:
        # Схема владельца 2026-12-22: ВСЕ NVIDIA-потоки (1–4 и 6) несут
        # стабильную Nemotron (nvidia/nemotron-3-ultra-550b-a55b;
        # качество ниже, но всегда работает); поток 5 — резерв-роутер
        # freellmapi/auto. glm в потоках не используется (запрет glm для
        # OpenCode-субагентов остаётся, это другой контур). Потоки 1–3 и 6
        # объявлены с REVIEW_API_KEY, поток 4 — с NVIDIA_API_KEY_2
        # (lease/ёмкость), поток 5 — с FREELLMAPI_KEY. Решение владельца
        # 2026-12-31: одновременность NVIDIA на ключ расширена до 10
        # потоков (= _MAX_STREAMS_CAP в scripts/meta_review.py) — потоки
        # 7–10 это слоты одновременности на том же REVIEW_API_KEY (lease),
        # модель та же: ёмкость ограничивает ключ. Список декларативен
        # (fah.config.yml), в коде числа потоков нет.
        active_chain = ("nvidia/nemotron-3-ultra-550b-a55b",)
        self.assertEqual(
            default_streams(),
            (
                ReviewStream(
                    stream_id=1, models=active_chain, key_env="REVIEW_API_KEY"
                ),
                ReviewStream(
                    stream_id=2, models=active_chain, key_env="REVIEW_API_KEY"
                ),
                ReviewStream(
                    stream_id=3, models=active_chain, key_env="REVIEW_API_KEY"
                ),
                ReviewStream(
                    stream_id=4, models=active_chain, key_env="NVIDIA_API_KEY_2"
                ),
                ReviewStream(
                    stream_id=5,
                    models=("freellmapi/auto",),
                    key_env="FREELLMAPI_KEY",
                ),
                ReviewStream(
                    stream_id=6,
                    models=active_chain,
                    key_env="REVIEW_API_KEY",
                ),
                ReviewStream(
                    stream_id=7,
                    models=active_chain,
                    key_env="REVIEW_API_KEY",
                ),
                ReviewStream(
                    stream_id=8,
                    models=active_chain,
                    key_env="REVIEW_API_KEY",
                ),
                ReviewStream(
                    stream_id=9,
                    models=active_chain,
                    key_env="REVIEW_API_KEY",
                ),
                ReviewStream(
                    stream_id=10,
                    models=active_chain,
                    key_env="REVIEW_API_KEY",
                ),
            ),
        )

    def test_single_nvidia_model_and_freellmapi_order(self) -> None:
        # Владелец 2026-12-22: все NVIDIA-потоки (1–4 и 6–10) на одной
        # Nemotron; поток 5 freellmapi остаётся пятым. glm/inkling/minimax
        # в потоках больше нет. Запрет glm для OpenCode-субагентов не
        # ослабляется: это отдельный контур, потоков fah-verify он не
        # касается.
        streams = default_streams()
        model_lists = [stream.models for stream in streams]
        models = {model for chain in model_lists for model in chain}
        self.assertEqual(
            models,
            {
                "nvidia/nemotron-3-ultra-550b-a55b",
                "freellmapi/auto",
            },
        )
        self.assertEqual(
            [stream.stream_id for stream in streams], [1, 2, 3, 4, 5, 6, 7, 8, 9, 10]
        )
        self.assertEqual(streams[4].models, ("freellmapi/auto",))
        self.assertEqual(streams[4].key_env, "FREELLMAPI_KEY")
        # NVIDIA-потоки 1–4 и 6–10 несут только Nemotron.
        for index in (0, 1, 2, 3, 5, 6, 7, 8, 9):
            self.assertEqual(
                streams[index].models,
                ("nvidia/nemotron-3-ultra-550b-a55b",),
            )
        # Потоки 1–3 и 6–10 делят REVIEW_API_KEY; поток 4 — NVIDIA_API_KEY_2.
        for index in (0, 1, 2, 5, 6, 7, 8, 9):
            self.assertEqual(streams[index].key_env, "REVIEW_API_KEY")
        self.assertEqual(streams[3].key_env, "NVIDIA_API_KEY_2")
        for replaced in (
            "z-ai/glm-5.3-flash",
            "minimaxai/minimax-m3.1-flash",
            "thinkingmachines/inkling-2-small",
        ):
            self.assertFalse(
                any(replaced in model for model in models), msg=replaced
            )
        for dormant in (
            "deepseek",
            "mistralai/mistral-large-4-1t-a52b",
            "moonshotai/kimi-k3.1-pro",
        ):
            self.assertFalse(
                any(dormant in model for model in models), msg=dormant
            )

    def test_freellmapi_provider_is_declarative_without_values(self) -> None:
        # Base URL -- только env-имя; значение (и секрет) в конфиг не пишется.
        config = load_config()
        provider = config["providers"]["freellmapi"]
        self.assertEqual(provider["secret"], "FREELLMAPI_KEY")
        self.assertEqual(provider["key_family"], "FREELLMAPI_KEY")
        self.assertEqual(
            provider["base_url_env"], "HARNESS_FREELLMAPI_BASE_URL"
        )
        self.assertEqual(provider["limit"], 1)
        text = review_streams.CONFIG_PATH.read_text(encoding="utf-8")
        self.assertNotIn("localhost:3001", text)
        self.assertNotIn("http://", text)

    def test_stream_count_comes_from_config_not_a_constant(self) -> None:
        # Два потока в конфиге → ровно два: число потоков не захардкожено.
        config = {
            "review": {
                "streams": [
                    {"stream_id": 7, "models": ["a/b"]},
                    {
                        "stream_id": 3,
                        "models": ["subq/subq-savant-1.4"],
                        "key_env": "SUBQ_API_KEY_2",
                    },
                ]
            }
        }
        streams = config_streams(config)
        self.assertEqual([s.stream_id for s in streams], [7, 3])
        self.assertEqual(streams[1].key_env, "SUBQ_API_KEY_2")

    def test_no_stream_count_cap_loses_streams(self) -> None:
        # Верхней границы числа потоков нет: срез не должен терять потоки.
        many = tuple(
            ReviewStream(stream_id=index, models=(f"m/{index}",))
            for index in range(1, 41)
        )
        self.assertEqual(len(validate_streams(many)), 40)

    def test_config_has_no_secret_values(self) -> None:
        # fah.config.yml декларативен: только имена/очереди/лимиты.
        config = load_config()
        self.assertIn("providers", config)
        self.assertIn("review", config)
        text = review_streams.CONFIG_PATH.read_text(encoding="utf-8")
        self.assertNotIn("toJSON(secrets)", text)
        # Нет токен-подобных литералов: префиксы провайдеров, PAT, 40-hex.
        self.assertNotRegex(
            text, r"(nvapi-|sk-[A-Za-z0-9]|ghp_|github_pat_|[0-9a-f]{40})"
        )

    def test_model_name_validation_matches_meta_review(self) -> None:
        # Валидатор в review_streams дублирует meta_review._validate_model_name
        # (без циклического импорта); расхождение ловим здесь.
        import meta_review

        samples = [
            "z-ai/glm-5.3-flash",
            "minimaxai/minimax-m3.1-flash",
            "bad name",
            "../evil",
            "a//b",
            "",
        ]
        for sample in samples:
            with self.subTest(sample=sample):
                expected_error = None
                try:
                    meta_review._validate_model_name(sample, field="f")
                except meta_review.ReviewError as exc:
                    expected_error = str(exc)
                try:
                    review_streams._validate_model_name(sample, field="f")
                    actual_error = None
                except StreamConfigError as exc:
                    actual_error = str(exc)
                self.assertEqual(expected_error is None, actual_error is None)


class ValidateStreamsTest(unittest.TestCase):
    def test_valid_custom_config_roundtrip(self) -> None:
        streams = validate_streams(
            (
                ReviewStream(stream_id=5, models=("a/b",)),
                ReviewStream(stream_id=2, models=("c/d", "e/f")),
            )
        )
        self.assertEqual([s.stream_id for s in streams], [5, 2])

    def test_garbage_configs_fail_closed(self) -> None:
        cases = [
            (),
            (ReviewStream(stream_id=0, models=("a/b",)),),
            (ReviewStream(stream_id=True, models=("a/b",)),),
            (ReviewStream(stream_id=1, models=("a/b",)),
             ReviewStream(stream_id=1, models=("c/d",))),
            (ReviewStream(stream_id=1, models=()),),
            (ReviewStream(stream_id=1, models=("bad model",)),),
            # Мусорное явное имя ключа: fail-closed, а не «нормализация».
            (ReviewStream(stream_id=1, models=("a/b",), key_env="subq key"),),
            (ReviewStream(stream_id=1, models=("a/b",), key_env=""),),
            (ReviewStream(stream_id=1, models=("a/b",), key_env=7),),
            "not a sequence",
        ]
        for streams in cases:
            with self.subTest(streams=streams):
                with self.assertRaises(StreamConfigError):
                    validate_streams(streams)

    def test_same_model_in_different_streams_is_allowed(self) -> None:
        # Поток = слот одновременности; ёмкость ограничивает ключ, а не имя
        # модели (SubQ: 5 задач на ключ — несколько потоков на ту же модель).
        streams = validate_streams(
            (
                ReviewStream(1, ("subq/subq-savant-1.4",), "SUBQ_API_KEY"),
                ReviewStream(2, ("subq/subq-savant-1.4",), "SUBQ_API_KEY"),
            )
        )
        self.assertEqual([s.stream_id for s in streams], [1, 2])


class ParseStreamsTest(unittest.TestCase):
    def test_none_and_empty_use_declarative_config(self) -> None:
        config = {
            "review": {
                "streams": [
                    {
                        "stream_id": 2,
                        "models": ["subq/subq-savant-1.4"],
                        "key_env": "SUBQ_API_KEY_2",
                    }
                ]
            }
        }
        expected = (
            ReviewStream(2, ("subq/subq-savant-1.4",), "SUBQ_API_KEY_2"),
        )
        self.assertEqual(parse_streams(None, config=config), expected)
        self.assertEqual(parse_streams("", config=config), expected)
        self.assertEqual(parse_streams("   ", config=config), expected)
        # Без override и без config читается fah.config.yml репозитория.
        self.assertEqual(parse_streams(None), default_streams())

    def test_json_override_valid(self) -> None:
        raw = (
            '[{"stream_id": 2, "models": ["x/y"]}, '
            '{"stream_id": 1, "models": ["subq/subq-savant-1.4"], '
            '"key_env": "SUBQ_API_KEY"}]'
        )
        streams = parse_streams(raw)
        self.assertEqual([s.stream_id for s in streams], [2, 1])
        self.assertEqual(streams[1].key_env, "SUBQ_API_KEY")

    def test_json_garbage_fails_closed(self) -> None:
        for raw in (
            "not json",
            "{}",
            "[]",
            '[{"stream_id": 1}]',
            '[{"stream_id": 1, "models": []}]',
            '[{"stream_id": 1, "models": ["a/b"], "extra": 1}]',
            '[{"stream_id": 1, "models": ["a/b"], "key_env": "bad name"}]',
            '[{"stream_id": 1, "models": ["a/b"]}, {"stream_id": 1, "models": ["c/d"]}]',
        ):
            with self.subTest(raw=raw):
                with self.assertRaises(StreamConfigError):
                    parse_streams(raw)

    def test_missing_config_section_fails_closed(self) -> None:
        with self.assertRaises(StreamConfigError):
            parse_streams(None, config={})
        with self.assertRaises(StreamConfigError):
            parse_streams(None, config={"review": {}})
        with self.assertRaises(StreamConfigError):
            parse_streams(None, config={"review": {"streams": "garbage"}})


    def test_huge_stream_id_fails_closed(self) -> None:
        # JSON с числом длиннее int()-предела: StreamConfigError, не ValueError.
        raw = '[{"stream_id": ' + "9" * 4301 + ', "models": ["a/b"]}]'
        with self.assertRaises(StreamConfigError):
            parse_streams(raw)

    def test_deep_nesting_fails_closed(self) -> None:
        # Глубокая вложенность: StreamConfigError, не RecursionError.
        with self.assertRaises(StreamConfigError):
            parse_streams("[" * 100_000)


class SelectStreamTest(unittest.TestCase):
    def test_lowest_free_stream_wins(self) -> None:
        # Канон UVA-12: lowest-numbered СВОБОДНЫЙ поток. SubQ-потока больше
        # нет (убран 2026-12-21): предпочтения провайдера нет.
        self.assertEqual(select_stream(set()), 1)
        self.assertEqual(select_stream({1}), 2)
        self.assertEqual(select_stream({1, 3}), 2)
        self.assertEqual(select_stream({4}), 1)
        self.assertEqual(select_stream({4, 1}), 2)
        self.assertEqual(select_stream({4, 1, 2}), 3)
        self.assertEqual(select_stream({4, 1, 3}), 2)

    def test_all_busy_is_explicit_capacity_error(self) -> None:
        # Канон UVA-12: исчерпание всех потоков = явная ошибка, а не
        # общий занятый поток (никаких shared).
        with self.assertRaises(StreamCapacityError) as ctx:
            select_stream({1, 2, 3, 4, 5, 6, 7, 8, 9, 10})
        self.assertIn("all review streams are busy", str(ctx.exception))
        self.assertIn("[1, 2, 3, 4, 5, 6, 7, 8, 9, 10]", str(ctx.exception))

    def test_busy_ids_validated(self) -> None:
        with self.assertRaises(StreamConfigError):
            select_stream([0])
        with self.assertRaises(StreamConfigError):
            select_stream(["1"])

    def test_key_capacity_skips_full_key_without_substitution(self) -> None:
        limits = {"REVIEW_API_KEY": 1, "NVIDIA_API_KEY_2": 1, "FREELLMAPI_KEY": 1}
        # REVIEW-ключ занят одной lease, ключ потока 4 свободен → поток 4.
        self.assertEqual(
            select_stream(
                {1}, key_limits=limits, busy_key_counts={"REVIEW_API_KEY": 1}
            ),
            4,
        )
        # Все ключи заняты по лимиту: свободные потоки 2/3/6 есть, но их
        # ключи исчерпаны → явная capacity-ошибка, не подстановка чужого.
        with self.assertRaises(StreamCapacityError) as ctx:
            select_stream(
                {1, 4, 5},
                key_limits=limits,
                busy_key_counts={
                    "REVIEW_API_KEY": 1,
                    "NVIDIA_API_KEY_2": 1,
                    "FREELLMAPI_KEY": 1,
                },
            )
        self.assertIn("REVIEW_API_KEY 1/1", str(ctx.exception))
        self.assertIn("NVIDIA_API_KEY_2 1/1", str(ctx.exception))
        self.assertIn("FREELLMAPI_KEY 1/1", str(ctx.exception))

    def test_key_without_declared_limit_fails_closed(self) -> None:
        with self.assertRaises(StreamConfigError):
            select_stream(
                set(), key_limits={"SUBQ_API_KEY": 5}, busy_key_counts={}
            )

    def test_capacity_inputs_validated(self) -> None:
        for limits in (
            {"bad name": 1},
            {"SUBQ_API_KEY": 0},
            {"SUBQ_API_KEY": True},
        ):
            with self.subTest(limits=limits):
                with self.assertRaises(StreamConfigError):
                    select_stream(
                        set(), key_limits=limits, busy_key_counts={}
                    )
        with self.assertRaises(StreamConfigError):
            select_stream(
                set(),
                key_limits={"SUBQ_API_KEY": 5},
                busy_key_counts={"bad name": 1},
            )

    def test_subq_key_capacity_allows_multiple_streams(self) -> None:
        # Пять задач на SubQ-ключ: несколько потоков делят один ключ, пока
        # занятость ключа ниже декларативного лимита.
        streams = tuple(
            ReviewStream(index, ("subq/subq-savant-1.4",), "SUBQ_API_KEY")
            for index in range(4, 10)
        )
        limits = {"SUBQ_API_KEY": 5}
        self.assertEqual(
            select_stream(
                {4, 5, 6, 7},
                streams,
                key_limits=limits,
                busy_key_counts={"SUBQ_API_KEY": 4},
            ),
            8,
        )
        # Свободный поток 9 есть, но ключ занят 5/5 → явная ошибка.
        with self.assertRaises(StreamCapacityError) as ctx:
            select_stream(
                {4, 5, 6, 7, 8},
                streams,
                key_limits=limits,
                busy_key_counts={"SUBQ_API_KEY": 5},
            )
        self.assertIn("SUBQ_API_KEY 5/5", str(ctx.exception))


class ParseStreamIdsTest(unittest.TestCase):
    def test_valid(self) -> None:
        self.assertIsNone(parse_stream_ids(None))
        self.assertIsNone(parse_stream_ids(""))
        self.assertEqual(parse_stream_ids("2,3"), [2, 3])
        self.assertEqual(parse_stream_ids(" 3 , 1 "), [3, 1])

    def test_garbage_fails_closed(self) -> None:
        for raw in ("2,,3", "a,b", "-1", "0", "2,2", "2.5"):
            with self.subTest(raw=raw):
                with self.assertRaises(StreamConfigError):
                    parse_stream_ids(raw)

    def test_huge_stream_number_fails_closed(self) -> None:
        # int()-предел цифр (Python 3.11+): огромное число — это мусор,
        # явная StreamConfigError, а не ValueError наружу.
        with self.assertRaises(StreamConfigError):
            parse_stream_ids("9" * 4301)


class OrderedStreamIdsTest(unittest.TestCase):
    def test_default_fallbacks_are_other_streams_ascending(self) -> None:
        # 10 потоков (решение владельца 2026-12-31): primary + остальные
        # по возрастанию номеров.
        self.assertEqual(
            ordered_stream_ids(1), [1, 2, 3, 4, 5, 6, 7, 8, 9, 10]
        )
        self.assertEqual(
            ordered_stream_ids(2), [2, 1, 3, 4, 5, 6, 7, 8, 9, 10]
        )
        self.assertEqual(
            ordered_stream_ids(3), [3, 1, 2, 4, 5, 6, 7, 8, 9, 10]
        )
        self.assertEqual(
            ordered_stream_ids(4), [4, 1, 2, 3, 5, 6, 7, 8, 9, 10]
        )
        self.assertEqual(
            ordered_stream_ids(5), [5, 1, 2, 3, 4, 6, 7, 8, 9, 10]
        )
        self.assertEqual(
            ordered_stream_ids(6), [6, 1, 2, 3, 4, 5, 7, 8, 9, 10]
        )
        self.assertEqual(
            ordered_stream_ids(7), [7, 1, 2, 3, 4, 5, 6, 8, 9, 10]
        )
        self.assertEqual(
            ordered_stream_ids(8), [8, 1, 2, 3, 4, 5, 6, 7, 9, 10]
        )
        self.assertEqual(
            ordered_stream_ids(9), [9, 1, 2, 3, 4, 5, 6, 7, 8, 10]
        )
        self.assertEqual(
            ordered_stream_ids(10), [10, 1, 2, 3, 4, 5, 6, 7, 8, 9]
        )

    def test_explicit_fallback_order_preserved(self) -> None:
        self.assertEqual(ordered_stream_ids(1, [3, 2]), [1, 3, 2])
        self.assertEqual(ordered_stream_ids(1, [1, 3]), [1, 3])

    def test_unknown_streams_fail_closed(self) -> None:
        with self.assertRaises(StreamConfigError):
            ordered_stream_ids(11)
        with self.assertRaises(StreamConfigError):
            ordered_stream_ids(1, [11])
        with self.assertRaises(StreamConfigError):
            stream_by_id(default_streams(), 11)


class ParseLeasesTest(unittest.TestCase):
    def test_active_leases_parsed_by_actual_stream_ids(self) -> None:
        now = time.time()
        leases = parse_leases(
            [
                _lease(100, 1),
                _lease(101, 3),
                # completed lease потока не занимает
                _lease(102, 2, status="completed"),
                # просроченная lease умершего прогона — capacity не держит
                _lease(104, 2, age_seconds=LEASE_TTL_SECONDS + 30),
            ],
            now_ts=now,
        )
        self.assertEqual(
            [(l["lease_id"], l["stream"]) for l in leases],
            [(100, 1), (101, 3)],
        )
        self.assertEqual(busy_stream_ids(leases), {1, 3})

    def test_ttl_boundary(self) -> None:
        now = time.time()
        inside = parse_leases(
            [_lease(200, 1, age_seconds=LEASE_TTL_SECONDS - 1)], now_ts=now
        )
        outside = parse_leases(
            [_lease(201, 1, age_seconds=LEASE_TTL_SECONDS + 1)], now_ts=now
        )
        self.assertEqual([l["lease_id"] for l in inside], [200])
        self.assertEqual(outside, [])

    def test_garbage_timestamp_or_id_fails_closed(self) -> None:
        # Мусор у АКТИВНОЙ lease не пропускается молча (иначе поток
        # выглядел бы свободным и его занял бы второй держатель) — явный
        # LeasePayloadError.
        now = time.time()
        broken = dict(_lease(300, 1))
        broken["created_at"] = "not-a-date"
        with self.assertRaises(LeasePayloadError):
            parse_leases([broken], now_ts=now)
        no_id = dict(_lease(0, 2))
        with self.assertRaises(LeasePayloadError):
            parse_leases([no_id], now_ts=now)
        bool_id = dict(_lease(301, 2))
        bool_id["id"] = True
        with self.assertRaises(LeasePayloadError):
            parse_leases([bool_id], now_ts=now)

    def test_foreign_name_or_non_object_fails_closed(self) -> None:
        now = time.time()
        with self.assertRaises(LeasePayloadError):
            parse_leases([_lease(103, 2, name="meta-review")], now_ts=now)
        # Активный check-run без имени/формы lease — мусор, не «свободный».
        with self.assertRaises(LeasePayloadError):
            parse_leases([{"status": "in_progress", "garbage": True}], now_ts=now)
        with self.assertRaises(LeasePayloadError):
            parse_leases(["not-an-object"], now_ts=now)

    def test_stream_is_read_from_output_title_only(self) -> None:
        # Live-форма API: заголовок живёт в output.title. Top-level title
        # (старая неверная форма) и non-object output не резервируют поток
        # молча — это мусорный payload, явный отказ.
        now = time.time()
        flat = _lease(400, 1)
        flat["title"] = flat.pop("output")["title"]
        with self.assertRaises(LeasePayloadError):
            parse_leases([flat], now_ts=now)
        broken = _lease(401, 2)
        broken["output"] = "stream=2"
        with self.assertRaises(LeasePayloadError):
            parse_leases([broken], now_ts=now)
        # А реальная вложенная форма парсится.
        real = _lease(402, 3)
        self.assertEqual(
            [l["stream"] for l in parse_leases([real], now_ts=now)], [3]
        )

    def test_malformed_title_fails_closed(self) -> None:
        # Обрезанный/лишний/неверный title не уводит в stream1 и не
        # считается свободным потоком.
        now = time.time()
        for title in (
            "",
            "broken",
            "stream=",
            "stream=x",
            "stream=1 trailing",
            "stream=1 key_env=lowercase",
            "stream=1 key_env=",
        ):
            with self.assertRaises(LeasePayloadError, msg=title):
                parse_leases([_lease(500, 1, title=title)], now_ts=now)

    def test_zero_or_negative_stream_does_not_hold_capacity(self) -> None:
        # Мусорный stream=0/отрицательный не учитывается как занятость.
        now = time.time()
        self.assertEqual(
            parse_leases([_lease(600, 0), _lease(601, -2)], now_ts=now), []
        )

    def test_started_at_accepted_when_created_at_absent(self) -> None:
        # Live check-runs API может отдавать started_at вместо created_at:
        # активная lease не должна выглядеть просроченной.
        now = time.time()
        run = _lease(700, 2)
        run["started_at"] = run.pop("created_at")
        self.assertEqual(
            [(l["lease_id"], l["stream"]) for l in parse_leases([run], now_ts=now)],
            [(700, 2)],
        )

    def test_key_env_parsed_from_title(self) -> None:
        now = time.time()
        leases = parse_leases(
            [_lease(800, 2, title="stream=2 key_env=SUBQ_API_KEY")], now_ts=now
        )
        self.assertEqual(leases[0]["key_env"], "SUBQ_API_KEY")
        # Старые lease'и без key_env валидны: поле остаётся пустым.
        self.assertEqual(parse_leases([_lease(801, 1)], now_ts=now)[0]["key_env"], "")

    def test_duplicate_lease_rows_count_once(self) -> None:
        # Пагинация может вернуть одну и ту же lease дважды (сдвиг границы
        # страниц): id учитывается один раз, иначе ёмкость ключа удвоится.
        now = time.time()
        leases = parse_leases([_lease(900, 1), _lease(900, 1)], now_ts=now)
        self.assertEqual([l["lease_id"] for l in leases], [900])

    def test_conflicting_duplicate_lease_rows_fail_closed(self) -> None:
        # Один и тот же lease id с разными stream/key_env — противоречивый
        # payload: выбор первой строки мог бы скрыть занятый поток.
        now = time.time()
        with self.assertRaises(LeasePayloadError):
            parse_leases([_lease(901, 1), _lease(901, 4)], now_ts=now)
        with self.assertRaises(LeasePayloadError):
            parse_leases(
                [
                    _lease(902, 1),
                    _lease(902, 1, title="stream=1 key_env=SUBQ_API_KEY"),
                ],
                now_ts=now,
            )


    def test_huge_stream_number_fails_closed(self) -> None:
        # int() в Python 3.11+ ограничен 4300 цифрами: мусорный title с
        # огромным числом обязан быть LeasePayloadError, а не ValueError.
        now = time.time()
        with self.assertRaises(LeasePayloadError):
            parse_leases(
                [_lease(800, 1, title="stream=" + "9" * 4301)], now_ts=now
            )
        # Огромное число с ведущими нулями — тот же мусор.
        with self.assertRaises(LeasePayloadError):
            parse_leases(
                [_lease(801, 1, title="stream=" + "0" * 4300 + "7")],
                now_ts=now,
            )


class SelectReviewStreamTest(unittest.TestCase):
    def test_payload_non_number_fails_closed(self) -> None:
        # inf/nan/произвольный объект: int() не должен вылетать
        # OverflowError/ValueError/TypeError трейсбеком.
        for payload in (float("inf"), float("nan"), object()):
            with self.subTest(payload=type(payload).__name__):
                with self.assertRaises(StreamConfigError):
                    select_review_stream(
                        payload_stream=payload, busy_stream_ids=[]
                    )
    def test_no_busy_picks_lowest_free_stream(self) -> None:
        selection = select_review_stream(payload_stream=None, busy_stream_ids=[])
        self.assertEqual(
            selection,
            {
                "stream": 1,
                "stream_source": "computed",
                "key_env": "REVIEW_API_KEY",
                "busy_stream_ids": [],
                "fallback_streams": "2,3,4,5,6,7,8,9,10",
            },
        )

    def test_lowest_free_by_actual_busy_ids(self) -> None:
        # Фактически заняты 1 и 3 (по lease'ам) → lowest free = 2.
        selection = select_review_stream(payload_stream=None, busy_stream_ids={1, 3})
        self.assertEqual(selection["stream"], 2)
        self.assertEqual(selection["busy_stream_ids"], [1, 3])
        selection = select_review_stream(
            payload_stream=None, busy_stream_ids={1, 3, 4}
        )
        self.assertEqual(selection["stream"], 2)

    def test_payload_honored_only_when_it_is_lowest_free(self) -> None:
        selection = select_review_stream(payload_stream=2, busy_stream_ids={1})
        self.assertEqual(selection["stream"], 2)
        self.assertEqual(selection["stream_source"], "payload")

        # Dispatcher выбрал занятый поток → ревьюер берёт lowest free.
        selection = select_review_stream(payload_stream=1, busy_stream_ids={1})
        self.assertEqual(selection["stream"], 2)
        self.assertEqual(selection["stream_source"], "lowest_free")

        # Dispatcher выбрал свободный, но не минимальный → lowest.
        selection = select_review_stream(payload_stream=3, busy_stream_ids={1, 4})
        self.assertEqual(selection["stream"], 2)
        self.assertEqual(selection["stream_source"], "lowest_free")

    def test_all_busy_is_explicit_capacity_error(self) -> None:
        with self.assertRaises(StreamCapacityError):
            select_review_stream(
                payload_stream=None,
                busy_stream_ids={1, 2, 3, 4, 5, 6, 7, 8, 9, 10},
            )
        with self.assertRaises(StreamCapacityError):
            select_review_stream(
                payload_stream=1,
                busy_stream_ids={1, 2, 3, 4, 5, 6, 7, 8, 9, 10},
            )

    def test_unknown_payload_stream_fails_closed(self) -> None:
        with self.assertRaises(StreamConfigError):
            select_review_stream(payload_stream=99, busy_stream_ids=[])
        with self.assertRaises(StreamConfigError):
            select_review_stream(payload_stream="1,2", busy_stream_ids=[])

    def test_force_stream_is_authoritative_when_free(self) -> None:
        # Факт run 51085933946: payload stream=5 не honored (lowest free 3).
        # Ручной тест с force_stream обязан занять именно 5, а не lowest.
        selection = select_review_stream(
            payload_stream=None, busy_stream_ids=[], force_stream=5
        )
        self.assertEqual(selection["stream"], 5)
        self.assertEqual(selection["stream_source"], "forced")
        # key_env форсированного потока управляет стартом роутера.
        self.assertEqual(selection["key_env"], "FREELLMAPI_KEY")
        self.assertEqual(selection["fallback_streams"], "1,2,3,4,6,7,8,9,10")

    def test_force_stream_wins_over_payload_preference(self) -> None:
        selection = select_review_stream(
            payload_stream=1, busy_stream_ids=[], force_stream=5
        )
        self.assertEqual(
            (selection["stream"], selection["stream_source"]), (5, "forced")
        )
        # Строка "5" из workflow input нормализуется так же, как payload.
        selection = select_review_stream(
            payload_stream="1", busy_stream_ids=[], force_stream="5"
        )
        self.assertEqual(selection["stream"], 5)

    def test_force_busy_stream_fails_closed_without_substitution(self) -> None:
        # Поток 5 занят: никакого тихого выбора потока 1 -- явная ошибка.
        with self.assertRaises(StreamCapacityError) as ctx:
            select_review_stream(
                payload_stream=None, busy_stream_ids=[5], force_stream=5
            )
        message = str(ctx.exception)
        self.assertIn("forced stream 5", message)
        self.assertIn("refusing to silently select another stream", message)

    def test_force_stream_respects_key_limit(self) -> None:
        # Ключ форсированного потока исчерпан -- та же fail-closed ошибка,
        # а не подмена ключом другого потока.
        streams = (
            ReviewStream(1, ("a/b",), "REVIEW_API_KEY"),
            ReviewStream(5, ("freellmapi/auto",), "FREELLMAPI_KEY"),
        )
        with self.assertRaises(StreamCapacityError) as ctx:
            select_review_stream(
                payload_stream=None,
                busy_stream_ids=[],
                streams=streams,
                key_limits={"FREELLMAPI_KEY": 1},
                busy_key_counts={"FREELLMAPI_KEY": 1},
                force_stream=5,
            )
        self.assertIn("FREELLMAPI_KEY 1/1", str(ctx.exception))

    def test_force_invalid_or_unknown_stream_fails_closed(self) -> None:
        cases = (99, "1,2", True, float("inf"), float("nan"), object())
        for bad in cases:
            with self.subTest(bad=repr(bad)[:20]):
                with self.assertRaises(StreamConfigError):
                    select_review_stream(
                        payload_stream=None, busy_stream_ids=[], force_stream=bad
                    )

    def test_no_force_keeps_payload_preference_semantics(self) -> None:
        # Дефолт не изменился: payload остаётся предпочтением, а не силой.
        selection = select_review_stream(payload_stream=5, busy_stream_ids=[])
        self.assertEqual(
            (selection["stream"], selection["stream_source"]), (1, "lowest_free")
        )
        selection = select_review_stream(payload_stream=5, busy_stream_ids=[1, 2, 3, 4])
        self.assertEqual(
            (selection["stream"], selection["stream_source"]), (5, "payload")
        )


class MultiKeyTest(unittest.TestCase):
    """Мульти-ключ: явные имена, fail-closed, ёмкость из конфига, без утечек."""

    SECRET = "sentinel-secret-value-123"

    def test_stream_provider_and_route_key(self) -> None:
        subq = ReviewStream(1, ("subq/subq-savant-1.4",))
        nvidia = ReviewStream(2, ("z-ai/glm-5.3-flash",))
        free = ReviewStream(4, ("freellmapi/auto",))
        explicit = ReviewStream(3, ("subq/subq-savant-1.4",), "SUBQ_API_KEY_2")
        self.assertEqual(stream_provider(subq), "subq")
        self.assertEqual(stream_provider(nvidia), "nvidia")
        self.assertEqual(stream_provider(free), "freellmapi")
        self.assertEqual(stream_key_env(subq), "SUBQ_API_KEY")
        self.assertEqual(stream_key_env(nvidia), "REVIEW_API_KEY")
        self.assertEqual(stream_key_env(free), "FREELLMAPI_KEY")
        # Явное имя приоритетнее маршрута.
        self.assertEqual(stream_key_env(explicit), "SUBQ_API_KEY_2")

    def test_mixed_provider_stream_rejected(self) -> None:
        # У потока один key_env и одна lease: смесь NVIDIA+SubQ моделей
        # отправила бы общий секрет на чужой endpoint → fail-closed.
        mixed = ("subq/subq-savant-1.4", "z-ai/glm-5.3-flash")
        for models in (mixed, tuple(reversed(mixed))):
            with self.subTest(models=models):
                with self.assertRaises(StreamConfigError) as ctx:
                    validate_streams((ReviewStream(1, models),))
                self.assertIn("mix providers", str(ctx.exception))
        # С явным ключом и через stream_key_env — тот же отказ: маршрутный
        # ключ смешанного потока не выбирается молча в пользу SubQ.
        with self.assertRaises(StreamConfigError):
            validate_streams((ReviewStream(1, mixed, "SUBQ_API_KEY"),))
        with self.assertRaises(StreamConfigError):
            stream_key_env(ReviewStream(1, mixed))

    def test_key_env_must_match_model_provider(self) -> None:
        # SUBQ_API_KEY у NVIDIA-модели: чужой секрет не уходит на endpoint.
        for models, name in (
            (("z-ai/glm-5.3-flash",), "SUBQ_API_KEY"),
            (("z-ai/glm-5.3-flash",), "SUBQ_API_KEY_2"),
            (("freellmapi/auto",), "REVIEW_API_KEY"),
            (
                ("minimaxai/minimax-m3.1-flash", "z-ai/glm-5.3-flash"),
                "SUBQ_API_KEY",
            ),
        ):
            with self.subTest(name=name):
                with self.assertRaises(StreamConfigError):
                    validate_streams((ReviewStream(1, models, name),))
        # Обратное направление: NVIDIA-семейство у SubQ-модели резолвится
        # декларативно (providers.nvidia.key_family) там, где есть конфиг.
        with self.assertRaises(StreamConfigError):
            stream_key_limits(
                (
                    ReviewStream(
                        1, ("subq/subq-savant-1.4",), "NVIDIA_API_KEY_2"
                    ),
                ),
                load_config(),
                env={},
            )

    def test_matching_key_provider_ok(self) -> None:
        streams = validate_streams(
            (
                ReviewStream(1, ("z-ai/glm-5.3-flash",), "REVIEW_API_KEY"),
                ReviewStream(2, ("z-ai/glm-5.3-flash",), "NVIDIA_API_KEY_1"),
                ReviewStream(3, ("subq/subq-savant-1.4",), "SUBQ_API_KEY"),
                ReviewStream(4, ("subq/subq-savant-1.4",), "SUBQ_API_KEY_2"),
                # База без явного key_env: прежний маршрутный default.
                ReviewStream(5, ("subq/subq-savant-1.4",)),
                ReviewStream(6, ("z-ai/glm-5.3-flash",)),
            )
        )
        self.assertEqual(stream_key_env(streams[4]), "SUBQ_API_KEY")
        self.assertEqual(stream_key_env(streams[5]), "REVIEW_API_KEY")

    def test_resolve_key_fail_closed_without_substitution(self) -> None:
        stream = ReviewStream(1, ("subq/subq-savant-1.4",))
        env = {"REVIEW_API_KEY": self.SECRET}  # чужой ключ жив, но не подставляется
        with self.assertRaises(KeyUnavailableError) as ctx:
            resolve_stream_key(stream, env)
        message = str(ctx.exception)
        self.assertIn("SUBQ_API_KEY", message)
        self.assertNotIn(self.SECRET, message)
        self.assertEqual(
            resolve_stream_key(stream, {"SUBQ_API_KEY": self.SECRET}),
            "SUBQ_API_KEY",
        )

    def test_discover_keys_one_two_and_allowlist(self) -> None:
        self.assertEqual(discover_key_envs({}, "SUBQ_API_KEY"), [])
        one = {"SUBQ_API_KEY": "a"}
        self.assertEqual(discover_key_envs(one, "SUBQ_API_KEY"), ["SUBQ_API_KEY"])
        two = {"SUBQ_API_KEY": "a", "SUBQ_API_KEY_2": "b"}
        self.assertEqual(
            discover_key_envs(two, "SUBQ_API_KEY"),
            ["SUBQ_API_KEY", "SUBQ_API_KEY_2"],
        )
        # Allowlist 1..16 целиком: среза на 10 нет, _11.._16 не теряются.
        full = {"SUBQ_API_KEY": "v0"}
        full.update({f"SUBQ_API_KEY_{i}": f"v{i}" for i in range(2, 17)})
        names = discover_key_envs(full, "SUBQ_API_KEY")
        self.assertIn("SUBQ_API_KEY_10", names)
        self.assertIn("SUBQ_API_KEY_16", names)
        self.assertEqual(len(names), 16)

    def test_discover_ignores_garbage_names_and_empty_values(self) -> None:
        env = {
            "SUBQ_API_KEY": "a",
            "SUBQ_API_KEY_abc": "x",
            "SUBQ_API_KEY_0": "x",
            "SUBQ_API_KEY_17": "x",
            "SUBQ_API_KEY_02": "x",
            "subq_api_key_3": "x",
            "SUBQ_API_KEY_1": "x",
            "SUBQ_API_KEY_2": "",
        }
        self.assertEqual(discover_key_envs(env, "SUBQ_API_KEY"), ["SUBQ_API_KEY"])

    def test_discover_subq_numbering_starts_at_two(self) -> None:
        # MULTI_KEY_SUPPORT: SUBQ_API_KEY = ключ 1, нумерация с _2.
        # SUBQ_API_KEY_1 не существует и не даёт слота.
        env = {
            "SUBQ_API_KEY_1": "garbage-1",
            "SUBQ_API_KEY_2": "second",
        }
        self.assertEqual(
            discover_key_envs(env, "SUBQ_API_KEY", start_index=2),
            ["SUBQ_API_KEY_2"],
        )
        # База (ключ 1) и _2 живут вместе; _1 по-прежнему мусор.
        env["SUBQ_API_KEY"] = "first"
        self.assertEqual(
            discover_key_envs(env, "SUBQ_API_KEY", start_index=2),
            ["SUBQ_API_KEY", "SUBQ_API_KEY_2"],
        )
        # NVIDIA: _1 легитимен (Q1/Q2), стартовый индекс 1.
        self.assertEqual(
            discover_key_envs({"NVIDIA_API_KEY_1": "q1"}, "NVIDIA_API_KEY"),
            ["NVIDIA_API_KEY_1"],
        )

    def test_subq_numbering_floor_applies_without_declarative_start(self) -> None:
        # Канон: SUBQ_API_KEY_1 не существует, даже если вызывающий забыл
        # передать декларативный start_index (пол 2 главнее старта).
        env = {"SUBQ_API_KEY_1": "garbage-1", "SUBQ_API_KEY_2": "second"}
        self.assertEqual(
            discover_key_envs(env, "SUBQ_API_KEY"), ["SUBQ_API_KEY_2"]
        )
        self.assertEqual(
            discover_key_envs(env, "SUBQ_API_KEY", start_index=1),
            ["SUBQ_API_KEY_2"],
        )
        # Пол не распространяется на другие семейства: NVIDIA _1 легитимен.
        self.assertEqual(
            discover_key_envs({"NVIDIA_API_KEY_1": "q1"}, "NVIDIA_API_KEY"),
            ["NVIDIA_API_KEY_1"],
        )
        # Ёмкость от мусорного SUBQ_API_KEY_1 не появляется (провайдер subq
        # в shipped-конфиге больше не объявлен владельцем 31.12).
        self.assertEqual(
            provider_capacity({"SUBQ_API_KEY_1": "garbage"}, load_config()),
            {"nvidia": 0, "freellmapi": 0},
        )

    def test_discover_invalid_start_index_fails_closed(self) -> None:
        for start in (0, 17, True, "2"):
            with self.subTest(start=start):
                with self.assertRaises(StreamConfigError):
                    discover_key_envs(
                        {"SUBQ_API_KEY": "a"}, "SUBQ_API_KEY", start_index=start
                    )

    def test_discover_dedupes_alias_of_same_key_by_value(self) -> None:
        # Одно значение под двумя именами = один ключ (ёмкость не удваивается),
        # но значение наружу не отдаётся.
        env = {"SUBQ_API_KEY": self.SECRET, "SUBQ_API_KEY_2": self.SECRET}
        names = discover_key_envs(env, "SUBQ_API_KEY")
        self.assertEqual(names, ["SUBQ_API_KEY"])
        self.assertNotIn(self.SECRET, repr(names))

    def test_provider_limits_and_capacity_scale_with_keys(self) -> None:
        config = load_config()
        self.assertEqual(
            provider_limits(config, env={}), {"nvidia": 5, "freellmapi": 1}
        )
        self.assertEqual(provider_capacity({}, config), {"nvidia": 0, "freellmapi": 0})
        self.assertEqual(
            provider_capacity(
                {
                    "NVIDIA_API_KEY": "a",
                    "NVIDIA_API_KEY_2": "b",
                    "NVIDIA_API_KEY_16": "c",
                },
                config,
            )["nvidia"],
            15,
        )

    def test_provider_capacity_ignores_subq_key_1(self) -> None:
        config = load_config()
        # SUBQ_API_KEY_1 не существует (нумерация SubQ с _2), а провайдер
        # subq в shipped-конфиге больше не объявлен: ёмкости не даёт вовсе.
        self.assertEqual(
            provider_capacity({"SUBQ_API_KEY_1": "garbage"}, config),
            {"nvidia": 0, "freellmapi": 0},
        )
        self.assertEqual(
            provider_capacity(
                {
                    "SUBQ_API_KEY": "first",
                    "SUBQ_API_KEY_1": "garbage",
                    "SUBQ_API_KEY_2": "second",
                },
                config,
            ),
            {"nvidia": 0, "freellmapi": 0},
        )
        # NVIDIA _1 легитимен: 1 ключ × лимит 5.
        self.assertEqual(
            provider_capacity({"NVIDIA_API_KEY_1": "q1"}, config)["nvidia"],
            5,
        )

    def test_key_index_start_is_declarative(self) -> None:
        config = {
            "providers": {
                "nvidia": {"key_family": "NVIDIA_API_KEY", "limit": 1},
                "subq": {
                    "key_family": "SUBQ_API_KEY",
                    "key_index_start": 2,
                    "limit": 5,
                },
            }
        }
        self.assertEqual(
            provider_capacity({"SUBQ_API_KEY_1": "x"}, config),
            {"nvidia": 0, "subq": 0},
        )
        # Без key_index_start действует default 1 (прежнее NVIDIA-поведение).
        config["providers"]["nvidia"].pop("key_index_start", None)
        self.assertEqual(
            provider_capacity({"NVIDIA_API_KEY_1": "x"}, config)["nvidia"], 1
        )
        # Мусорный стартовый индекс — fail-closed, а не молчаливый default.
        config["providers"]["subq"]["key_index_start"] = "2"
        with self.assertRaises(StreamConfigError):
            provider_capacity({}, config)

    def test_limit_env_override_per_provider(self) -> None:
        # Синтетический конфиг: shipped-конфиг subq больше не объявляет
        # (владелец 31.12), а machinery override'а тестируется на нём.
        config = {
            "providers": {
                "nvidia": {
                    "secret": "VERIFY_NVIDIA_API_KEY",
                    "key_family": "NVIDIA_API_KEY",
                    "key_index_start": 1,
                    "queue": "service",
                    "limit": 5,
                },
                "freellmapi": {
                    "secret": "FREELLMAPI_KEY",
                    "key_family": "FREELLMAPI_KEY",
                    "key_index_start": 1,
                    "queue": "service",
                    "limit": 1,
                },
                "subq": {
                    "secret": "SUBQ_API_KEY",
                    "key_family": "SUBQ_API_KEY",
                    "key_index_start": 2,
                    "queue": "service",
                    "limit": 5,
                },
            }
        }
        # Единое имя env-override: HARNESS_KEY_LIMIT_<PROVIDER>.
        self.assertEqual(
            provider_limits(config, env={"HARNESS_KEY_LIMIT_SUBQ": "7"}),
            {"nvidia": 5, "freellmapi": 1, "subq": 7},
        )
        self.assertEqual(
            provider_capacity(
                {"SUBQ_API_KEY": "a", "SUBQ_API_KEY_2": "b"},
                config,
            )["subq"],
            10,
        )
        # Override меняет и суммарные слоты: 2 ключа × 7, а не 2 × 5.
        self.assertEqual(
            provider_capacity(
                {
                    "SUBQ_API_KEY": "a",
                    "SUBQ_API_KEY_2": "b",
                    "HARNESS_KEY_LIMIT_SUBQ": "7",
                },
                config,
            )["subq"],
            14,
        )

    def test_limit_env_override_garbage_fails_closed(self) -> None:
        config = load_config()
        for value in ("many", "0", "-3", "5.5"):
            with self.subTest(value=value):
                with self.assertRaises(StreamConfigError) as ctx:
                    provider_limits(
                        config, env={"HARNESS_KEY_LIMIT_SUBQ": value}
                    )
                # В ошибке имя env, а не её значение.
                self.assertIn("HARNESS_KEY_LIMIT_SUBQ", str(ctx.exception))
                self.assertNotIn(value, str(ctx.exception))
        # Опечатка в имени провайдера не игнорируется молча.
        with self.assertRaises(StreamConfigError):
            provider_limits(config, env={"HARNESS_KEY_LIMIT_NVIDA": "2"})

    def test_limit_env_override_huge_number_fails_closed(self) -> None:
        # int()-предел цифр в env-override: StreamConfigError, не ValueError.
        config = load_config()
        with self.assertRaises(StreamConfigError):
            provider_limits(config, env={"HARNESS_KEY_LIMIT_SUBQ": "9" * 4301})

    def test_provider_with_keys_requires_declarative_limit(self) -> None:
        # Провайдер с ключами без limit — fail-closed (docstring и код
        # совпадают), а env-override может закрыть отсутствующий в файле лимит.
        config = {"providers": {"nvidia": {"secret": "NVIDIA_API_KEY"}}}
        with self.assertRaises(StreamConfigError):
            provider_limits(config, env={})
        self.assertEqual(
            provider_limits(config, env={"HARNESS_KEY_LIMIT_NVIDIA": "3"}),
            {"nvidia": 3},
        )

    def test_stream_key_limits_declarative(self) -> None:
        self.assertEqual(
            stream_key_limits(default_streams(), load_config(), env={}),
            {"REVIEW_API_KEY": 5, "NVIDIA_API_KEY_2": 5, "FREELLMAPI_KEY": 1},
        )

    def test_validate_streams_rejects_non_canonical_key_index(self) -> None:
        # Allowlist провайдера: SUBQ_API_KEY_1 не существует (ключ 1 =
        # SUBQ_API_KEY), _17 выше allowlist 1..16, _02 не каноничен.
        for garbage in (
            "SUBQ_API_KEY_1",
            "SUBQ_API_KEY_17",
            "SUBQ_API_KEY_0",
            "SUBQ_API_KEY_02",
        ):
            with self.subTest(name=garbage):
                with self.assertRaises(StreamConfigError):
                    validate_streams(
                        (ReviewStream(1, ("subq/subq-savant-1.4",), garbage),)
                    )
        # Канонические имена проходят: SubQ с _2, NVIDIA с _1.
        self.assertEqual(
            validate_streams(
                (
                    ReviewStream(1, ("subq/subq-savant-1.4",), "SUBQ_API_KEY_2"),
                    ReviewStream(2, ("z-ai/glm-5.3-flash",), "NVIDIA_API_KEY_1"),
                )
            )[0].key_env,
            "SUBQ_API_KEY_2",
        )

    def test_explicit_key_env_must_be_in_provider_allowlist(self) -> None:
        # Синтетический конфиг с объявленным subq (shipped-конфиг его
        # больше не объявляет): allowlist machinery тестируется на нём.
        config = {
            "providers": {
                "nvidia": {
                    "secret": "VERIFY_NVIDIA_API_KEY",
                    "key_family": "NVIDIA_API_KEY",
                    "key_index_start": 1,
                    "queue": "service",
                    "limit": 5,
                },
                "freellmapi": {
                    "secret": "FREELLMAPI_KEY",
                    "key_family": "FREELLMAPI_KEY",
                    "key_index_start": 1,
                    "queue": "service",
                    "limit": 1,
                },
                "subq": {
                    "secret": "SUBQ_API_KEY",
                    "key_family": "SUBQ_API_KEY",
                    "key_index_start": 2,
                    "queue": "service",
                    "limit": 5,
                },
            }
        }
        # _1/_17 discovery игнорирует: лимит ключу, которого нет в ёмкости,
        # не выдаётся (fail-closed), а не молча принимается.
        for garbage in ("SUBQ_API_KEY_1", "SUBQ_API_KEY_17"):
            with self.subTest(name=garbage):
                with self.assertRaises(StreamConfigError) as ctx:
                    stream_key_limits(
                        (
                            ReviewStream(
                                1, ("subq/subq-savant-1.4",), garbage
                            ),
                        ),
                        config,
                        env={},
                    )
                # В ошибке имя, а не значение ключа.
                self.assertIn(garbage, str(ctx.exception))
        # Канонические имена получают декларативный лимит своего провайдера.
        self.assertEqual(
            stream_key_limits(
                (ReviewStream(1, ("subq/subq-savant-1.4",), "SUBQ_API_KEY_2"),),
                config,
                env={},
            ),
            {"SUBQ_API_KEY_2": 5},
        )
        self.assertEqual(
            stream_key_limits(
                (ReviewStream(1, ("z-ai/glm-5.3-flash",), "NVIDIA_API_KEY_1"),),
                config,
                env={},
            ),
            {"NVIDIA_API_KEY_1": 5},
        )
        # Неизвестное семейство не получает лимит по маршруту потока.
        with self.assertRaises(StreamConfigError):
            stream_key_limits(
                (ReviewStream(1, ("z-ai/glm-5.3-flash",), "FOO_API_KEY_2"),),
                config,
                env={},
            )

    def test_declared_key_index_start_raises_floor_for_explicit_key_env(
        self,
    ) -> None:
        config = {
            "providers": {
                "subq": {
                    "key_family": "SUBQ_API_KEY",
                    "key_index_start": 3,
                    "limit": 5,
                }
            }
        }
        # Декларативный старт 3: _2 discovery уже не увидит → отказ.
        with self.assertRaises(StreamConfigError):
            stream_key_limits(
                (ReviewStream(1, ("subq/subq-savant-1.4",), "SUBQ_API_KEY_2"),),
                config,
                env={},
            )
        self.assertEqual(
            stream_key_limits(
                (ReviewStream(1, ("subq/subq-savant-1.4",), "SUBQ_API_KEY_3"),),
                config,
                env={},
            ),
            {"SUBQ_API_KEY_3": 5},
        )
        # Мусорный декларативный старт — fail-closed, как у discovery.
        config["providers"]["subq"]["key_index_start"] = "3"
        with self.assertRaises(StreamConfigError):
            stream_key_limits(
                (ReviewStream(1, ("subq/subq-savant-1.4",), "SUBQ_API_KEY_3"),),
                config,
                env={},
            )

    def test_explicit_key_limit_agrees_with_discovery_capacity(self) -> None:
        # Один и тот же allowlist у лимита и ёмкости: принятому явному ключу
        # discovery даёт ровно один живой слот (лимит == ёмкость ключа).
        config = {
            "providers": {
                "nvidia": {
                    "secret": "VERIFY_NVIDIA_API_KEY",
                    "key_family": "NVIDIA_API_KEY",
                    "key_index_start": 1,
                    "queue": "service",
                    "limit": 5,
                },
                "freellmapi": {
                    "secret": "FREELLMAPI_KEY",
                    "key_family": "FREELLMAPI_KEY",
                    "key_index_start": 1,
                    "queue": "service",
                    "limit": 1,
                },
                "subq": {
                    "secret": "SUBQ_API_KEY",
                    "key_family": "SUBQ_API_KEY",
                    "key_index_start": 2,
                    "queue": "service",
                    "limit": 5,
                },
            }
        }
        env = {"SUBQ_API_KEY_2": self.SECRET}
        streams = (
            ReviewStream(1, ("subq/subq-savant-1.4",), "SUBQ_API_KEY_2"),
        )
        limits = stream_key_limits(streams, config, env=env)
        self.assertEqual(limits, {"SUBQ_API_KEY_2": 5})
        self.assertEqual(provider_capacity(env, config)["subq"], 5)

    def test_key_failover_chain_and_next_live_key(self) -> None:
        streams = default_streams()
        self.assertEqual(
            key_failover_chain(streams, [1, 2, 3, 4]),
            ["REVIEW_API_KEY", "NVIDIA_API_KEY_2"],
        )
        with self.assertRaises(StreamConfigError):
            key_failover_chain(streams, [1, 99])
        # 401 одного ключа не фатален: берём следующий живой ключ.
        self.assertEqual(
            next_live_key(
                {"SUBQ_API_KEY_2": self.SECRET},
                "SUBQ_API_KEY",
                ["SUBQ_API_KEY", "SUBQ_API_KEY_2"],
            ),
            "SUBQ_API_KEY_2",
        )
        # Отказавший ключ не возвращается даже при живом значении.
        self.assertIsNone(
            next_live_key(
                {"SUBQ_API_KEY": self.SECRET},
                "SUBQ_API_KEY",
                ["SUBQ_API_KEY", "SUBQ_API_KEY_3"],
            )
        )

    def test_busy_key_counts_from_lease_titles(self) -> None:
        streams = default_streams()
        leases = [
            {"stream": 1, "key_env": "REVIEW_API_KEY"},
            {"stream": 2, "key_env": ""},  # старый lease: ключ по схеме потока
            {"stream": 4, "key_env": "SUBQ_API_KEY"},
        ]
        self.assertEqual(
            busy_key_counts(leases, streams),
            {"REVIEW_API_KEY": 2, "SUBQ_API_KEY": 1},
        )

    def test_alias_names_do_not_double_capacity(self) -> None:
        # Одно ЗНАЧЕНИЕ под двумя именами = один ключ: лимит и занятость
        # считаются по identity, а не по каждому имени.
        env = {"REVIEW_API_KEY": self.SECRET, "NVIDIA_API_KEY_2": self.SECRET}
        streams = (
            ReviewStream(1, ("z-ai/glm-5.3-flash",), "REVIEW_API_KEY"),
            ReviewStream(2, ("z-ai/glm-5.3-flash",), "NVIDIA_API_KEY_2"),
        )
        identity = key_identity_map(env, [stream_key_env(s) for s in streams])
        self.assertEqual(len(set(identity.values())), 1)
        limits = stream_key_limits(
            streams, load_config(), identity=identity, env=env
        )
        # Sorted-представитель группы: NVIDIA_API_KEY_2 < REVIEW_API_KEY.
        self.assertEqual(limits, {"NVIDIA_API_KEY_2": 5})
        # Failover-цепочка тоже не повторяет один ключ под двумя именами.
        self.assertEqual(
            key_failover_chain(streams, [1, 2], identity=identity),
            ["NVIDIA_API_KEY_2"],
        )
        self.assertEqual(
            key_failover_chain(streams, [1, 2]),
            ["REVIEW_API_KEY", "NVIDIA_API_KEY_2"],
        )
        # Без identity оба имени дают по лимиту (2×) — регресс-якорь.
        self.assertEqual(
            stream_key_limits(streams, load_config(), env={}),
            {"REVIEW_API_KEY": 5, "NVIDIA_API_KEY_2": 5},
        )
        # Занятость lease'а на alias-имя схлопывается в ту же identity:
        # второй поток на alias-ключе недоступен.
        leases = [{"stream": 1, "key_env": "REVIEW_API_KEY"}] * 5
        self.assertEqual(
            busy_key_counts(leases, streams, identity=identity),
            {"NVIDIA_API_KEY_2": 5},
        )
        with self.assertRaises(StreamCapacityError):
            select_stream(
                {1},
                streams,
                key_limits=limits,
                busy_key_counts=busy_key_counts(
                    leases, streams, identity=identity
                ),
            )

    def test_select_stream_canonicalizes_name_via_identity(self) -> None:
        # Обратное направление alias'а: лимит объявлен по canonical-имени,
        # а поток несёт другое имя того же ключа. available() обязан
        # канонизировать имя до lookup, иначе ложный StreamConfigError.
        env = {"REVIEW_API_KEY": self.SECRET, "NVIDIA_API_KEY_2": self.SECRET}
        streams = (
            ReviewStream(1, ("z-ai/glm-5.3-flash",), "REVIEW_API_KEY"),
            ReviewStream(2, ("z-ai/glm-5.3-flash",), "NVIDIA_API_KEY_2"),
        )
        identity = key_identity_map(env, [stream_key_env(s) for s in streams])
        limits = {"NVIDIA_API_KEY_2": 1}
        # Поток 2 занят, но ключ ещё не занят: поток 1 выбирается.
        self.assertEqual(
            select_stream({2}, streams, key_limits=limits, identity=identity),
            1,
        )
        # Без identity — прежний ложный отказ по сырому имени.
        with self.assertRaises(StreamConfigError):
            select_stream({2}, streams, key_limits=limits)
        # Ключ реально занят 1/1: второй поток не выдаётся.
        with self.assertRaises(StreamCapacityError):
            select_stream(
                {2},
                streams,
                key_limits=limits,
                identity=identity,
                busy_key_counts={"NVIDIA_API_KEY_2": 1},
            )

    def test_alias_is_not_offered_as_failover_key(self) -> None:        # 401 на ключе: его alias-имя (то же значение) не «следующий ключ».
        env = {
            "SUBQ_API_KEY": self.SECRET,
            "SUBQ_API_KEY_2": self.SECRET,
            "SUBQ_API_KEY_3": "other-secret",
        }
        self.assertEqual(
            next_live_key(
                env, "SUBQ_API_KEY", ["SUBQ_API_KEY_2", "SUBQ_API_KEY_3"]
            ),
            "SUBQ_API_KEY_3",
        )
        self.assertIsNone(
            next_live_key(env, "SUBQ_API_KEY", ["SUBQ_API_KEY_2"])
        )


class ResolveLeaseRaceTest(unittest.TestCase):
    def test_smaller_lease_id_wins(self) -> None:
        # Гонка не назначает один поток дважды: побеждает меньший id.
        leases = [
            {"lease_id": 100, "stream": 1},
            {"lease_id": 101, "stream": 1},
        ]
        self.assertTrue(resolve_lease_race(my_lease_id=100, my_stream=1, leases=leases))
        self.assertFalse(resolve_lease_race(my_lease_id=101, my_stream=1, leases=leases))

    def test_other_streams_do_not_interfere(self) -> None:
        leases = [{"lease_id": 50, "stream": 2}]
        self.assertTrue(resolve_lease_race(my_lease_id=101, my_stream=1, leases=leases))

    def test_no_race_wins(self) -> None:
        self.assertTrue(resolve_lease_race(my_lease_id=7, my_stream=3, leases=[]))

    def test_garbage_lease_ids_ignored(self) -> None:
        leases = [{"lease_id": "x", "stream": 1}, {"stream": 1}]
        self.assertTrue(resolve_lease_race(my_lease_id=7, my_stream=1, leases=leases))


class LoadStreamsEnvTest(unittest.TestCase):
    def test_env_override_and_garbage(self) -> None:
        streams = review_streams.load_streams(
            {"REVIEW_STREAMS": '[{"stream_id": 1, "models": ["a/b"]}]'}
        )
        self.assertEqual(streams[0].models, ("a/b",))
        with self.assertRaises(StreamConfigError):
            review_streams.load_streams({"REVIEW_STREAMS": "garbage"})

    def test_cross_provider_key_env_rejected_via_env_without_config(self) -> None:
        # Аудит verify-audit6 P3: load_streams/parse_streams без явного
        # config не обходили validate_stream_key_provider для
        # декларативных семейств (NVIDIA_API_KEY_2 у subq/*): NVIDIA-ключ
        # мог уйти на api.subq.ai. Теперь дефолтный fah.config.yml
        # резолвится и чужая пара отклоняется fail-closed.
        import json

        bad = json.dumps(
            [
                {
                    "stream_id": 1,
                    "models": ["subq/subq-savant-1.4"],
                    "key_env": "NVIDIA_API_KEY_2",
                }
            ]
        )
        with self.assertRaises(StreamConfigError) as ctx:
            review_streams.load_streams({"REVIEW_STREAMS": bad})
        self.assertIn("another provider's key", str(ctx.exception))
        with self.assertRaises(StreamConfigError):
            parse_streams(bad)
        # Валидные пары (свой провайдер или маршрутный default) проходят.
        for models, key_env in (
            (["subq/subq-savant-1.4"], "SUBQ_API_KEY"),
            (["subq/subq-savant-1.4"], "SUBQ_API_KEY_2"),
            (["nvidia/nemotron-3-ultra-550b-a55b"], "NVIDIA_API_KEY_2"),
            (["nvidia/nemotron-3-ultra-550b-a55b"], "REVIEW_API_KEY"),
            (["freellmapi/auto"], "FREELLMAPI_KEY"),
            (["subq/subq-savant-1.4"], None),
        ):
            item = {"stream_id": 1, "models": models}
            if key_env is not None:
                item["key_env"] = key_env
            raw = json.dumps([item])
            with self.subTest(key_env=key_env):
                self.assertEqual(
                    review_streams.load_streams({"REVIEW_STREAMS": raw})[0]
                    .key_env,
                    key_env,
                )
                self.assertEqual(parse_streams(raw)[0].key_env, key_env)

    def test_invalid_review_streams_error_does_not_leak_env_value(self) -> None:
        # Аудит verify-audit6: сырое значение REVIEW_STREAMS печаталось в
        # stderr (первые 200 символов), вопреки докстрингу «значения env не
        # логируются». В исключении — только позиция ошибки.
        secret = "sentinel-super-secret-value-987"
        for raw in (
            '{"api_key": "' + secret + '",',
            '{"api_key": "' + secret + '"',
            "[" + secret,
            '[{"x": ' + secret + "}]",
        ):
            with self.subTest(raw=raw[:20]):
                with self.assertRaises(StreamConfigError) as ctx:
                    parse_streams(raw)
                message = str(ctx.exception)
                self.assertNotIn(secret, message)
                self.assertIn("invalid REVIEW_STREAMS", message)
        # Огромное число: ошибка invalid number/nesting без текста env.
        huge = (
            '{"api_key": "' + secret + '", "n": ' + "9" * 4301 + "}"
        )
        with self.assertRaises(StreamConfigError) as ctx:
            parse_streams(huge)
        self.assertNotIn(secret, str(ctx.exception))

    def test_load_config_missing_file_fails_closed(self) -> None:
        with self.assertRaises(StreamConfigError) as ctx:
            load_config("/nonexistent/fah.config.yml")
        self.assertIn("cannot read declarative config", str(ctx.exception))


class LoadConfigBoundsTest(unittest.TestCase):
    """Bounded чтение fah.config.yml: oversize/симлинк — StreamConfigError."""

    def test_at_limit_config_loads(self) -> None:
        from unittest import mock as _mock

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "fah.config.yml"
            raw = "review:\n  streams: []\n"
            path.write_text(raw, encoding="utf-8")
            with _mock.patch.object(review_streams, "MAX_CONFIG_BYTES", len(raw)):
                self.assertEqual(
                    review_streams.load_config(path), {"review": {"streams": []}}
                )

    def test_oversized_config_fails_closed(self) -> None:
        from unittest import mock as _mock

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "fah.config.yml"
            raw = "review:\n  streams: []\n"
            path.write_text(raw, encoding="utf-8")
            with _mock.patch.object(
                review_streams, "MAX_CONFIG_BYTES", len(raw) - 1
            ):
                with self.assertRaisesRegex(
                    StreamConfigError, "cannot read declarative config"
                ):
                    review_streams.load_config(path)

    def test_symlink_config_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            real = Path(tmp) / "real.yml"
            real.write_text("review:\n  streams: []\n", encoding="utf-8")
            link = Path(tmp) / "fah.config.yml"
            try:
                link.symlink_to(real)
            except (OSError, NotImplementedError):
                self.skipTest("symlinks are not supported on this platform")
            with self.assertRaisesRegex(
                StreamConfigError, "cannot read declarative config"
            ):
                review_streams.load_config(link)

if __name__ == "__main__":
    unittest.main()
