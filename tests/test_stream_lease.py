"""Тесты lease-резервирования потока meta-review (канон T43/UVA-12).

Покрываются: захват lowest free, payload как предпочтение, гонка
(проигравший берёт следующий свободный), исчерпание потоков — явная
capacity-ошибка, TTL умерших lease, release (и его fail-safe).
"""
from __future__ import annotations

import copy
import re
import sys
import unittest
import urllib.error
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import review_streams  # noqa: E402
import stream_lease  # noqa: E402
from stream_lease import LeaseGitHub, acquire  # noqa: E402


def _config_with_nvidia_limit(limit: int) -> dict:
    """Копия репо-конфига с заданным лимитом NVIDIA.

    Тесты с семантикой limit=1 не должны зависеть от значения в
    fah.config.yml: владелец поднял repo-лимит NVIDIA до 5 (2026-12-24).
    """
    config = copy.deepcopy(review_streams.load_config())
    config.setdefault("providers", {}).setdefault("nvidia", {})["limit"] = limit
    return config


class FakeClock:
    def __init__(self) -> None:
        self.value = 1000.0

    def __call__(self) -> float:
        return self.value


class FakeLeaseGH:
    """Подмена GitHub для lease-операций: id монотонны (серверная семантика)."""

    def __init__(self, initial_leases: list[tuple] | None = None) -> None:
        rows = list(initial_leases or [])
        self._next_id = 100 + 10 * len(rows)
        # (id, stream, key_env) — key_env пуст у старых lease'ов.
        self.leases: list[tuple[int, int, str]] = [
            (row[0], row[1], row[2] if len(row) > 2 else "") for row in rows
        ]
        self.created: list[tuple[int, int]] = []
        self.created_key_envs: list[str] = []
        self.completed: list[int] = []
        self.list_calls = 0

    def _row(self, lease_id: int, stream: int, key_env: str = "") -> dict:
        import datetime as dt

        title = f"stream={stream}"
        if key_env:
            title += f" key_env={key_env}"
        return {
            "id": lease_id,
            "name": "meta-review-stream-lease",
            "status": "in_progress",
            "created_at": dt.datetime.now(dt.timezone.utc)
            .isoformat()
            .replace("+00:00", "Z"),
            # Live API: заголовок вложен в output.title.
            "output": {"title": title},
            "external_id": "run",
        }

    def list_leases(self, repo: str) -> list[dict]:
        self.list_calls += 1
        return [self._row(*row) for row in self.leases]

    def create_lease(
        self,
        repo: str,
        *,
        stream: int,
        key_env: str = "",
        run_id: str,
        run_attempt: str,
    ) -> int:
        self._next_id += 1
        self.leases.append((self._next_id, stream, key_env))
        self.created.append((self._next_id, stream))
        self.created_key_envs.append(key_env)
        return self._next_id

    def complete_lease(self, repo: str, lease_id: int) -> None:
        self.completed.append(lease_id)
        self.leases = [row for row in self.leases if row[0] != lease_id]


