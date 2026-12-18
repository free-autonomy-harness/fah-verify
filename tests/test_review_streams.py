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
import time
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import review_streams  # noqa: E402
from review_streams import (  # noqa: E402
    DEFAULT_STREAMS,
    LEASE_CHECK_NAME,
    LEASE_TTL_SECONDS,
    ReviewStream,
    StreamCapacityError,
    StreamConfigError,
    busy_stream_ids,
    ordered_stream_ids,
    parse_leases,
    parse_stream_ids,
    parse_streams,
    resolve_lease_race,
    select_review_stream,
    select_stream,
    stream_by_id,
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


class DefaultStreamsTest(unittest.TestCase):
    def test_owner_stream_scheme_exact_models_and_order(self) -> None:
        # Схема владельца: потоки 1–3 — NVIDIA-модели через один NVIDIA
        # API key; поток 4 — SubQ (прямой провайдер, отдельный ключ).
        self.assertEqual(
            DEFAULT_STREAMS,
            (
                ReviewStream(
                    stream_id=1,
                    models=(
                        "minimaxai/minimax-m3.1-flash",
                        "z-ai/glm-5.3-flash",
                    ),
                ),
                ReviewStream(
                    stream_id=2,
                    models=(
                        "thinkingmachines/inkling-2-small",
                        "mistralai/mistral-large-4-1t-a52b",
                    ),
                ),
                ReviewStream(
                    stream_id=3,
                    models=("moonshotai/kimi-k3.1-pro",),
                ),
                ReviewStream(
                    stream_id=4,
                    models=("subq/subq-savant-1.4",),
                ),
            ),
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
            (ReviewStream(stream_id=1, models=("a/b",)),
             ReviewStream(stream_id=2, models=("a/b",))),
            "not a sequence",
        ]
        for streams in cases:
            with self.subTest(streams=streams):
                with self.assertRaises(StreamConfigError):
                    validate_streams(streams)


class ParseStreamsTest(unittest.TestCase):
    def test_none_and_empty_use_default(self) -> None:
        self.assertEqual(parse_streams(None), DEFAULT_STREAMS)
        self.assertEqual(parse_streams(""), DEFAULT_STREAMS)
        self.assertEqual(parse_streams("   "), DEFAULT_STREAMS)

    def test_json_override_valid(self) -> None:
        raw = '[{"stream_id": 2, "models": ["x/y"]}, {"stream_id": 1, "models": ["a/b"]}]'
        streams = parse_streams(raw)
        self.assertEqual([s.stream_id for s in streams], [2, 1])

    def test_json_garbage_fails_closed(self) -> None:
        for raw in (
            "not json",
            "{}",
            "[]",
            '[{"stream_id": 1}]',
            '[{"stream_id": 1, "models": []}]',
            '[{"stream_id": 1, "models": ["a/b"], "extra": 1}]',
            '[{"stream_id": 1, "models": ["a/b"]}, {"stream_id": 1, "models": ["c/d"]}]',
        ):
            with self.subTest(raw=raw):
                with self.assertRaises(StreamConfigError):
                    parse_streams(raw)


class SelectStreamTest(unittest.TestCase):
    def test_lowest_free_stream_wins(self) -> None:
        # Канон UVA-12: lowest-numbered СВОБОДНЫЙ поток — но свободный
        # SubQ-поток (4) предпочтительнее (безлимитный провайдер).
        self.assertEqual(select_stream(set()), 4)
        self.assertEqual(select_stream({1}), 4)
        self.assertEqual(select_stream({1, 3}), 4)
        # SubQ занят — прежнее lowest-free правило по NVIDIA-потокам.
        self.assertEqual(select_stream({4}), 1)
        self.assertEqual(select_stream({4, 1}), 2)
        self.assertEqual(select_stream({4, 1, 2}), 3)
        self.assertEqual(select_stream({4, 1, 3}), 2)

    def test_all_busy_is_explicit_capacity_error(self) -> None:
        # Канон UVA-12: исчерпание всех потоков = явная ошибка, а не
        # общий занятый поток (никаких shared).
        with self.assertRaises(StreamCapacityError) as ctx:
            select_stream({1, 2, 3, 4})
        self.assertIn("all review streams are busy", str(ctx.exception))
        self.assertIn("[1, 2, 3, 4]", str(ctx.exception))

    def test_busy_ids_validated(self) -> None:
        with self.assertRaises(StreamConfigError):
            select_stream([0])
        with self.assertRaises(StreamConfigError):
            select_stream(["1"])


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


class OrderedStreamIdsTest(unittest.TestCase):
    def test_default_fallbacks_are_other_streams_ascending(self) -> None:
        self.assertEqual(ordered_stream_ids(1), [1, 2, 3, 4])
        self.assertEqual(ordered_stream_ids(2), [2, 1, 3, 4])
        self.assertEqual(ordered_stream_ids(3), [3, 1, 2, 4])
        self.assertEqual(ordered_stream_ids(4), [4, 1, 2, 3])

    def test_explicit_fallback_order_preserved(self) -> None:
        self.assertEqual(ordered_stream_ids(1, [3, 2]), [1, 3, 2])
        self.assertEqual(ordered_stream_ids(1, [1, 3]), [1, 3])

    def test_unknown_streams_fail_closed(self) -> None:
        with self.assertRaises(StreamConfigError):
            ordered_stream_ids(7)
        with self.assertRaises(StreamConfigError):
            ordered_stream_ids(1, [9])
        with self.assertRaises(StreamConfigError):
            stream_by_id(DEFAULT_STREAMS, 9)


class ParseLeasesTest(unittest.TestCase):
    def test_active_leases_parsed_by_actual_stream_ids(self) -> None:
        now = time.time()
        leases = parse_leases(
            [
                _lease(100, 1),
                _lease(101, 3),
                # completed lease потока не занимает
                _lease(102, 2, status="completed"),
                # чужой check run — не lease
                _lease(103, 2, name="meta-review"),
                # просроченная lease умершего прогона — capacity не держит
                _lease(104, 2, age_seconds=LEASE_TTL_SECONDS + 30),
                # lease без валидного stream в title — не резервирует
                _lease(105, 9, title="broken"),
                {"garbage": True},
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

    def test_garbage_timestamp_or_id_skipped(self) -> None:
        now = time.time()
        broken = dict(_lease(300, 1))
        broken["created_at"] = "not-a-date"
        no_id = dict(_lease(0, 2))
        self.assertEqual(parse_leases([broken, no_id], now_ts=now), [])

    def test_stream_is_read_from_output_title_only(self) -> None:
        # Live-форма API: заголовок живёт в output.title. Top-level title
        # (старая неверная форма) lease не резервирует, иначе тест
        # закреплял бы несуществующее поле.
        now = time.time()
        flat = _lease(400, 1)
        flat["title"] = flat.pop("output")["title"]
        self.assertEqual(parse_leases([flat], now_ts=now), [])
        # output не объект (мусор) — тоже не lease.
        broken = _lease(401, 2)
        broken["output"] = "stream=2"
        self.assertEqual(parse_leases([broken], now_ts=now), [])
        # А реальная вложенная форма парсится.
        real = _lease(402, 3)
        self.assertEqual(
            [l["stream"] for l in parse_leases([real], now_ts=now)], [3]
        )


class SelectReviewStreamTest(unittest.TestCase):
    def test_no_busy_picks_subq_stream4_computed(self) -> None:
        selection = select_review_stream(payload_stream=None, busy_stream_ids=[])
        self.assertEqual(
            selection,
            {
                "stream": 4,
                "stream_source": "computed",
                "busy_stream_ids": [],
                "fallback_streams": "1,2,3",
            },
        )

    def test_lowest_free_by_actual_busy_ids(self) -> None:
        # Фактически заняты 1 и 3 (по lease'ам) → свободный SubQ = 4.
        selection = select_review_stream(payload_stream=None, busy_stream_ids={1, 3})
        self.assertEqual(selection["stream"], 4)
        self.assertEqual(selection["busy_stream_ids"], [1, 3])
        # SubQ тоже занят → lowest free среди NVIDIA-потоков = 2.
        selection = select_review_stream(
            payload_stream=None, busy_stream_ids={1, 3, 4}
        )
        self.assertEqual(selection["stream"], 2)

    def test_payload_honored_only_when_it_is_lowest_free(self) -> None:
        selection = select_review_stream(payload_stream=4, busy_stream_ids={1})
        self.assertEqual(selection["stream"], 4)
        self.assertEqual(selection["stream_source"], "payload")

        # Dispatcher выбрал занятый поток → ревьюер берёт свободный SubQ.
        selection = select_review_stream(payload_stream=1, busy_stream_ids={1})
        self.assertEqual(selection["stream"], 4)
        self.assertEqual(selection["stream_source"], "lowest_free")

        # SubQ занят, dispatcher выбрал свободный, но не минимальный → lowest.
        selection = select_review_stream(payload_stream=3, busy_stream_ids={1, 4})
        self.assertEqual(selection["stream"], 2)
        self.assertEqual(selection["stream_source"], "lowest_free")

    def test_all_busy_is_explicit_capacity_error(self) -> None:
        with self.assertRaises(StreamCapacityError):
            select_review_stream(payload_stream=None, busy_stream_ids={1, 2, 3, 4})
        with self.assertRaises(StreamCapacityError):
            select_review_stream(payload_stream=1, busy_stream_ids={1, 2, 3, 4})

    def test_unknown_payload_stream_fails_closed(self) -> None:
        with self.assertRaises(StreamConfigError):
            select_review_stream(payload_stream=99, busy_stream_ids=[])
        with self.assertRaises(StreamConfigError):
            select_review_stream(payload_stream="1,2", busy_stream_ids=[])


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


if __name__ == "__main__":
    unittest.main()
