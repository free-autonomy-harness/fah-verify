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
  fallback_streams=``; исчерпание/гонка — exit 2 с точной причиной.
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
import os
import sys
import time
import urllib.error
import urllib.request
from typing import Any, Mapping, Sequence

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
    resolve_lease_race,
    select_review_stream,
)

USER_AGENT = "harness-stream-lease/1.0"
API_TIMEOUT = 30
# Fail-closed граница пагинации: бесконечный листинг не маскируется
# частичным списком (потерянная страница = ложный «свободный» поток).
_LEASE_MAX_PAGES = 100


class LeaseGitHub:
    """Минимальный REST-клиент для lease-операций (только stdlib)."""

    def __init__(self, token: str) -> None:
        self.token = (token or "").strip()

    def _request(
        self, method: str, path: str, data: Any = None
    ) -> Any:
        if not self.token:
            raise StreamConfigError("GH_TOKEN is required for stream lease")
        url = path if path.startswith("http") else "https://api.github.com" + path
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
                payload = resp.read()
        except urllib.error.HTTPError as exc:
            raise StreamConfigError(
                f"GitHub API {exc.code} for {path}: "
                f"{exc.read().decode('utf-8', 'replace')[:200]}"
            ) from exc
        except urllib.error.URLError as exc:
            raise StreamConfigError(
                f"network error for {path}: {exc.reason}"
            ) from exc
        if not payload:
            return None
        try:
            return json.loads(payload)
        except json.JSONDecodeError as exc:
            raise StreamConfigError(f"invalid JSON from {path}: {exc}") from exc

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
) -> dict[str, Any]:
    """Захватить свободный поток; возвращает выбор с lease_id.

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


def _write_output(name: str, value: str) -> None:
    output_path = os.environ.get("GITHUB_OUTPUT")
    if not output_path:
        return
    try:
        with open(output_path, "a", encoding="utf-8") as fh:
            fh.write(f"{name}={value}\n")
    except OSError as exc:
        print(f"stream_lease: cannot write GITHUB_OUTPUT: {exc}", file=sys.stderr)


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
    }
    for key, value in lines.items():
        print(f"{key}={value}")
        _write_output(key, value)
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
        print(f"stream_lease: capacity exhausted: {exc}", file=sys.stderr)
        return 2
    except StreamConfigError as exc:
        print(f"stream_lease: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