class AcquireTest(unittest.TestCase):
    def _acquire(self, gh: FakeLeaseGH, **kwargs: object) -> dict:
        params = {
            "payload_stream": None,
            "run_id": "run-1",
            "run_attempt": "1",
            "now": FakeClock(),
        }
        params.update(kwargs)
        return acquire(gh, "o/fah-verify", **params)  # type: ignore[arg-type]

    def test_no_leases_acquires_lowest_free_stream1(self) -> None:
        gh = FakeLeaseGH()
        selection = self._acquire(gh)
        self.assertEqual(selection["stream"], 1)
        self.assertEqual(selection["stream_source"], "computed")
        self.assertEqual(gh.created, [(selection["lease_id"], 1)])

    def test_acquire_reports_key_env_of_chosen_stream(self) -> None:
        # Поток несёт свой key_env: поток 1 → REVIEW_API_KEY.
        gh = FakeLeaseGH()
        selection = self._acquire(gh)
        self.assertEqual(selection["key_env"], "REVIEW_API_KEY")
        self.assertEqual(gh.created_key_envs, ["REVIEW_API_KEY"])
        # Занят поток 4 — выбранный поток 1 несёт свой ключ.
        gh = FakeLeaseGH([(100, 4)])
        selection = self._acquire(gh)
        self.assertEqual(selection["stream"], 1)
        self.assertEqual(selection["key_env"], "REVIEW_API_KEY")

    def test_key_capacity_exhaustion_is_explicit(self) -> None:
        # Один NVIDIA-ключ с лимитом 1 уже занят, SubQ-ключ тоже:
        # свободные потоки 2/3 есть, но ключи исчерпаны → явная ошибка.
        gh = FakeLeaseGH(
            [
                (100, 1, "REVIEW_API_KEY"),
                (101, 4, "SUBQ_API_KEY"),
                (102, 5, "FREELLMAPI_KEY"),
            ]
        )
        with self.assertRaises(Exception) as ctx:
            self._acquire(
                gh,
                key_limits={
                    "REVIEW_API_KEY": 1,
                    "SUBQ_API_KEY": 5,
                    "FREELLMAPI_KEY": 1,
                },
            )
        self.assertIn("REVIEW_API_KEY 1/1", str(ctx.exception))
        self.assertIn("SUBQ_API_KEY 1/5", str(ctx.exception))
        self.assertIn("FREELLMAPI_KEY 1/1", str(ctx.exception))
        self.assertEqual(gh.created, [])

    def test_capacity_not_enforced_without_limits(self) -> None:
        # Без явных лимитов прежняя stream-only семантика: свободные
        # потоки 2/3 доступны, даже если ключ уже занят одной lease.
        gh = FakeLeaseGH([(100, 1), (101, 4)])
        selection = self._acquire(gh)
        self.assertEqual(selection["stream"], 2)

    def test_alias_key_capacity_is_not_doubled(self) -> None:
        # REVIEW_API_KEY и NVIDIA_API_KEY_2 = одно значение → один ключ.
        # Одна lease на ключе исчерпывает лимит 1 для ОБОИХ имён: второй
        # поток на alias-имени не захватывается.
        env = {
            "REVIEW_API_KEY": "same-key-value",
            "NVIDIA_API_KEY_2": "same-key-value",
        }
        streams = (
            review_streams.ReviewStream(1, ("a/b",), "REVIEW_API_KEY"),
            review_streams.ReviewStream(2, ("c/d",), "NVIDIA_API_KEY_2"),
        )
        identity = review_streams.key_identity_map(
            env, [review_streams.stream_key_env(s) for s in streams]
        )
        limits = review_streams.stream_key_limits(
            streams,
            _config_with_nvidia_limit(1),
            identity=identity,
            env=env,
        )
        gh = FakeLeaseGH([(100, 1, "REVIEW_API_KEY")])
        with self.assertRaises(Exception) as ctx:
            self._acquire(
                gh,
                streams=streams,
                key_limits=limits,
                identity=identity,
            )
        self.assertIn("1/1", str(ctx.exception))
        self.assertEqual(gh.created, [])
        # Без identity (по-имённый учёт) то же состояние даёт ложный
        # второй слот на alias-имени — регресс-якорь.
        gh = FakeLeaseGH([(100, 1, "REVIEW_API_KEY")])
        selection = self._acquire(
            gh,
            streams=streams,
            key_limits={"REVIEW_API_KEY": 1, "NVIDIA_API_KEY_2": 1},
        )
        self.assertEqual(selection["stream"], 2)

    def test_busy_stream1_selects_lowest_free_stream2(self) -> None:
        gh = FakeLeaseGH([(100, 1)])
        selection = self._acquire(gh)
        self.assertEqual(selection["stream"], 2)
        self.assertEqual(selection["busy_stream_ids"], [1])

    def test_payload_preferred_only_if_lowest_free(self) -> None:
        gh = FakeLeaseGH()
        selection = self._acquire(gh, payload_stream=1)
        self.assertEqual((selection["stream"], selection["stream_source"]), (1, "payload"))

        # Payload не совпал с lowest free: payload=3 при занятых 1,2 не honored.
        gh = FakeLeaseGH([(100, 1), (101, 2)])
        selection = self._acquire(gh, payload_stream=3)
        self.assertEqual((selection["stream"], selection["stream_source"]), (3, "payload"))

        # Dispatcher выбрал занятый поток → lowest free по свежим lease'ам.
        gh = FakeLeaseGH([(100, 1)])
        selection = self._acquire(gh, payload_stream=1)
        self.assertEqual((selection["stream"], selection["stream_source"]), (2, "lowest_free"))

        # Payload honored, когда он совпал с lowest free.
        gh = FakeLeaseGH([(100, 1), (101, 4)])
        selection = self._acquire(gh, payload_stream=2)
        self.assertEqual((selection["stream"], selection["stream_source"]), (2, "payload"))

    def test_merger_payload_without_force_keeps_preference_semantics(self) -> None:
        # repository_dispatch/merger: payload остаётся предпочтением.
        gh = FakeLeaseGH()
        selection = self._acquire(gh, payload_stream=5)
        self.assertEqual(selection["stream"], 1)
        self.assertEqual(selection["stream_source"], "lowest_free")

    def test_force_stream5_is_acquired_when_stream1_free(self) -> None:
        # Ручной workflow_dispatch inputs.stream=5: занимаем 5, не 1.
        gh = FakeLeaseGH()
        selection = self._acquire(gh, force_stream=5)
        self.assertEqual(selection["stream"], 5)
        self.assertEqual(selection["stream_source"], "forced")
        # key_env форсированного потока прокидывается в lease и в output.
        self.assertEqual(selection["key_env"], "FREELLMAPI_KEY")
        self.assertEqual(gh.created, [(selection["lease_id"], 5)])
        self.assertEqual(gh.created_key_envs, ["FREELLMAPI_KEY"])

    def test_force_busy_stream_is_explicit_error(self) -> None:
        gh = FakeLeaseGH([(100, 5)])
        with self.assertRaises(review_streams.StreamCapacityError) as ctx:
            self._acquire(gh, force_stream=5)
        self.assertIn("forced stream 5", str(ctx.exception))
        # Никакой подмены другим потоком и никакой лишней lease.
        self.assertEqual(gh.created, [])

    def test_race_loser_takes_next_free_stream(self) -> None:
        # Гонка: у конкурента lease с меньшим id на том же потоке —
        # проигравший завершает свою lease и берёт следующий свободный.
        gh = FakeLeaseGH()
        # Конкурент появляется между select и resolve (только в раунде 1)
        # и остаётся в общем списке — детерминированный тай-брейк по id.
        original_list = gh.list_leases
        state = {"injected": False}

        def list_with_race_winner(repo: str) -> list[dict]:
            if gh.created and not state["injected"]:
                state["injected"] = True
                our_id, our_stream = gh.created[-1]
                gh.leases.append((our_id - 1, our_stream))
            return original_list(repo)

        gh.list_leases = list_with_race_winner  # type: ignore[method-assign]
        selection = self._acquire(gh)
        # Проиграли на stream 1 → взяли lowest free stream 2; своя
        # проигранная lease завершена (capacity не держит).
        self.assertEqual(selection["stream"], 2)
        self.assertEqual(len(gh.created), 2)
        self.assertIn(gh.created[0][0], gh.completed)

    def test_all_busy_is_explicit_capacity_error(self) -> None:
        # Канон UVA-12: исчерпание всех потоков = явная ошибка, без shared.
        gh = FakeLeaseGH([(100, 1), (101, 2), (102, 3), (103, 4), (104, 5), (105, 6), (106, 7), (107, 8), (108, 9), (109, 10)])
        with self.assertRaises(Exception) as ctx:
            self._acquire(gh)
        self.assertIn("all review streams are busy", str(ctx.exception))
        self.assertEqual(gh.created, [])

    def test_api_error_retries_then_fails_closed(self) -> None:
        from review_streams import StreamConfigError

        class Flaky(FakeLeaseGH):
            def __init__(self) -> None:
                super().__init__()
                self.calls = 0

            def list_leases(self, repo: str) -> list[dict]:
                self.calls += 1
                # Реальный LeaseGitHub оборачивает сбои API в
                # StreamConfigError — имитируем его контракт.
                raise StreamConfigError("boom")

        gh = Flaky()
        with self.assertRaises(Exception) as ctx:
            self._acquire(gh)
        # Ровно attempts попыток, затем fail-closed с точной причиной.
        self.assertEqual(gh.calls, stream_lease.LEASE_MAX_ATTEMPTS)
        self.assertIn("boom", str(ctx.exception))

    def test_stale_lease_does_not_hold_capacity(self) -> None:
        import datetime as dt

        stale = {
            "id": 99,
            "name": "meta-review-stream-lease",
            "status": "in_progress",
            "created_at": (
                dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=10_000)
            ).isoformat().replace("+00:00", "Z"),
            "output": {"title": "stream=1"},
            "external_id": "dead",
        }
        gh = FakeLeaseGH()
        original_list = gh.list_leases
        gh.list_leases = lambda repo: [stale] + original_list(repo)  # type: ignore[method-assign]
        # Реальное время: TTL сравнивается с настоящими timestamps.
        selection = self._acquire(gh, now=__import__("time").time)
        # Умерший прогон (lease старше TTL) поток 1 не держит → выбираем его.
        self.assertEqual(selection["stream"], 1)

    def test_stream_taken_between_listing_and_claim_is_reselected(self) -> None:
        # Конкурент занимает выбранный поток между первым листингом и
        # claim'ом: перечитка перед claim'ом обязана взять следующий
        # свободный, а не создавать lease на уже занятом потоке.
        gh = FakeLeaseGH()
        original_list = gh.list_leases
        calls = {"n": 0}

        def list_with_interleaving(repo: str) -> list[dict]:
            calls["n"] += 1
            if calls["n"] == 2:
                # Между select и claim появилась чужая lease на SubQ-поток 4.
                gh.leases.append((50, 4, ""))
            return original_list(repo)

        gh.list_leases = list_with_interleaving  # type: ignore[method-assign]
        selection = self._acquire(gh)
        self.assertEqual(selection["stream"], 1)
        self.assertEqual([stream for _, stream in gh.created], [1])
        # На потоке 4 только чужая lease, на потоке 1 только наша.
        self.assertEqual(sorted(stream for _, stream, _ in gh.leases), [1, 4])

    def test_garbage_lease_payload_fails_closed_without_retry(self) -> None:
        import datetime as dt

        class Garbage(FakeLeaseGH):
            def list_leases(self, repo: str) -> list[dict]:
                self.list_calls += 1
                return [
                    {
                        "id": 1,
                        "name": "meta-review-stream-lease",
                        "status": "in_progress",
                        "created_at": dt.datetime.now(dt.timezone.utc)
                        .isoformat()
                        .replace("+00:00", "Z"),
                        "output": {"title": "stream=oops"},
                        "external_id": "x",
                    }
                ]

        gh = Garbage()
        with self.assertRaises(review_streams.LeasePayloadError):
            self._acquire(gh)
        # Один листинг: мусорный payload не ретраится и не уводит в fallback.
        self.assertEqual(gh.list_calls, 1)
        self.assertEqual(gh.created, [])

    def test_listing_failure_after_create_releases_lease(self) -> None:
        # Сбой листинга сразу после create не держит поток до TTL: своя
        # lease освобождается best-effort, исходная ошибка пробрасывается.
        class FailAfterCreate(FakeLeaseGH):
            def list_leases(self, repo: str) -> list[dict]:
                if self.created:
                    raise review_streams.LeasePayloadError("garbage after create")
                return super().list_leases(repo)

        gh = FailAfterCreate()
        with self.assertRaises(review_streams.LeasePayloadError):
            self._acquire(gh)
        self.assertEqual(len(gh.created), 1)
        self.assertEqual(gh.completed, [gh.created[0][0]])
        self.assertEqual(gh.leases, [])

    def test_release_failure_after_create_does_not_mask_listing_error(self) -> None:
        # Best-effort release: его ошибка не подменяет исходную ошибку.
        class FailRelease(FakeLeaseGH):
            def list_leases(self, repo: str) -> list[dict]:
                if self.created:
                    raise review_streams.LeasePayloadError("garbage after create")
                return super().list_leases(repo)

            def complete_lease(self, repo: str, lease_id: int) -> None:
                raise review_streams.StreamConfigError("release down")

        gh = FailRelease()
        with self.assertRaises(review_streams.LeasePayloadError):
            self._acquire(gh)

    def test_resolve_lease_race_respects_key_limits_and_identity(self) -> None:
        streams = (
            review_streams.ReviewStream(1, ("a/b",), "REVIEW_API_KEY"),
            review_streams.ReviewStream(2, ("c/d",), "NVIDIA_API_KEY_2"),
            review_streams.ReviewStream(3, ("subq/model",), "SUBQ_API_KEY"),
        )
        identity = {
            "REVIEW_API_KEY": "REVIEW_API_KEY",
            "NVIDIA_API_KEY_2": "REVIEW_API_KEY",
            "SUBQ_API_KEY": "SUBQ_API_KEY",
        }
        leases = [
            {"lease_id": 101, "stream": 1, "key_env": "REVIEW_API_KEY"},
            {"lease_id": 102, "stream": 2, "key_env": "NVIDIA_API_KEY_2"},
            {"lease_id": 103, "stream": 3, "key_env": "SUBQ_API_KEY"},
        ]
        limits = {"REVIEW_API_KEY": 1, "SUBQ_API_KEY": 5}
        # Меньший lease_id (101) на общем ключе побеждает; больший (102)
        # на другом потоке того же alias-ключа при limit=1 проигрывает.
        self.assertTrue(
            stream_lease.resolve_lease_race(
                my_lease_id=101,
                my_stream=1,
                leases=leases,
                my_key_env="REVIEW_API_KEY",
                streams=streams,
                key_limits=limits,
                identity=identity,
            )
        )
        self.assertFalse(
            stream_lease.resolve_lease_race(
                my_lease_id=102,
                my_stream=2,
                leases=leases,
                my_key_env="NVIDIA_API_KEY_2",
                streams=streams,
                key_limits=limits,
                identity=identity,
            )
        )
        # Другой ключ (SUBQ_API_KEY) не мешает и не блокируется.
        self.assertTrue(
            stream_lease.resolve_lease_race(
                my_lease_id=103,
                my_stream=3,
                leases=leases,
                my_key_env="SUBQ_API_KEY",
                streams=streams,
                key_limits=limits,
                identity=identity,
            )
        )
        # При limit=2 оба lease (101 и 102) помещаются.
        self.assertTrue(
            stream_lease.resolve_lease_race(
                my_lease_id=102,
                my_stream=2,
                leases=leases,
                my_key_env="NVIDIA_API_KEY_2",
                streams=streams,
                key_limits={"REVIEW_API_KEY": 2, "SUBQ_API_KEY": 5},
                identity=identity,
            )
        )

    def test_race_across_streams_same_alias_key_limit_one_loser_fails(self) -> None:
        # Два потока делят один ключ через alias при limit=1.
        # Конкурент с меньшим lease_id успевает занять поток 2 на alias-имени
        # после нашей TOCTOU-перечитки: мы проигрываем гонку по identity,
        # закрываем свой lease и при отсутствии других ключей падаем.
        env = {
            "REVIEW_API_KEY": "same-key-value",
            "NVIDIA_API_KEY_2": "same-key-value",
        }
        streams = (
            review_streams.ReviewStream(1, ("a/b",), "REVIEW_API_KEY"),
            review_streams.ReviewStream(2, ("c/d",), "NVIDIA_API_KEY_2"),
        )
        identity = review_streams.key_identity_map(
            env, [review_streams.stream_key_env(s) for s in streams]
        )
        limits = review_streams.stream_key_limits(
            streams,
            _config_with_nvidia_limit(1),
            identity=identity,
            env=env,
        )
        gh = FakeLeaseGH()
        original_list = gh.list_leases
        state = {"injected": False}

        def list_with_alias_competitor(repo: str) -> list[dict]:
            if gh.created and not state["injected"]:
                state["injected"] = True
                our_id, _ = gh.created[-1]
                gh.leases.append((our_id - 1, 2, "NVIDIA_API_KEY_2"))
            return original_list(repo)

        gh.list_leases = list_with_alias_competitor  # type: ignore[method-assign]
        with self.assertRaises(review_streams.StreamCapacityError):
            self._acquire(
                gh,
                streams=streams,
                key_limits=limits,
                identity=identity,
            )
        self.assertEqual(len(gh.created), 1)
        self.assertEqual(gh.completed, [gh.created[0][0]])

    def test_race_across_streams_same_key_env_loser_retries_on_other_key(self) -> None:
        # Два потока с одним key_env (limit=1) + третий поток с другим ключом.
        # Проигравший гонку по ключу закрывает свой lease и на следующей
        # попытке захватывает поток со свободным ключом.
        env = {
            "REVIEW_API_KEY": "key-one",
            "NVIDIA_API_KEY_2": "key-two",
        }
        streams = (
            review_streams.ReviewStream(1, ("a/b",), "REVIEW_API_KEY"),
            review_streams.ReviewStream(2, ("c/d",), "REVIEW_API_KEY"),
            review_streams.ReviewStream(3, ("e/f",), "NVIDIA_API_KEY_2"),
        )
        identity = review_streams.key_identity_map(
            env, [review_streams.stream_key_env(s) for s in streams]
        )
        limits = review_streams.stream_key_limits(
            streams,
            _config_with_nvidia_limit(1),
            identity=identity,
            env=env,
        )
        gh = FakeLeaseGH()
        original_list = gh.list_leases
        state = {"injected": False}

        def list_with_same_key_competitor(repo: str) -> list[dict]:
            if gh.created and not state["injected"]:
                state["injected"] = True
                our_id, _ = gh.created[-1]
                gh.leases.append((our_id - 1, 2, "REVIEW_API_KEY"))
            return original_list(repo)

        gh.list_leases = list_with_same_key_competitor  # type: ignore[method-assign]
        selection = self._acquire(
            gh,
            streams=streams,
            key_limits=limits,
            identity=identity,
        )
        self.assertEqual(selection["stream"], 3)
        self.assertEqual(selection["key_env"], "NVIDIA_API_KEY_2")
        self.assertEqual(len(gh.created), 2)
        self.assertEqual(gh.completed, [gh.created[0][0]])


