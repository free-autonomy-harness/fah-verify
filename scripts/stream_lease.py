#!/usr/bin/env python3
"""Резервирование потока ревью lease-check-run'ом (схема владельца 2026-12-17).

Атомарно-достаточный захват свободного потока meta-review:

1. список активных lease'ов на закреплённом anchor-коммите fah-verify
   (см. ``review_streams.STREAM_ANCHOR``): все страницы листинга
   (``filter=all``, ``per_page``+``page``), мусорный payload lease'а —
   явный ``LeasePayloadError``, а не тихий «свободный» поток;
2. выбор lowest free по фактическим занятым id; исчерпание всех потоков —
   явная ``StreamCapacityError`` (fail-closed, канон UVA-12), без
   shared-потоков;
3. TOCTOU-перечитка lease'ов непосредственно перед claim'ом: поток,
   занятый между листингом и созданием, не забирается по устаревшему списку;
4. создание своей lease (check run ``meta-review-stream-lease``,
   status=in_progress, ``output.title`` = ``stream=<N>``);
5. тай-брейк гонки по id check run: побеждает меньший id; проигравший
   завершает свою lease и повторяет захват (bounded ``LEASE_MAX_ATTEMPTS``).

CLI:

- ``acquire`` — захватить поток, напечатать/записать
  ``stream=``/``lease_id=``/``stream_source=``/``busy_stream_ids=``/``
  fallback_streams=``/``waited_seconds=`` (в отчёте точное дробное
  значение, в GITHUB_OUTPUT — целые секунды вверх для бюджета workflow);
  исчерпание/гонка — exit 2 с точной причиной. ``--wait-seconds``
  (default 0) включает bounded
  ожидание свободного потока с экспоненциальным backoff
  (``--wait-initial``/``--wait-max``): все потоки заняты — ждём, пока
  lease не освободится или бюджет не исчерпается, затем прежний
  fail-closed exit 2. Чужой lease при ожидании не перехватывается.
  ``--force-stream N`` (ручной workflow_dispatch) делает поток N
  авторитетным: занят/неизвестен/ключ исчерпан — явная ошибка без
  подмены другим потоком; без флага payload остаётся предпочтением;
- ``release`` — завершить свою lease (status=completed, conclusion
  neutral); сбой release не фатален (lease стареет по TTL).

Токен: GITHUB_TOKEN репозитория fah-verify (checks: write), чужие репо и
App-токены не используются.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Mapping, Sequence

sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parent))

import review_streams  # noqa: E402
from review_streams import (  # noqa: E402
    LEASE_ANCHOR_SHA,
    LEASE_CHECK_NAME,
    LEASE_MAX_ATTEMPTS,
    LEASE_PER_PAGE,
    LEASE_TTL_SECONDS,
    LeasePayloadError,
    StreamCapacityError,
    StreamConfigError,
    busy_key_counts,
    busy_stream_ids,
    parse_leases,
    parse_stream_ids,
    select_review_stream,
)

USER_AGENT = "harness-stream-lease/1.0"
API_TIMEOUT = 30
# P4: bounded чтение ответа/ошибки GitHub API (без unbounded read()).
MAX_RESPONSE_BYTES = 4 * 1024 * 1024  # 4 MiB на успешный JSON-ответ
MAX_ERROR_BYTES = 64 * 1024  # 64 KiB на тело HTTP-ошибки
# Fail-closed граница пагинации: бесконечный листинг не маскируется
# частичным списком (потерянная страница = ложный «свободный» поток).
_LEASE_MAX_PAGES = 100

# Bounded ожидание свободного потока. Default 0 — прежняя семантика:
# исчерпание потоков сразу fail-closed (канон UVA-12). Workflow передаёт
# бюджет ~10 минут, чтобы батч не терял прогоны, пока все потоки заняты
# lease'ами (в т.ч. умерших прогонов: TTL держит поток до
# LEASE_TTL_SECONDS). Ожидание не перехватывает чужой lease силой: оно
# только повторяет листинг и выбор, а после исчерпания бюджета
# пробрасывает прежнюю capacity-ошибку.
WAIT_BUDGET_SECONDS = 0.0
WAIT_INITIAL_SECONDS = 15.0
WAIT_MAX_SECONDS = 120.0


def _declared_content_length(stream: Any) -> int | None:
    headers = getattr(stream, "headers", None)
    if headers is None:
        return None
    try:
        raw = headers.get("Content-Length")
    except AttributeError:
        return None
    if raw is None:
        return None
    try:
        declared = int(str(raw).strip())
    except (TypeError, ValueError):
        return None
    return declared if declared >= 0 else None


def _read_limited(stream: Any, limit: int, *, what: str) -> bytes:
    """Прочитать поток не более limit байт; превышение — fail-closed.

    Content-Length проверяется до чтения, фактическое чтение ограничено
    ``limit + 1`` байтом, чтобы обнаружить превышение без unbounded read().
    Нормальный ответ возвращается байт-в-байт без изменений.
    """
    declared = _declared_content_length(stream)
    if declared is not None and declared > limit:
        raise StreamConfigError(
            f"{what} exceeds cap: Content-Length {declared} > {limit} bytes"
        )
    data = stream.read(limit + 1)
    if not data:
        return b""
    if len(data) > limit:
        raise StreamConfigError(f"{what} exceeds cap: > {limit} bytes")
    return data


def _read_error_body(exc: Any, limit: int) -> tuple[str, bool]:
    """Прочитать тело HTTP-ошибки не более limit байт; лишнее — обрезка."""
    try:
        data = exc.read(limit + 1)
    except Exception:
        return "", False
    if not data:
        return "", False
    truncated = len(data) > limit
    if truncated:
        data = data[:limit]
    return data.decode("utf-8", "replace"), truncated


class LeaseGitHub:
    """Минимальный REST-клиент для lease-операций (только stdlib)."""

    def __init__(self, token: str) -> None:
        self.token = (token or "").strip()

    def _request(
        self, method: str, path: str, data: Any = None
    ) -> Any:
        if not self.token:
            raise StreamConfigError("GH_TOKEN is required for stream lease")
        if not isinstance(path, str):
            raise StreamConfigError(
                f"invalid GitHub API URL {path!r}: expected a string"
            )
        if path.startswith("https://api.github.com/"):
            url = path
        elif path.startswith("/") and not path.startswith("//"):
            url = "https://api.github.com" + path
        else:
            raise StreamConfigError(
                f"invalid GitHub API URL {path!r}: expected relative '/...' "
                f"or 'https://api.github.com/...'"
            )
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": USER_AGENT,
            "Authorization": f"Bearer {self.token}",
        }
        body = None
        if data is not None:
            body = json.dumps(data).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=API_TIMEOUT) as resp:
                payload = _read_limited(
                    resp, MAX_RESPONSE_BYTES, what=f"GitHub API response for {path}"
                )
        except urllib.error.HTTPError as exc:
            error_body, error_truncated = _read_error_body(exc, MAX_ERROR_BYTES)
            suffix = " [truncated]" if error_truncated else ""
            raise StreamConfigError(
                f"GitHub API {exc.code} for {path}: "
                f"{error_body[:200]}{suffix}"
            ) from exc
        except urllib.error.URLError as exc:
            raise StreamConfigError(
                f"network error for {path}: {exc.reason}"
            ) from exc
        if not payload:
            return None
        try:
            return json.loads(payload)
        except (ValueError, RecursionError) as exc:
            # ValueError покрывает JSONDecodeError и превышение int-лимита
            # (огромное число в теле), RecursionError — сверхглубокая
            # вложенность: любой из них не должен ронять CLI трейсбеком.
            raise StreamConfigError(
                f"invalid JSON from {path}: {type(exc).__name__}"
            ) from exc

    def list_leases(self, repo: str) -> list[Any]:
        """Активные lease-check-runs на anchor-коммите (queued + in_progress).

        ``filter=all`` обязателен: дефолт check-runs API (``filter=latest``)
        вернул бы только последний check run на каждое имя и спрятал
        одновременные lease'ы других потоков.

        Пагинация обязательна: читаются ВСЕ страницы (``per_page=100``,
        цикл до неполной страницы), а не только первая. Активная lease на
        второй странице иначе потерялась бы, и поток выглядел бы свободным.
        Non-object ответ и non-list ``check_runs`` не маскируются:
        ``StreamConfigError``/``LeasePayloadError``.
        """
        runs: list[Any] = []
        for status in ("in_progress", "queued"):
            page = 1
            while True:
                if page > _LEASE_MAX_PAGES:
                    raise StreamConfigError(
                        f"check-runs pagination did not terminate for "
                        f"{LEASE_CHECK_NAME} (>{_LEASE_MAX_PAGES} pages)"
                    )
                data = self._request(
                    "GET",
                    f"/repos/{repo}/commits/{LEASE_ANCHOR_SHA}/check-runs"
                    f"?check_name={LEASE_CHECK_NAME}&status={status}"
                    f"&filter=all&per_page={LEASE_PER_PAGE}&page={page}",
                )
                if not isinstance(data, dict):
                    raise StreamConfigError(
                        f"unexpected check-runs payload for {LEASE_CHECK_NAME}"
                    )
                page_runs = data.get("check_runs")
                if not isinstance(page_runs, list):
                    raise LeasePayloadError(
                        f"check-runs payload has non-list check_runs: "
                        f"{page_runs!r}"
                    )
                runs.extend(page_runs)
                if len(page_runs) < LEASE_PER_PAGE:
                    break
                page += 1
        return runs

    def create_lease(
        self,
        repo: str,
        *,
        stream: int,
        key_env: str = "",
        run_id: str,
        run_attempt: str,
    ) -> int:
        title = f"stream={stream}"
        if key_env:
            # Только ИМЯ ключа: значение сюда не попадает никогда.
            title += f" key_env={key_env}"
        data = self._request(
            "POST",
            f"/repos/{repo}/check-runs",
            {
                "name": LEASE_CHECK_NAME,
                "head_sha": LEASE_ANCHOR_SHA,
                "status": "in_progress",
                "external_id": str(run_id),
                "output": {
                    "title": title,
                    "summary": (
                        f"review run {run_id} attempt {run_attempt} "
                        f"holds stream {stream}"
                    ),
                },
            },
        )
        if not isinstance(data, dict):
            raise StreamConfigError("lease check run was not created")
        lease_id = data.get("id")
        if isinstance(lease_id, bool) or not isinstance(lease_id, int) or lease_id <= 0:
            raise StreamConfigError("lease check run has no numeric id")
        return lease_id

    def complete_lease(self, repo: str, lease_id: int) -> None:
        self._request(
            "PATCH",
            f"/repos/{repo}/check-runs/{lease_id}",
            {"status": "completed", "conclusion": "neutral"},
        )


def _select_from_leases(
    leases: list[dict[str, Any]],
    *,
    payload_stream: int | str | None,
    streams: Sequence[review_streams.ReviewStream] | None,
    key_limits: Mapping[str, int] | None,
    identity: Mapping[str, str] | None,
    force_stream: int | str | None = None,
) -> dict[str, Any]:
    """Выбор потока по lease-списку (одна точка для select и TOCTOU-перечитки)."""
    return select_review_stream(
        payload_stream=payload_stream,
        busy_stream_ids=busy_stream_ids(leases),
        streams=streams,
        key_limits=key_limits,
        busy_key_counts=(
            busy_key_counts(leases, streams, identity=identity)
            if key_limits is not None
            else None
        ),
        identity=identity,
        force_stream=force_stream,
    )


def _lease_canonical_key(
    lease: Mapping[str, Any],
    *,
    by_stream_id: Mapping[int, review_streams.ReviewStream],
    identity: Mapping[str, str] | None,
) -> str | None:
    """Каноническое имя ключа для lease (по key_env или схеме потока)."""
    name = str(lease.get("key_env") or "")
    if not name:
        sid = lease.get("stream")
        stream = by_stream_id.get(sid) if isinstance(sid, int) else None
        if stream is None:
            return None
        name = review_streams.stream_key_env(stream)
    return str(identity.get(name) or name) if identity is not None else name


def resolve_lease_race(
    *,
    my_lease_id: int,
    my_stream: int,
    leases: Any,
    my_key_env: str = "",
    streams: Sequence[review_streams.ReviewStream] | None = None,
    key_limits: Mapping[str, int] | None = None,
    identity: Mapping[str, str] | None = None,
) -> bool:
    """Детерминированный тай-брейк гонки lease: побеждает меньший id.

    Помимо гонки на том же потоке (``review_streams.resolve_lease_race``),
    при заданных ``key_limits``/``identity`` учитывает конкуренцию за тот же
    канонический ключ (включая alias-имена через ``identity``) на разных
    потоках: если среди активных lease с тем же ключом уже есть не меньше
    ``key_limits[canonical_key]`` заявок с меньшим ``lease_id``, текущая
    lease проигрывает гонку.
    """
    lease_list = list(leases)
    if not review_streams.resolve_lease_race(
        my_lease_id=my_lease_id,
        my_stream=my_stream,
        leases=lease_list,
    ):
        return False
    if key_limits is None:
        return True

    ordered = review_streams.validate_streams(
        streams if streams is not None else review_streams.load_streams()
    )
    by_id = {stream.stream_id: stream for stream in ordered}
    raw_my_key = str(my_key_env or "")
    if not raw_my_key:
        my_stream_obj = by_id.get(my_stream)
        if my_stream_obj is not None:
            raw_my_key = review_streams.stream_key_env(my_stream_obj)
    if not raw_my_key:
        return True
    my_canonical = (
        str(identity.get(raw_my_key) or raw_my_key)
        if identity is not None
        else raw_my_key
    )
    limit = key_limits.get(my_canonical)
    if limit is None:
        return True
    if limit <= 0:
        return False

    older_same_key = 0
    for lease in lease_list:
        if not isinstance(lease, dict):
            continue
        other_id = lease.get("lease_id")
        if isinstance(other_id, bool) or not isinstance(other_id, int):
            continue
        if other_id == my_lease_id or other_id > my_lease_id:
            continue
        other_canonical = _lease_canonical_key(
            lease, by_stream_id=by_id, identity=identity
        )
        if other_canonical == my_canonical:
            older_same_key += 1
            if older_same_key >= limit:
                return False
    return True


def _lease_state(
    leases: list[dict[str, Any]],
    *,
    streams: Sequence[review_streams.ReviewStream] | None,
    key_limits: Mapping[str, int] | None,
    identity: Mapping[str, str] | None,
) -> tuple[set[int], dict[str, int] | None]:
    """Сравнимое состояние занятости: потоки + (при лимитах) счётчики ключей."""
    return (
        busy_stream_ids(leases),
        busy_key_counts(leases, streams, identity=identity)
        if key_limits is not None
        else None,
    )


def _acquire_once(
    gh: LeaseGitHub,
    repo: str,
    *,
    payload_stream: int | str | None,
    run_id: str,
    run_attempt: str,
    now: Any = time.time,
    attempts: int = LEASE_MAX_ATTEMPTS,
    streams: Sequence[review_streams.ReviewStream] | None = None,
    key_limits: Mapping[str, int] | None = None,
    identity: Mapping[str, str] | None = None,
    force_stream: int | str | None = None,
) -> dict[str, Any]:
    """Одна серия попыток захвата (без ожидания capacity).

    Гонка разрешается детерминированно (меньший id lease побеждает);
    исчерпание попыток/потоков — StreamCapacityError (fail-closed).

    ``key_limits`` (декларативные лимиты задач на ключ) включает
    мульти-ключевую ёмкость: занятость ключей считается по активным
    lease'ам, поток с исчерпанным ключом пропускается, чужой ключ не
    подменяется. ``identity`` (см. review_streams.key_identity_map)
    схлопывает alias-имена одного ключа, чтобы лимит не удваивался.
    ``None`` (default) — прежняя lease только по потокам.

    ``force_stream`` (ручной workflow_dispatch с явным inputs.stream)
    делает поток авторитетным: занимается именно он, если свободен; занят/
    неизвестен/ключ исчерпан — явная fail-closed ошибка без подмены другим
    потоком. ``None`` (default) сохраняет прежнюю семантику payload-
    предпочтения (lowest free).

    TOCTOU между листингом и claim'ом закрывается перечиткой lease'ов
    непосредственно перед созданием своей lease: если поток заняли,
    берётся следующий свободный по свежему списку (или явная capacity-
    ошибка). Остаточная гонка между перечиткой и create разрешается
    тай-брейком по id: два держателя одного потока невозможны.

    Сбой листинга/разбора lease'ов сразу после создания своей lease
    освобождает её best-effort: поток не простаивает до TTL, а исходная
    ошибка пробрасывается (release-ошибка её не маскирует).
    """
    last_error: StreamConfigError | None = None
    for attempt in range(1, max(1, attempts) + 1):
        try:
            leases = parse_leases(
                gh.list_leases(repo), now_ts=float(now()), ttl_seconds=LEASE_TTL_SECONDS
            )
            selection = _select_from_leases(
                leases,
                payload_stream=payload_stream,
                streams=streams,
                key_limits=key_limits,
                identity=identity,
                force_stream=force_stream,
            )
            # TOCTOU: непосредственно перед claim'ом перечитать все lease'ы.
            # Поток могли занять между первым листингом и create; тогда
            # выбор пересчитывается по свежему списку, а не по устаревшему.
            fresh = parse_leases(
                gh.list_leases(repo), now_ts=float(now()), ttl_seconds=LEASE_TTL_SECONDS
            )
            if _lease_state(
                fresh, streams=streams, key_limits=key_limits, identity=identity
            ) != _lease_state(
                leases, streams=streams, key_limits=key_limits, identity=identity
            ):
                selection = _select_from_leases(
                    fresh,
                    payload_stream=payload_stream,
                    streams=streams,
                    key_limits=key_limits,
                    identity=identity,
                    force_stream=force_stream,
                )
        except StreamCapacityError:
            # Канон UVA-12: все потоки заняты — явная fail-closed ошибка,
            # без shared и без ожидания внутри ревьюера.
            raise
        except LeasePayloadError:
            # Мусорный payload lease'ов не ретраится и не уводит в fallback:
            # явный отказ с причиной (verdict unavailable на уровне ревью).
            raise
        except StreamConfigError as exc:
            # Ошибка API/конфига на стороне lease-списка: ретраим в границах
            # attempts (транзиентный шум), затем fail-closed.
            last_error = exc
            continue
        lease_id = gh.create_lease(
            repo,
            stream=selection["stream"],
            key_env=str(selection.get("key_env") or ""),
            run_id=run_id,
            run_attempt=run_attempt,
        )
        try:
            leases_after = parse_leases(
                gh.list_leases(repo), now_ts=float(now()), ttl_seconds=LEASE_TTL_SECONDS
            )
        except StreamConfigError:
            # Листинг после create сломался: best-effort освобождаем свою
            # lease, иначе поток простаивал бы до TTL. Ошибка release не
            # маскирует исходную ошибку листинга.
            try:
                gh.complete_lease(repo, lease_id)
            except StreamConfigError as release_exc:
                print(
                    f"stream_lease: release of lease {lease_id} failed: "
                    f"{release_exc}",
                    file=sys.stderr,
                )
            raise
        if resolve_lease_race(
            my_lease_id=lease_id,
            my_stream=selection["stream"],
            leases=leases_after,
            my_key_env=str(selection.get("key_env") or ""),
            streams=streams,
            key_limits=key_limits,
            identity=identity,
        ):
            selection["lease_id"] = lease_id
            selection["lease_attempt"] = attempt
            return selection
        # Гонка проиграна: на потоке чужая lease с меньшим id. Освобождаем
        # свою заявку и повторяем по свежему списку; под force_stream повтор
        # снова требует тот же поток и упадёт явно, если он занят.
        gh.complete_lease(repo, lease_id)
        payload_stream = None
        last_error = StreamConfigError(
            f"lease race lost on stream {selection['stream']} "
            f"(lease {lease_id}); retrying with next free stream"
        )
    raise last_error or StreamCapacityError(
        "stream lease could not be acquired: race unresolved"
    )


def _wait_number(name: str, value: Any, *, minimum: float) -> float:
    """Валидировать длительность ожидания: finite float >= minimum.

    ``nan``/``inf``/``bool``/строка-мусор отклоняются явной
    StreamConfigError: иначе цикл ожидания мог бы не завершиться.
    """
    if isinstance(value, bool):
        raise StreamConfigError(f"invalid {name} {value!r}: expected a number")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise StreamConfigError(
            f"invalid {name} {value!r}: expected a number"
        ) from exc
    if not math.isfinite(number) or number < minimum:
        raise StreamConfigError(
            f"invalid {name} {value!r}: expected a finite number >= {minimum:g}"
        )
    return number


def acquire(
    gh: LeaseGitHub,
    repo: str,
    *,
    payload_stream: int | str | None,
    run_id: str,
    run_attempt: str,
    now: Any = time.time,
    attempts: int = LEASE_MAX_ATTEMPTS,
    streams: Sequence[review_streams.ReviewStream] | None = None,
    key_limits: Mapping[str, int] | None = None,
    identity: Mapping[str, str] | None = None,
    force_stream: int | str | None = None,
    wait_seconds: float = WAIT_BUDGET_SECONDS,
    wait_initial: float = WAIT_INITIAL_SECONDS,
    wait_max: float = WAIT_MAX_SECONDS,
    sleep: Callable[[float], None] | None = None,
) -> dict[str, Any]:
    """Захватить поток с bounded ожиданием capacity; вернуть выбор с lease_id.

    ``wait_seconds`` (default 0) — суммарный бюджет ожидания, когда все
    потоки заняты: после каждой неудачной серии ждём с экспоненциальным
    backoff (``wait_initial``, ×2, cap ``wait_max``) и повторяем. По
    исчерпании бюджета пробрасывается ПОСЛЕДНЯЯ StreamCapacityError без
    изменений (прежний fail-closed exit 2); чужой lease не перехватывается
    и не завершается. Остальные ошибки (payload/конфиг) не ретраятся.

    ``sleep`` инъектируется тестами (fake clock); default — time.sleep.
    В результат добавляется ``waited_seconds`` (фактически проспано).
    """
    wait_seconds = _wait_number("wait_seconds", wait_seconds, minimum=0.0)
    wait_initial = _wait_number("wait_initial", wait_initial, minimum=0.0)
    wait_max = _wait_number("wait_max", wait_max, minimum=0.0)
    if wait_seconds > 0:
        if wait_initial <= 0:
            raise StreamConfigError(
                "invalid wait_initial: must be > 0 when wait_seconds is set"
            )
        if wait_max < wait_initial:
            raise StreamConfigError(
                "invalid wait_max: must be >= wait_initial"
            )
    sleeper = sleep or time.sleep
    waited = 0.0
    delay = wait_initial
    while True:
        try:
            selection = _acquire_once(
                gh,
                repo,
                payload_stream=payload_stream,
                run_id=run_id,
                run_attempt=run_attempt,
                now=now,
                attempts=attempts,
                streams=streams,
                key_limits=key_limits,
                identity=identity,
                force_stream=force_stream,
            )
        except StreamCapacityError as exc:
            remaining = wait_seconds - waited
            if remaining <= 0 or delay <= 0:
                # Бюджет исчерпан: прежняя capacity-ошибка и fail-closed.
                raise
            pause = min(delay, remaining)
            print(
                f"stream_lease: {exc}; retry in {pause:.0f}s "
                f"(waited {waited:.0f}/{wait_seconds:.0f}s)",
                file=sys.stderr,
            )
            sleeper(pause)
            waited += pause
            delay = min(delay * 2, wait_max)
            continue
        selection["waited_seconds"] = waited
        return selection


# Тот же контракт, что verify.py::_write_output (аудит F7): имя — по regex,
# значение — без переводов строк, иначе длина/содержимое output'а подделывается.
_OUTPUT_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]*$")


def _write_output(name: str, value: str) -> None:
    output_path = os.environ.get("GITHUB_OUTPUT")
    if not output_path:
        return
    text = str(value)
    if not _OUTPUT_NAME_RE.fullmatch(name) or "\n" in text or "\r" in text:
        print(
            f"stream_lease: refusing unsafe GITHUB_OUTPUT {name}={text!r}",
            file=sys.stderr,
        )
        return
    try:
        with open(output_path, "a", encoding="utf-8") as fh:
            fh.write(f"{name}={text}\n")
    except OSError as exc:
        print(f"stream_lease: cannot write GITHUB_OUTPUT: {exc}", file=sys.stderr)


def _waited_seconds_forms(value: Any) -> tuple[str, str]:
    """Две формы фактического ожидания: точная для отчёта, целая для workflow.

    ``acquire`` копит ``waited_seconds`` как float: паузы backoff бывают
    дробными, и прежний ``int()`` молча усекал короткое ожидание (0.4 -> 0).
    Отчёт печатает точное значение (до миллисекунд, без хвостовых нулей), а
    GITHUB_OUTPUT остаётся целым для арифметики бюджета шага «Fit review
    budget to lease wait»: округление ВВЕРХ, чтобы ненулевое ожидание не
    исчезало и бюджет не завышался.
    """
    try:
        waited = float(value or 0)
    except (TypeError, ValueError):
        waited = 0.0
    if not math.isfinite(waited) or waited < 0:
        waited = 0.0
    report = f"{waited:.3f}".rstrip("0").rstrip(".") or "0"
    return report, str(math.ceil(waited))


def _cmd_acquire(args: argparse.Namespace) -> int:
    token = os.environ.get("GH_TOKEN", "").strip()
    gh = LeaseGitHub(token)
    payload_stream: int | str | None = args.payload_stream or None
    if payload_stream is not None:
        parsed = parse_stream_ids(str(payload_stream))
        if parsed is not None and len(parsed) == 1:
            payload_stream = parsed[0]
    config: dict[str, Any] = {}
    streams = None
    key_limits = None
    identity = None
    if args.enforce_capacity:
        config = review_streams.load_config(args.config or None)
        # Тот же приоритет, что и без флага: REVIEW_STREAMS (JSON) —
        # явный override, иначе review.streams из fah.config.yml.
        streams = review_streams.parse_streams(
            os.environ.get("REVIEW_STREAMS"), config=config
        )
        # Alias-имена одного ключа (одно ЗНАЧЕНИЕ под разными именами)
        # схлопываются по identity, иначе лимит ключа учитывался бы 2×.
        identity = review_streams.key_identity_map(
            os.environ, [review_streams.stream_key_env(s) for s in streams]
        )
        key_limits = review_streams.stream_key_limits(
            streams, config, identity=identity
        )
    selection = acquire(
        gh,
        args.repo,
        payload_stream=payload_stream,
        run_id=str(args.run_id or ""),
        run_attempt=str(args.run_attempt or ""),
        streams=streams,
        key_limits=key_limits,
        identity=identity,
        # Ручной workflow_dispatch с явным inputs.stream: поток
        # авторитетен. Пусто (dispatch/merger) -- прежнее предпочтение.
        force_stream=args.force_stream or None,
        wait_seconds=args.wait_seconds,
        wait_initial=args.wait_initial,
        wait_max=args.wait_max,
    )
    waited_report, waited_integer = _waited_seconds_forms(
        selection.get("waited_seconds")
    )
    lines = {
        "stream": str(selection["stream"]),
        "lease_id": str(selection["lease_id"]),
        "stream_source": str(selection["stream_source"]),
        "key_env": str(selection.get("key_env") or ""),
        "busy_stream_ids": ",".join(
            str(sid) for sid in selection["busy_stream_ids"]
        ),
        "fallback_streams": str(selection["fallback_streams"]),
        "lease_attempt": str(selection["lease_attempt"]),
        "waited_seconds": waited_report,
    }
    # Workflow читает waited_seconds как целое (арифметика бюджета):
    # отчёт выше сохраняет дробь, output округляет вверх.
    outputs = {**lines, "waited_seconds": waited_integer}
    for key, value in lines.items():
        print(f"{key}={value}")
        _write_output(key, outputs[key])
    return 0


def _cmd_release(args: argparse.Namespace) -> int:
    token = os.environ.get("GH_TOKEN", "").strip()
    gh = LeaseGitHub(token)
    try:
        lease_id = int(args.lease_id)
    except (TypeError, ValueError):
        # Не число или число длиннее int()-предела: явная ошибка CLI.
        print(
            "stream_lease: --lease-id must be an integer",
            file=sys.stderr,
        )
        return 2
    try:
        gh.complete_lease(args.repo, lease_id)
    except StreamConfigError as exc:
        # Сбой release не фатален: lease стареет по TTL (fail-safe).
        print(f"stream_lease: release failed (lease ages out by TTL): {exc}", file=sys.stderr)
        return 0
    print(f"released={lease_id}")
    _write_output("released", str(lease_id))
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    parser = argparse.ArgumentParser(
        prog="stream_lease.py",
        description="Резервирование потока meta-review lease-check-run'ом",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_acquire = sub.add_parser("acquire", help="захватить свободный поток")
    p_acquire.add_argument("--repo", required=True, help="owner/name fah-verify")
    p_acquire.add_argument(
        "--payload-stream",
        default="",
        help="поток от dispatcher'а (предпочтение; lowest free всё равно приоритетен)",
    )
    p_acquire.add_argument(
        "--force-stream",
        default="",
        help=(
            "явный поток ручного workflow_dispatch: занимается именно он, "
            "занят/неизвестен -- fail-closed без подмены другим потоком"
        ),
    )
    p_acquire.add_argument("--run-id", default="", help="github.run_id для audit")
    p_acquire.add_argument("--run-attempt", default="", help="github.run_attempt")
    p_acquire.add_argument(
        "--wait-seconds",
        type=float,
        default=WAIT_BUDGET_SECONDS,
        help=(
            "суммарный бюджет ожидания свободного потока при capacity "
            "(default 0: сразу fail-closed)"
        ),
    )
    p_acquire.add_argument(
        "--wait-initial",
        type=float,
        default=WAIT_INITIAL_SECONDS,
        help="первая пауза backoff в секундах (default 15, далее ×2)",
    )
    p_acquire.add_argument(
        "--wait-max",
        type=float,
        default=WAIT_MAX_SECONDS,
        help="максимальная пауза backoff в секундах (default 120)",
    )
    p_acquire.add_argument(
        "--enforce-capacity",
        action="store_true",
        help=(
            "учитывать декларативные лимиты задач на ключ "
            "(providers.<provider>.limit в fah.config.yml, "
            "env-override HARNESS_KEY_LIMIT_<PROVIDER>)"
        ),
    )
    p_acquire.add_argument(
        "--config",
        default="",
        help="путь к fah.config.yml (default: корень репозитория)",
    )
    p_acquire.set_defaults(func=_cmd_acquire)

    p_release = sub.add_parser("release", help="завершить свою lease")
    p_release.add_argument("--repo", required=True, help="owner/name fah-verify")
    p_release.add_argument("--lease-id", required=True, help="id lease check run")
    p_release.set_defaults(func=_cmd_release)

    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except StreamCapacityError as exc:
        # Явная capacity-ошибка: все потоки заняты (канон UVA-12).
        # Подсказка про TTL: lease умершего прогона держит поток до
        # LEASE_TTL_SECONDS, пока GitHub не завершит check run.
        print(
            f"stream_lease: capacity exhausted: {exc}; "
            f"a dead run's lease holds its stream up to "
            f"{LEASE_TTL_SECONDS}s TTL",
            file=sys.stderr,
        )
        return 2
    except StreamConfigError as exc:
        print(f"stream_lease: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
