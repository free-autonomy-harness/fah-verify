#!/usr/bin/env python3
"""Резервирование потока ревью lease-check-run'ом (схема владельца 2026-12-17).

Атомарно-достаточный захват свободного потока meta-review:

1. список активных lease'ов на закреплённом anchor-коммите fah-verify
   (см. ``review_streams.LEASE_*``);
2. выбор lowest free по фактическим занятым id; исчерпание всех потоков —
   явная ``StreamCapacityError`` (fail-closed, канон UVA-12), без
   shared-потоков;
3. создание своей lease (check run ``meta-review-stream-lease``,
   status=in_progress, ``output.title`` = ``stream=<N>``);
4. тай-брейк гонки по id check run: побеждает меньший id; проигравший
   завершает свою lease и повторяет захват (bounded ``LEASE_MAX_ATTEMPTS``).

CLI:

- ``acquire`` — захватить поток, напечатать/записать
  ``stream=``/``lease_id=``/``stream_source=``/``busy_stream_ids=``/``
  fallback_streams=``; исчерпание/гонка — exit 2 с точной причиной;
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
from typing import Any

sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parent))

import review_streams  # noqa: E402
from review_streams import (  # noqa: E402
    LEASE_ANCHOR_SHA,
    LEASE_CHECK_NAME,
    LEASE_MAX_ATTEMPTS,
    LEASE_TTL_SECONDS,
    StreamCapacityError,
    StreamConfigError,
    busy_stream_ids,
    parse_leases,
    parse_stream_ids,
    resolve_lease_race,
    select_review_stream,
)

USER_AGENT = "harness-stream-lease/1.0"
API_TIMEOUT = 30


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
        """
        runs: list[Any] = []
        for status in ("in_progress", "queued"):
            data = self._request(
                "GET",
                f"/repos/{repo}/commits/{LEASE_ANCHOR_SHA}/check-runs"
                f"?check_name={LEASE_CHECK_NAME}&status={status}"
                f"&filter=all&per_page=100",
            )
            if not isinstance(data, dict):
                raise StreamConfigError(
                    f"unexpected check-runs payload for {LEASE_CHECK_NAME}"
                )
            runs.extend(item for item in (data.get("check_runs") or []) )
        return runs

    def create_lease(
        self, repo: str, *, stream: int, run_id: str, run_attempt: str
    ) -> int:
        data = self._request(
            "POST",
            f"/repos/{repo}/check-runs",
            {
                "name": LEASE_CHECK_NAME,
                "head_sha": LEASE_ANCHOR_SHA,
                "status": "in_progress",
                "external_id": str(run_id),
                "output": {
                    "title": f"stream={stream}",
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


def acquire(
    gh: LeaseGitHub,
    repo: str,
    *,
    payload_stream: int | str | None,
    run_id: str,
    run_attempt: str,
    now: Any = time.time,
    attempts: int = LEASE_MAX_ATTEMPTS,
) -> dict[str, Any]:
    """Захватить свободный поток; возвращает выбор с lease_id.

    Гонка разрешается детерминированно (меньший id lease побеждает);
    исчерпание попыток/потоков — StreamCapacityError (fail-closed).
    """
    last_error: StreamConfigError | None = None
    for attempt in range(1, max(1, attempts) + 1):
        try:
            leases = parse_leases(
                gh.list_leases(repo), now_ts=float(now()), ttl_seconds=LEASE_TTL_SECONDS
            )
            selection = select_review_stream(
                payload_stream=payload_stream,
                busy_stream_ids=busy_stream_ids(leases),
            )
        except StreamCapacityError:
            # Канон UVA-12: все потоки заняты — явная fail-closed ошибка,
            # без shared и без ожидания внутри ревьюера.
            raise
        except StreamConfigError as exc:
            # Ошибка API/конфига на стороне lease-списка: ретраим в границах
            # attempts (транзиентный шум), затем fail-closed.
            last_error = exc
            continue
        lease_id = gh.create_lease(
            repo,
            stream=selection["stream"],
            run_id=run_id,
            run_attempt=run_attempt,
        )
        leases_after = parse_leases(
            gh.list_leases(repo), now_ts=float(now()), ttl_seconds=LEASE_TTL_SECONDS
        )
        if resolve_lease_race(
            my_lease_id=lease_id,
            my_stream=selection["stream"],
            leases=leases_after,
        ):
            selection["lease_id"] = lease_id
            selection["lease_attempt"] = attempt
            return selection
        # Гонка проиграна: на потоке чужая lease с меньшим id. Освобождаем
        # свою заявку и берём следующий свободный поток по свежему списку.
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
    selection = acquire(
        gh,
        args.repo,
        payload_stream=payload_stream,
        run_id=str(args.run_id or ""),
        run_attempt=str(args.run_attempt or ""),
    )
    lines = {
        "stream": str(selection["stream"]),
        "lease_id": str(selection["lease_id"]),
        "stream_source": str(selection["stream_source"]),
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
        gh.complete_lease(args.repo, int(args.lease_id))
    except StreamConfigError as exc:
        # Сбой release не фатален: lease стареет по TTL (fail-safe).
        print(f"stream_lease: release failed (lease ages out by TTL): {exc}", file=sys.stderr)
        return 0
    print(f"released={args.lease_id}")
    _write_output("released", str(args.lease_id))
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
    p_acquire.add_argument("--run-id", default="", help="github.run_id для audit")
    p_acquire.add_argument("--run-attempt", default="", help="github.run_attempt")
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