class CapacityWaitTest(unittest.TestCase):
    """Bounded ожидание свободного потока: backoff, fail-closed, без steal."""

    def _all_busy(self) -> FakeLeaseGH:
        return FakeLeaseGH(
            [(100, 1), (101, 2), (102, 3), (103, 4), (104, 5), (105, 6), (106, 7), (107, 8), (108, 9), (109, 10)]
        )

    def _acquire(self, gh: FakeLeaseGH, **kwargs: object) -> dict:
        params = {
            "payload_stream": None,
            "run_id": "run-1",
            "run_attempt": "1",
            "now": FakeClock(),
        }
        params.update(kwargs)
        return acquire(gh, "o/fah-verify", **params)  # type: ignore[arg-type]

    def test_waits_with_backoff_until_stream_frees(self) -> None:
        # Все потоки заняты; на третьей паузе поток 1 освобождается.
        # Fake sleep: никаких реальных минут, время не идёт.
        gh = self._all_busy()
        sleeps: list[float] = []

        def sleep(seconds: float) -> None:
            sleeps.append(seconds)
            if len(sleeps) == 3:
                gh.leases = [row for row in gh.leases if row[0] != 100]

        selection = self._acquire(
            gh,
            wait_seconds=600,
            wait_initial=15,
            wait_max=120,
            sleep=sleep,
        )
        self.assertEqual(selection["stream"], 1)
        # Backoff 15 → 30 → 60: не tight-loop и не фиксированная пауза.
        self.assertEqual(sleeps, [15, 30, 60])
        self.assertEqual(selection["waited_seconds"], 105)

    def test_exhausted_budget_keeps_original_capacity_error(self) -> None:
        # Бюджет исчерпан: прежняя capacity-ошибка (fail-closed), никакого
        # перехвата чужого lease (ни create, ни complete).
        gh = self._all_busy()
        sleeps: list[float] = []
        with self.assertRaises(review_streams.StreamCapacityError) as ctx:
            self._acquire(
                gh,
                wait_seconds=100,
                wait_initial=15,
                wait_max=120,
                sleep=sleeps.append,
            )
        self.assertIn("all review streams are busy", str(ctx.exception))
        # 15+30+55 = 100: суммарно ровно бюджет, затем падение.
        self.assertEqual(sleeps, [15, 30, 55])
        self.assertEqual(gh.created, [])
        self.assertEqual(gh.completed, [])
        self.assertEqual(len(gh.leases), 10)

    def test_backoff_doubles_and_caps(self) -> None:
        # Паузы: 15, 30, 60, затем cap 120; ни одной нулевой/отрицательной.
        gh = self._all_busy()
        sleeps: list[float] = []
        with self.assertRaises(review_streams.StreamCapacityError):
            self._acquire(
                gh,
                wait_seconds=1000,
                wait_initial=15,
                wait_max=120,
                sleep=sleeps.append,
            )
        self.assertEqual(sleeps[:6], [15, 30, 60, 120, 120, 120])
        self.assertGreaterEqual(min(sleeps), 1)
        self.assertEqual(sum(sleeps), 1000)

    def test_free_stream_does_not_wait(self) -> None:
        gh = FakeLeaseGH([(100, 1)])
        sleeps: list[float] = []
        selection = self._acquire(
            gh, wait_seconds=600, wait_initial=15, wait_max=120,
            sleep=sleeps.append,
        )
        self.assertEqual(selection["stream"], 2)
        self.assertEqual(sleeps, [])
        self.assertEqual(selection["waited_seconds"], 0)

    def test_zero_budget_keeps_immediate_failure(self) -> None:
        # Default (wait_seconds=0) — прежнее поведение: сразу exit 2.
        gh = self._all_busy()
        sleeps: list[float] = []

        def sleep(seconds: float) -> None:
            sleeps.append(seconds)

        with self.assertRaises(review_streams.StreamCapacityError):
            self._acquire(gh, sleep=sleep)
        self.assertEqual(sleeps, [])

    def test_invalid_wait_params_fail_closed(self) -> None:
        gh = FakeLeaseGH()
        for bad in (
            {"wait_seconds": float("nan")},
            {"wait_seconds": float("inf")},
            {"wait_seconds": -1},
            {"wait_seconds": True},
            {"wait_seconds": "oops"},
            # Бюджет задан, но паузы нулевые/отрицательные.
            {"wait_seconds": 10, "wait_initial": 0},
            {"wait_seconds": 10, "wait_initial": 5, "wait_max": 1},
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(review_streams.StreamConfigError):
                    self._acquire(gh, **bad)
        self.assertEqual(gh.created, [])

    def test_non_capacity_errors_do_not_wait(self) -> None:
        # Бюджет задан, но ошибка не capacity: ожидание не включается.
        # Auth/API-сбой и битый payload lease'а падают сразу, не тратя
        # бюджет на бессмысленные повторы (истечение TTL их не лечит).
        import datetime as dt

        class AuthDown(FakeLeaseGH):
            def list_leases(self, repo: str) -> list[dict]:
                self.list_calls += 1
                raise review_streams.StreamConfigError("HTTP 401 Bad credentials")

        class Garbage(FakeLeaseGH):
            def list_leases(self, repo: str) -> list[dict]:
                self.list_calls += 1
                return [
                    {
                        "id": 1,
                        "name": "meta-review-stream-lease",
                        "status": "in_progress",
                        "created_at": dt.datetime.now(dt.timezone.utc)
                        .isoformat()
                        .replace("+00:00", "Z"),
                        "output": {"title": "stream=oops"},
                        "external_id": "x",
                    }
                ]

        for gh_cls, expected in (
            (AuthDown, review_streams.StreamConfigError),
            (Garbage, review_streams.LeasePayloadError),
        ):
            with self.subTest(error=expected.__name__):
                gh = gh_cls()
                sleeps: list[float] = []
                with self.assertRaises(expected):
                    self._acquire(
                        gh,
                        wait_seconds=600,
                        wait_initial=15,
                        wait_max=120,
                        sleep=sleeps.append,
                    )
                # Ни одной паузы: wait-цикл реагирует только на capacity.
                self.assertEqual(sleeps, [])
                self.assertEqual(gh.created, [])

    def test_retry_logs_attempts_with_progress(self) -> None:
        # Каждая пауза видна в stderr: причина, длительность и прогресс
        # бюджета. В лог попадают только ошибка и тайминги, без lease
        # payload и без секретов.
        import contextlib
        import io

        gh = self._all_busy()
        sleeps: list[float] = []
        stderr = io.StringIO()

        def sleep(seconds: float) -> None:
            sleeps.append(seconds)
            if len(sleeps) == 2:
                gh.leases = [row for row in gh.leases if row[0] != 100]

        with contextlib.redirect_stderr(stderr):
            selection = self._acquire(
                gh,
                wait_seconds=100,
                wait_initial=15,
                wait_max=120,
                sleep=sleep,
            )
        self.assertEqual(selection["stream"], 1)
        self.assertEqual(sleeps, [15, 30])
        log = stderr.getvalue()
        self.assertIn("retry in 15s (waited 0/100s)", log)
        self.assertIn("retry in 30s (waited 15/100s)", log)
        self.assertIn("all review streams are busy", log)
        for line in log.splitlines():
            self.assertTrue(line.startswith("stream_lease: "), line)
            self.assertNotIn("Bearer", line)
            self.assertNotIn("token", line)


class WaitedSecondsFormTest(unittest.TestCase):
    """Дробное ожидание не теряется при выводе (нит ревью verify#56)."""

    def test_report_keeps_fraction_and_output_rounds_up(self) -> None:
        # int() усекал 0.4 до 0: отчёт обязан сохранить дробь, а целый
        # GITHUB_OUTPUT для бюджета workflow округляется вверх.
        self.assertEqual(stream_lease._waited_seconds_forms(0.4), ("0.4", "1"))
        self.assertEqual(stream_lease._waited_seconds_forms(12.7), ("12.7", "13"))
        self.assertEqual(stream_lease._waited_seconds_forms(105.0), ("105", "105"))
        self.assertEqual(stream_lease._waited_seconds_forms(0), ("0", "0"))
        self.assertEqual(stream_lease._waited_seconds_forms(None), ("0", "0"))
        self.assertEqual(
            stream_lease._waited_seconds_forms(float("nan")), ("0", "0")
        )


class LeaseGitHubValidationTest(unittest.TestCase):
    def test_missing_token_fails_closed(self) -> None:
        import os
        from unittest import mock

        gh = LeaseGitHub("")
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(Exception) as ctx:
                gh.list_leases("o/fah-verify")
        self.assertIn("GH_TOKEN", str(ctx.exception))

    def test_list_leases_sends_filter_all(self) -> None:
        # Дефолт check-runs API — filter=latest: он прячет одновременные
        # lease'ы с одинаковым именем. Параметр обязан реально уходить в
        # запрос, иначе взаимного исключения потоков нет.
        gh = LeaseGitHub("token")
        paths: list[str] = []

        def fake_request(method: str, path: str, data: object = None) -> dict:
            paths.append(path)
            return {"check_runs": []}

        gh._request = fake_request  # type: ignore[method-assign]
        self.assertEqual(gh.list_leases("o/fah-verify"), [])
        self.assertEqual(len(paths), 2)
        for path in paths:
            self.assertIn("filter=all", path)
            self.assertIn("check_name=meta-review-stream-lease", path)
            self.assertIn("per_page=100", path)
            self.assertIn("page=1", path)
        self.assertIn("status=in_progress", paths[0])
        self.assertIn("status=queued", paths[1])

    def test_list_leases_reads_all_pages(self) -> None:
        # >100 check runs: активная lease на второй странице не теряется.
        gh = LeaseGitHub("token")
        paths: list[str] = []
        page_size = review_streams.LEASE_PER_PAGE

        def fake_request(method: str, path: str, data: object = None) -> dict:
            paths.append(path)
            page = int(re.search(r"[&?]page=(\d+)", path).group(1))
            if page == 1:
                # Полная страница заставляет листинг читать следующую.
                return {"check_runs": [{"id": i} for i in range(page_size)]}
            # Вторая (неполная) страница: ровно она несёт активную lease.
            return {"check_runs": [{"id": 999}]}

        gh._request = fake_request  # type: ignore[method-assign]
        runs = gh.list_leases("o/fah-verify")
        self.assertEqual(len(runs), 2 * (page_size + 1))
        self.assertEqual(runs[-1], {"id": 999})
        self.assertEqual(len(paths), 4)  # 2 статуса × 2 страницы
        for path in paths:
            self.assertIn("filter=all", path)
            self.assertIn("per_page=100", path)
        self.assertIn("page=2", paths[1])
        self.assertIn("status=queued", paths[2])

    def test_list_leases_non_list_check_runs_fails_closed(self) -> None:
        # Мусорный payload страницы не маскируется пустым списком.
        gh = LeaseGitHub("token")
        gh._request = lambda method, path, data=None: {"check_runs": "nope"}  # type: ignore[assignment]
        with self.assertRaises(review_streams.LeasePayloadError):
            gh.list_leases("o/fah-verify")

    def test_create_lease_title_carries_stream_and_key_env_name(self) -> None:
        # В заголовке lease только ИМЯ ключа (никогда значение): по нему
        # считается занятость ключа без чтения секретов.
        gh = LeaseGitHub("token")
        requests: list[tuple[str, str, dict]] = []

        def fake_request(method: str, path: str, data: dict | None = None) -> dict:
            requests.append((method, path, data or {}))
            return {"id": 7}

        gh._request = fake_request  # type: ignore[method-assign]
        lease_id = gh.create_lease(
            "o/fah-verify",
            stream=4,
            key_env="SUBQ_API_KEY",
            run_id="42",
            run_attempt="1",
        )
        self.assertEqual(lease_id, 7)
        title = requests[0][2]["output"]["title"]
        self.assertEqual(title, "stream=4 key_env=SUBQ_API_KEY")

    def test_request_rejects_plain_http_and_foreign_hosts(self) -> None:
        from unittest import mock

        gh = LeaseGitHub("token")
        bad_paths = [
            "http://api.github.com/repos/o/fah-verify/check-runs",
            "http://evil.example/steal",
            "https://evil.example/steal",
            "https://api.github.com.evil.example/repos/o/r",
            "//evil.example/steal",
            "repos/o/fah-verify/check-runs",
            "",
        ]
        with mock.patch("urllib.request.urlopen") as mock_urlopen:
            for bad_path in bad_paths:
                with self.subTest(path=bad_path):
                    with self.assertRaises(review_streams.StreamConfigError):
                        gh._request("GET", bad_path)
            mock_urlopen.assert_not_called()

    def test_request_allows_relative_and_https_api_github(self) -> None:
        from unittest import mock

        gh = LeaseGitHub("token")
        seen_urls: list[str] = []

        class FakeResponse:
            def __enter__(self) -> "FakeResponse":
                return self

            def __exit__(self, *args: object) -> None:
                return None

            def read(self, size: int = -1) -> bytes:
                return b'{"ok": true}'

        def fake_urlopen(req: object, timeout: int = 30) -> FakeResponse:
            seen_urls.append(getattr(req, "full_url"))
            return FakeResponse()

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            self.assertEqual(gh._request("GET", "/repos/o/r"), {"ok": True})
            self.assertEqual(
                gh._request("GET", "https://api.github.com/repos/o/r"),
                {"ok": True},
            )
        self.assertEqual(
            seen_urls,
            [
                "https://api.github.com/repos/o/r",
                "https://api.github.com/repos/o/r",
            ],
        )


class BoundedReadTest(unittest.TestCase):
    """P4: ответ/тело ошибки GitHub API читаются с лимитом (без unbounded)."""

    class _Stream:
        def __init__(self, data: bytes, content_length: str | None = None) -> None:
            self._data = data
            self._pos = 0
            self.requested: list[int] = []
            self.headers = (
                {} if content_length is None else {"Content-Length": content_length}
            )

        def read(self, size: int = -1) -> bytes:
            self.requested.append(size)
            if size is None or size < 0:
                chunk = self._data[self._pos :]
            else:
                chunk = self._data[self._pos : self._pos + size]
            self._pos += len(chunk)
            return chunk

    def test_normal_response_is_byte_for_byte(self) -> None:
        payload = b'{"ok": true, "n": 1}'
        stream = self._Stream(payload, str(len(payload)))
        self.assertEqual(
            stream_lease._read_limited(stream, 1024, what="resp"), payload
        )
        # Чтение ограничено cap+1, а не безразмерным read().
        self.assertEqual(stream.requested, [1025])

    def test_oversized_content_length_response_is_refused(self) -> None:
        stream = self._Stream(b"{}", str(stream_lease.MAX_RESPONSE_BYTES + 1))
        with self.assertRaises(stream_lease.StreamConfigError) as ctx:
            stream_lease._read_limited(
                stream, stream_lease.MAX_RESPONSE_BYTES, what="resp"
            )
        self.assertIn("exceeds cap", str(ctx.exception))
        # До чтения тела дело не дошло (Content-Length отсечён заранее).
        self.assertEqual(stream.requested, [])

    def test_oversized_body_without_content_length_is_refused(self) -> None:
        # Chunked/без Content-Length: превышение ловится по факту чтения.
        limit = 16
        stream = self._Stream(b"x" * (limit + 5))
        with self.assertRaises(stream_lease.StreamConfigError) as ctx:
            stream_lease._read_limited(stream, limit, what="resp")
        self.assertIn("exceeds cap", str(ctx.exception))
        self.assertEqual(stream.requested, [limit + 1])

    def test_request_oversized_response_fails_closed(self) -> None:
        from unittest import mock

        gh = LeaseGitHub("token")


        class Oversized:
            headers = {"Content-Length": str(stream_lease.MAX_RESPONSE_BYTES + 1)}

            def __enter__(self) -> "Oversized":
                return self

            def __exit__(self, *args: object) -> None:
                return None

            def read(self, size: int = -1) -> bytes:
                raise AssertionError("read must not be called past Content-Length")

        with mock.patch("urllib.request.urlopen", return_value=Oversized()):
            with self.assertRaises(stream_lease.StreamConfigError):
                gh._request("GET", "/repos/o/r")

    def test_error_body_is_capped_and_truncated(self) -> None:
        from unittest import mock

        gh = LeaseGitHub("token")

        class HugeError(urllib.error.HTTPError):
            def __init__(self) -> None:
                super().__init__(
                    "https://api.github.com/repos/o/r", 500, "boom", {}, None
                )
                self.requested: list[int] = []

            def read(self, size: int = -1) -> bytes:
                self.requested.append(size)
                return b"e" * (stream_lease.MAX_ERROR_BYTES + 1000)

        err = HugeError()
        with mock.patch("urllib.request.urlopen", side_effect=err):
            with self.assertRaises(stream_lease.StreamConfigError) as ctx:
                gh._request("GET", "/repos/o/r")
        msg = str(ctx.exception)
        self.assertIn("GitHub API 500", msg)
        self.assertIn("[truncated]", msg)
        # Чтение ошибки ограничено cap+1, не безразмерное.
        self.assertEqual(err.requested, [stream_lease.MAX_ERROR_BYTES + 1])

    def test_normal_error_body_preserved_without_truncation_marker(self) -> None:
        from unittest import mock

        gh = LeaseGitHub("token")
        body = b'{"message": "Bad credentials"}'

        class SmallError(urllib.error.HTTPError):
            def __init__(self) -> None:
                super().__init__(
                    "https://api.github.com/repos/o/r", 401, "unauth", {}, None
                )

            def read(self, size: int = -1) -> bytes:
                return body

        with mock.patch("urllib.request.urlopen", side_effect=SmallError()):
            with self.assertRaises(stream_lease.StreamConfigError) as ctx:
                gh._request("GET", "/repos/o/r")
        msg = str(ctx.exception)
        self.assertIn('GitHub API 401 for /repos/o/r: {"message": "Bad credentials"}', msg)
        self.assertNotIn("[truncated]", msg)


class ReleaseTest(unittest.TestCase):
    def test_release_completes_lease(self) -> None:
        gh = FakeLeaseGH([(100, 2)])
        gh.complete_lease("o/fah-verify", 100)
        self.assertEqual(gh.completed, [100])

    def test_release_error_is_fail_safe(self) -> None:
        import io
        from contextlib import redirect_stderr

        class Broken(FakeLeaseGH):
            def complete_lease(self, repo: str, lease_id: int) -> None:
                raise Exception("api down")

        buffer = io.StringIO()
        with redirect_stderr(buffer):
            # release в CLI глотает сбой (lease стареет по TTL) — exit 0.
            code = stream_lease.main(
                ["release", "--repo", "o/fah-verify", "--lease-id", "5"]
            )
        self.assertEqual(code, 0)
        self.assertIn("ages out by TTL", buffer.getvalue())


class CliAcquireTest(unittest.TestCase):
    def test_huge_payload_stream_is_clean_error(self) -> None:
        # parse_stream_ids на огромном числе: exit 2, не ValueError.
        import contextlib
        import io

        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            code = stream_lease.main(
                [
                    "acquire",
                    "--repo",
                    "o/fah-verify",
                    "--payload-stream",
                    "9" * 5000,
                ]
            )
        self.assertEqual(code, 2)
        self.assertIn("too many digits", stderr.getvalue())

    def test_release_cli_garbage_lease_id_is_clean_error(self) -> None:
        # int(args.lease_id) не должен вылетать трейсбеком из CLI.
        import contextlib
        import io

        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            for bad in ("abc", "9" * 5000):
                with self.subTest(bad=bad[:8]):
                    self.assertEqual(
                        stream_lease.main(
                            [
                                "release",
                                "--repo",
                                "o/fah-verify",
                                "--lease-id",
                                bad,
                            ]
                        ),
                        2,
                    )
        self.assertIn("must be an integer", stderr.getvalue())

    def test_enforce_capacity_honors_review_streams_override(self) -> None:
        # Оба пути (с флагом и без) читают одну конфигурацию потоков:
        # REVIEW_STREAMS-override приоритетнее review.streams из файла.
        # Без override был бы выбран SubQ-поток 4, с ним есть только поток 1.
        import contextlib
        import io
        import json
        import os
        from unittest import mock

        gh = FakeLeaseGH()
        override = json.dumps(
            [{"stream_id": 1, "models": ["a/b"], "key_env": "REVIEW_API_KEY"}]
        )
        stdout = io.StringIO()
        with mock.patch.dict(
            os.environ,
            {"GH_TOKEN": "token", "REVIEW_STREAMS": override},
            clear=False,
        ), mock.patch.object(
            stream_lease, "LeaseGitHub", lambda token: gh
        ), contextlib.redirect_stdout(stdout):
            code = stream_lease.main(
                ["acquire", "--repo", "o/fah-verify", "--enforce-capacity"]
            )
        self.assertEqual(code, 0)
        output = stdout.getvalue()
        self.assertIn("stream=1", output)
        self.assertIn("key_env=REVIEW_API_KEY", output)

    def test_cli_force_stream_outputs_forced_selection(self) -> None:
        # workflow_dispatch inputs.stream=5: CLI force отдаёт поток 5 и его
        # key_env (по нему workflow стартует FreeLLMAPI-роутер).
        import contextlib
        import io
        import os
        from unittest import mock

        gh = FakeLeaseGH()
        stdout = io.StringIO()
        with mock.patch.dict(
            os.environ, {"GH_TOKEN": "token"}, clear=False
        ), mock.patch.object(
            stream_lease, "LeaseGitHub", lambda token: gh
        ), contextlib.redirect_stdout(stdout):
            code = stream_lease.main(
                ["acquire", "--repo", "o/fah-verify", "--force-stream", "5"]
            )
        self.assertEqual(code, 0)
        output = stdout.getvalue()
        self.assertIn("stream=5", output)
        self.assertIn("stream_source=forced", output)
        self.assertIn("key_env=FREELLMAPI_KEY", output)
        self.assertEqual(gh.created_key_envs, ["FREELLMAPI_KEY"])

    def test_cli_wait_options_reach_acquire_and_fail_closed(self) -> None:
        # CLI --wait-seconds: bounded ожидание реально включается (fake
        # sleep), по исчерпании — exit 2 с прежней capacity-ошибкой и
        # подсказкой про TTL, а не перехват чужого lease.
        import contextlib
        import io
        import os
        from unittest import mock

        gh = FakeLeaseGH(
            [(100, 1), (101, 2), (102, 3), (103, 4), (104, 5), (105, 6), (106, 7), (107, 8), (108, 9), (109, 10)]
        )
        sleeps: list[float] = []
        stderr = io.StringIO()
        with mock.patch.dict(
            os.environ, {"GH_TOKEN": "token"}, clear=False
        ), mock.patch.object(
            stream_lease, "LeaseGitHub", lambda token: gh
        ), mock.patch.object(
            stream_lease.time, "sleep", sleeps.append
        ), contextlib.redirect_stderr(stderr):
            code = stream_lease.main(
                [
                    "acquire",
                    "--repo",
                    "o/fah-verify",
                    "--wait-seconds",
                    "45",
                    "--wait-initial",
                    "10",
                    "--wait-max",
                    "10",
                ]
            )
        self.assertEqual(code, 2)
        # 10+10+10+10+5 = 45: бюджет исчерпан, tight-loop нет.
        self.assertEqual(sleeps, [10, 10, 10, 10, 5])
        self.assertIn("capacity exhausted", stderr.getvalue())
        self.assertIn("all review streams are busy", stderr.getvalue())
        self.assertIn("2700s TTL", stderr.getvalue())
        self.assertEqual(gh.created, [])

    def test_cli_waited_seconds_fraction_survives_to_report(self) -> None:
        # acquire копит дробное ожидание: прежний int() усекал 0.4 до 0 и
        # молча терял факт ожидания. Отчёт печатает точное значение, а
        # GITHUB_OUTPUT остаётся целым (вверх) для бюджета workflow.
        import contextlib
        import io
        import os
        import tempfile
        from unittest import mock

        for pause, report, integer in ((0.4, "0.4", "1"), (12.7, "12.7", "13")):
            with self.subTest(pause=pause):
                gh = FakeLeaseGH(
                    [(100, 1), (101, 2), (102, 3), (103, 4), (104, 5), (105, 6), (106, 7), (107, 8), (108, 9), (109, 10)]
                )
                sleeps: list[float] = []

                def sleep(seconds: float) -> None:
                    sleeps.append(seconds)
                    # После первой паузы поток 1 освобождается.
                    if len(sleeps) == 1:
                        gh.leases = [row for row in gh.leases if row[0] != 100]

                stdout = io.StringIO()
                stderr = io.StringIO()
                with tempfile.TemporaryDirectory() as tmp:
                    output_path = os.path.join(tmp, "github_output")
                    with mock.patch.dict(
                        os.environ,
                        {"GH_TOKEN": "token", "GITHUB_OUTPUT": output_path},
                        clear=False,
                    ), mock.patch.object(
                        stream_lease, "LeaseGitHub", lambda token: gh
                    ), mock.patch.object(
                        stream_lease.time, "sleep", sleep
                    ), contextlib.redirect_stdout(
                        stdout
                    ), contextlib.redirect_stderr(
                        stderr
                    ):
                        code = stream_lease.main(
                            [
                                "acquire",
                                "--repo",
                                "o/fah-verify",
                                "--wait-seconds",
                                "100",
                                "--wait-initial",
                                str(pause),
                                "--wait-max",
                                str(pause),
                            ]
                        )
                    with open(output_path, encoding="utf-8") as fh:
                        output = fh.read()
                self.assertEqual(code, 0)
                self.assertEqual(sleeps, [pause])
                self.assertIn(
                    f"waited_seconds={report}", stdout.getvalue()
                )
                self.assertIn(f"waited_seconds={integer}\n", output)

    def test_cli_force_unknown_stream_is_clean_error(self) -> None:
        import contextlib
        import io
        import os
        from unittest import mock

        gh = FakeLeaseGH()
        stderr = io.StringIO()
        with mock.patch.dict(
            os.environ, {"GH_TOKEN": "token"}, clear=False
        ), mock.patch.object(
            stream_lease, "LeaseGitHub", lambda token: gh
        ), contextlib.redirect_stderr(stderr):
            code = stream_lease.main(
                ["acquire", "--repo", "o/fah-verify", "--force-stream", "99"]
            )
        self.assertEqual(code, 2)
        self.assertIn("unknown review stream 99", stderr.getvalue())
        self.assertEqual(gh.created, [])


class WriteOutputValidationTest(unittest.TestCase):
    """F7: _write_output валидирует имя/значение GITHUB_OUTPUT.

    Прежнее поведение без проверки: `name` с переводом строки или мусорным
    символом дописывал бы в GITHUB_OUTPUT произвольные пары key=value
    (подделка output'ов шага). Тот же контракт, что verify.py
    (_OUTPUT_NAME_RE + отказ на \n/\r).
    """

    def write(self, name: str, value: str) -> tuple[str, str]:
        import contextlib
        import io
        import os
        import tempfile
        from unittest import mock

        stderr = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp:
            output_path = os.path.join(tmp, "github_output")
            Path(output_path).write_text("")
            with mock.patch.dict(
                os.environ, {"GITHUB_OUTPUT": output_path}, clear=False
            ), contextlib.redirect_stderr(stderr):
                stream_lease._write_output(name, value)
            with open(output_path, encoding="utf-8") as fh:
                return fh.read(), stderr.getvalue()

    def test_valid_name_and_value_are_written(self) -> None:
        output, err = self.write("waited_seconds", "13")
        self.assertEqual(output, "waited_seconds=13\n")
        self.assertEqual(err, "")

    def test_name_with_newline_is_refused(self) -> None:
        output, err = self.write("stream\ninjected=1", "x")
        self.assertEqual(output, "")
        self.assertIn("refusing unsafe GITHUB_OUTPUT", err)

    def test_name_with_bad_character_is_refused(self) -> None:
        # `-` разрешён (канон verify.py), остальные мусорные символы — нет.
        output, err = self.write("stream-x", "x")
        self.assertEqual(output, "stream-x=x\n")
        for name in ("stream x", "1stream", "stream;id"):
            with self.subTest(name=name):
                output, err = self.write(name, "x")
                self.assertEqual(output, "")
                self.assertIn("refusing unsafe GITHUB_OUTPUT", err)

    def test_value_with_newline_is_refused(self) -> None:
        for value in ("13\ninjected=1", "13\r\ninjected=1"):
            with self.subTest(value=value):
                output, err = self.write("waited_seconds", value)
                self.assertEqual(output, "")
                self.assertIn("refusing unsafe GITHUB_OUTPUT", err)


if __name__ == "__main__":
    unittest.main()
