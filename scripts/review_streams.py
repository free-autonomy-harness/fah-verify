#!/usr/bin/env python3
"""Декларативный список параллельных потоков ревью (streams) meta-review.

Единый источник правды схемы владельца (2026-12-17, канон T43/UVA-12;
SubQ-поток добавлен по предложению владельца 2026-12-18): потоки
распределяют одновременные meta-review по разным моделям.

- Поток 1: ``minimaxai/minimax-m3.1-flash``, затем ``z-ai/glm-5.3-flash``;
- Поток 2: ``thinkingmachines/inkling-2-small``, затем
  ``mistralai/mistral-large-4-1t-a52b``;
- Поток 3: ``moonshotai/kimi-k3.1-pro``;
- Поток 4: ``subq/subq-savant-1.4`` (прямой провайдер SubQ,
  ``SUBQ_API_KEY`` — безлимитный ключ владельца; префикс ``subq/`` —
  маркер маршрутизации в meta_review.call_nvidia на
  https://api.subq.ai/v1/chat/completions).

NVIDIA-модели (потоки 1–3) работают через ОДИН NVIDIA API key.
Свободный SubQ-поток при выборе предпочтительнее lowest-numbered
(безлимитный провайдер не делит ключ с NVIDIA-очередями) — см.
``select_stream``; занят SubQ — работает прежнее lowest-free правило.

Правило выбора (канон UVA-12): берётся lowest-numbered СВОБОДНЫЙ поток;
**исчерпание всех потоков — явная ошибка** (``StreamCapacityError``,
fail-closed), а не общий занятый поток.

Резервирование (lease) — детерминированная схема по ФАКТИЧЕСКИ занятым
id потоков, без аппроксимаций:

- каждый активный meta-review прогон держит check run
  ``meta-review-stream-lease`` (статус in_progress) с номером потока в
  заголовке на ЗАКРЕПЛЁННОМ anchor-коммите fah-verify
  (``LEASE_ANCHOR_SHA`` — первый коммит репозитория: не дрейфует при
  движении main, leases всегда перечислимы одним запросом);
- «занято» = существует активная lease с этим номером потока (status
  queued/in_progress и created_at внутри TTL — умерший прогон не держит
  поток дольше ``LEASE_TTL_SECONDS``);
- гонка двух прогонов разрешается детерминированно по id check run:
  побеждает меньший id (создан раньше); проигравший завершает свою lease
  и берёт следующий свободный поток (``resolve_lease_race``);
- payload-поток от dispatcher'а — предпочтение, а не авторитет: ревьюер
  берёт lowest free по свежим lease'ам (аудит ``stream_source``);
- выбор потока выполняет и dispatcher (best-effort, fail-soft при ошибке
  API), и ревьюер (авторитетно, fail-closed: нельзя ни промолчать о
  занятости, ни занять чужой поток).

Fail-closed: невалидный конфиг (дубликаты, мусорные model id, пустой
список) — ``StreamConfigError``; исчерпание потоков —
``StreamCapacityError``; молчаливых default'ов и shared-потоков нет.
"""
from __future__ import annotations

import json
import re
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterable, Sequence


class StreamConfigError(RuntimeError):
    """Невалидная конфигурация потоков: fail-closed, без молчаливых default'ов."""


class StreamCapacityError(StreamConfigError):
    """Все потоки ревью заняты: явная fail-closed ошибка выбора (канон UVA-12)."""


# Тот же синтаксис model id, что в meta_review._MODEL_NAME_RE: сегменты
# [A-Za-z0-9][A-Za-z0-9._-]* через "/", пробелы/кавычки/shell-символы/".."
# запрещены.
_MODEL_NAME_RE = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9._-]*(?:/[A-Za-z0-9][A-Za-z0-9._-]*)*$"
)
_MAX_MODEL_NAME_CHARS = 128
_MAX_STREAMS = 16
_MAX_MODELS_PER_STREAM = 8
_STREAMS_ENV = "REVIEW_STREAMS"

# ---------------------------------------------------------------- leases
# Check run-lease резервирует поток на время активного meta-review.
LEASE_CHECK_NAME = "meta-review-stream-lease"
# Закреплённый anchor: первый коммит fah-verify. Check run можно ставить
# на любой существующий SHA; закрепление за несменяемым коммитом даёт
# один стабильный список lease'ов без дрейфа при движении main.
LEASE_ANCHOR_SHA = "886c68151da5851f26d4b49812c4dcaddc570253"
# TTL lease: живой прогон укладывается в 25-минутный timeout workflow,
# поэтому lease старше TTL — от умершего прогона (crash/cancel) и
# capacity не держит. Строгий upper bound на «занятость» после сбоя.
LEASE_TTL_SECONDS = 2700
# Попыток разрешить гонку lease (каждая: select → create → resolve).
LEASE_MAX_ATTEMPTS = 3

_TITLE_STREAM_RE = re.compile(r"\bstream=(\d+)\b")


@dataclass(frozen=True)
class ReviewStream:
    """Один поток ревью: номер и упорядоченный список моделей (primary → fallback)."""

    stream_id: int
    models: tuple[str, ...]


# Схема владельца от 2026-12-17. Порядок моделей внутри потока = приоритет
# failover внутри потока; порядок потоков = приоритет failover между потоками.
DEFAULT_STREAMS: tuple[ReviewStream, ...] = (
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
)


def _validate_model_name(name: object, *, field: str) -> str:
    """Валидировать exact model id; мусор — StreamConfigError."""
    if not isinstance(name, str):
        raise StreamConfigError(
            f"invalid {field} {name!r}: model name must be a string"
        )
    text = name.strip()
    if (
        not text
        or len(text) > _MAX_MODEL_NAME_CHARS
        or ".." in text
        or not _MODEL_NAME_RE.fullmatch(text)
        or any(part.endswith(".") for part in text.split("/"))
    ):
        raise StreamConfigError(
            f"invalid {field} {name!r}: expected a model id like "
            "'provider/model' (letters/digits/._- segments separated by '/')"
        )
    return text


def validate_streams(streams: Sequence[ReviewStream]) -> tuple[ReviewStream, ...]:
    """Строгая валидация списка потоков; любое нарушение — StreamConfigError.

    Требования: список непустой; stream_id — уникальные положительные int
    (bool не считается int); у каждого потока непустой список валидных
    model id; одна модель не может входить в два потока (иначе «занятость»
    потока перестаёт означать занятость модели).
    """
    if isinstance(streams, (str, bytes)) or not isinstance(streams, Sequence):
        raise StreamConfigError(
            f"invalid streams {streams!r}: expected a sequence of ReviewStream"
        )
    if not streams:
        raise StreamConfigError("streams list is empty")
    if len(streams) > _MAX_STREAMS:
        raise StreamConfigError(
            f"too many streams ({len(streams)}); maximum is {_MAX_STREAMS}"
        )
    seen_ids: set[int] = set()
    seen_models: dict[str, int] = {}
    for stream in streams:
        if not isinstance(stream, ReviewStream):
            raise StreamConfigError(
                f"invalid stream {stream!r}: expected ReviewStream"
            )
        sid = stream.stream_id
        if isinstance(sid, bool) or not isinstance(sid, int) or sid < 1:
            raise StreamConfigError(
                f"invalid stream id {sid!r}: expected a positive integer"
            )
        if sid in seen_ids:
            raise StreamConfigError(f"duplicate stream id {sid}")
        seen_ids.add(sid)
        if isinstance(stream.models, str) or not isinstance(stream.models, tuple):
            raise StreamConfigError(
                f"stream {sid}: models must be a tuple of model ids"
            )
        if not stream.models:
            raise StreamConfigError(f"stream {sid}: models list is empty")
        if len(stream.models) > _MAX_MODELS_PER_STREAM:
            raise StreamConfigError(
                f"stream {sid}: too many models ({len(stream.models)}); "
                f"maximum is {_MAX_MODELS_PER_STREAM}"
            )
        for model in stream.models:
            _validate_model_name(model, field=f"stream {sid} model")
            if model in seen_models and seen_models[model] != sid:
                raise StreamConfigError(
                    f"model {model!r} appears in both stream "
                    f"{seen_models[model]} and stream {sid}"
                )
            seen_models.setdefault(model, sid)
    return tuple(streams)


def parse_streams(raw: str | None) -> tuple[ReviewStream, ...]:
    """Разобрать конфиг потоков из JSON (env ``REVIEW_STREAMS``) или default.

    ``None``/пустая строка → ``DEFAULT_STREAMS``. Заданное значение — строго
    JSON-массив ``[{"stream_id": 1, "models": ["a/b", ...]}, ...]``; любой
    мусор — StreamConfigError (fail-closed), а не молчаливый default.
    """
    if raw is None or not str(raw).strip():
        return validate_streams(DEFAULT_STREAMS)
    text = str(raw)
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise StreamConfigError(
            f"invalid {_STREAMS_ENV} {text[:200]!r}: not valid JSON: {exc}"
        ) from exc
    if not isinstance(payload, list) or not payload:
        raise StreamConfigError(
            f"invalid {_STREAMS_ENV}: expected a non-empty JSON array"
        )
    streams: list[ReviewStream] = []
    for item in payload:
        if not isinstance(item, dict):
            raise StreamConfigError(
                f"invalid {_STREAMS_ENV} entry {item!r}: expected an object"
            )
        unknown = set(item) - {"stream_id", "models"}
        if unknown:
            raise StreamConfigError(
                f"invalid {_STREAMS_ENV} entry: unknown fields "
                f"{sorted(unknown)}; expected stream_id/models"
            )
        sid = item.get("stream_id")
        models = item.get("models")
        if isinstance(models, str) or not isinstance(models, list) or not models:
            raise StreamConfigError(
                f"invalid {_STREAMS_ENV} entry {item!r}: "
                "models must be a non-empty JSON array of strings"
            )
        streams.append(ReviewStream(stream_id=sid, models=tuple(models)))
    return validate_streams(streams)


def load_streams(env: dict[str, str] | None = None) -> tuple[ReviewStream, ...]:
    """Потоки из env (``REVIEW_STREAMS``) или default; мусор — StreamConfigError."""
    import os

    source = env if env is not None else os.environ
    return parse_streams(source.get(_STREAMS_ENV))


def stream_by_id(
    streams: Sequence[ReviewStream], stream_id: int
) -> ReviewStream:
    """Найти поток по номеру; неизвестный номер — StreamConfigError."""
    for stream in streams:
        if stream.stream_id == stream_id:
            return stream
    known = ", ".join(str(s.stream_id) for s in streams)
    raise StreamConfigError(
        f"unknown review stream {stream_id!r}; known streams: {known}"
    )


def parse_stream_ids(raw: str | None) -> list[int] | None:
    """Разобрать comma-list номеров потоков (``"2,3"``); None/пусто → None.

    Мусор (не-числа, отрицательные, дубликаты, пустые записи) —
    StreamConfigError; порядок сохраняется.
    """
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    parts = text.split(",")
    if any(not part.strip() for part in parts):
        raise StreamConfigError(
            f"invalid fallback streams {raw!r}: empty entry in comma-list"
        )
    ids: list[int] = []
    for part in parts:
        token = part.strip()
        if not re.fullmatch(r"[0-9]+", token):
            raise StreamConfigError(
                f"invalid fallback streams {raw!r}: "
                f"{token!r} is not a stream number"
            )
        value = int(token)
        if value < 1:
            raise StreamConfigError(
                f"invalid fallback streams {raw!r}: stream numbers are >= 1"
            )
        if value in ids:
            raise StreamConfigError(
                f"invalid fallback streams {raw!r}: duplicate stream {value}"
            )
        ids.append(value)
    return ids


def ordered_stream_ids(
    primary_stream_id: int,
    fallback_stream_ids: Iterable[int] | None = None,
    streams: Sequence[ReviewStream] | None = None,
) -> list[int]:
    """Полный упорядоченный список потоков для failover.

    Primary первым; затем fallback'и в заданном порядке (default — все
    остальные потоки по возрастанию номеров); дубликаты убираются,
    неизвестные номера — StreamConfigError.
    """
    ordered = validate_streams(
        streams if streams is not None else DEFAULT_STREAMS
    )
    known = {s.stream_id for s in ordered}
    if isinstance(primary_stream_id, bool) or not isinstance(
        primary_stream_id, int
    ):
        raise StreamConfigError(
            f"invalid primary stream {primary_stream_id!r}: expected an integer"
        )
    if primary_stream_id not in known:
        raise StreamConfigError(
            f"unknown primary review stream {primary_stream_id}; "
            f"known streams: {', '.join(str(s) for s in sorted(known))}"
        )
    chain = [primary_stream_id]
    if fallback_stream_ids is None:
        chain.extend(
            s.stream_id
            for s in sorted(ordered, key=lambda item: item.stream_id)
            if s.stream_id != primary_stream_id
        )
    else:
        for sid in fallback_stream_ids:
            if isinstance(sid, bool) or not isinstance(sid, int):
                raise StreamConfigError(
                    f"invalid fallback stream {sid!r}: expected an integer"
                )
            if sid not in known:
                raise StreamConfigError(
                    f"unknown fallback review stream {sid}; known streams: "
                    + ", ".join(str(s) for s in sorted(known))
                )
            if sid not in chain:
                chain.append(sid)
    return chain


# ------------------------------------------------------------------ leases
def _parse_created_at(raw: object) -> float | None:
    """GitHub ISO-timestamp → epoch seconds; мусор → None."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        moment = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.timestamp()


def parse_leases(
    check_runs: Iterable[Any],
    *,
    now_ts: float,
    ttl_seconds: int = LEASE_TTL_SECONDS,
) -> list[dict[str, Any]]:
    """Активные lease'и из списка check runs — по ФАКТИЧЕСКИ занятым потокам.

    Активная lease: check run с именем ``LEASE_CHECK_NAME``, статус
    queued/in_progress, ``created_at`` внутри TTL (lease старше TTL — от
    умершего прогона: capacity не держит) и валидным ``stream=<N>`` в
    ``output.title`` (так заголовок отдаёт live API check-runs). Всё
    остальное (completed, просроченное, мусорный title) lease
    не резервирует. Возвращает
    ``[{"lease_id", "stream", "created_at", "run_id"}]``.
    """
    leases: list[dict[str, Any]] = []
    for run in check_runs:
        if not isinstance(run, dict):
            continue
        if str(run.get("name") or "") != LEASE_CHECK_NAME:
            continue
        if str(run.get("status") or "") not in ("queued", "in_progress"):
            continue
        created = _parse_created_at(run.get("created_at"))
        if created is None or (now_ts - created) > ttl_seconds:
            continue
        raw_id = run.get("id")
        if isinstance(raw_id, bool) or not isinstance(raw_id, int) or raw_id <= 0:
            continue
        output = run.get("output")
        title = output.get("title") if isinstance(output, dict) else None
        match = _TITLE_STREAM_RE.search(str(title or ""))
        if match is None:
            continue
        sid = int(match.group(1))
        if sid < 1:
            continue
        external_id = str(run.get("external_id") or "")
        leases.append(
            {
                "lease_id": raw_id,
                "stream": sid,
                "created_at": created,
                "run_id": external_id,
            }
        )
    return leases


def busy_stream_ids(leases: Iterable[dict[str, Any]]) -> set[int]:
    """Множество фактически занятых потоков из активных lease'ов."""
    busy: set[int] = set()
    for lease in leases:
        sid = lease.get("stream") if isinstance(lease, dict) else None
        if isinstance(sid, int) and not isinstance(sid, bool) and sid > 0:
            busy.add(sid)
    return busy


def select_stream(
    busy_stream_ids: Iterable[int],
    streams: Sequence[ReviewStream] | None = None,
) -> int:
    """Свободный поток: сначала SubQ (если есть и свободен), иначе с
    наименьшим номером; исчерпание — StreamCapacityError.

    Канон UVA-12: lowest-numbered free stream; все потоки заняты — ЯВНАЯ
    ошибка (fail-closed), общего занятого потока/shared нет. SubQ-исключение
    (предложение владельца 2026-12-18): безлимитный провайдер отдельным
    ключом не делит очередь с NVIDIA, поэтому его свободный поток
    предпочтительнее; занят он — действует lowest-free как раньше.
    """
    ordered = validate_streams(
        streams if streams is not None else DEFAULT_STREAMS
    )
    busy: set[int] = set()
    for raw in busy_stream_ids:
        if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
            raise StreamConfigError(
                f"invalid busy stream id {raw!r}: expected a positive integer"
            )
        busy.add(raw)
    for stream in ordered:
        if stream.stream_id in busy:
            continue
        if any(m.startswith("subq/") for m in stream.models):
            return stream.stream_id
    for stream in ordered:
        if stream.stream_id not in busy:
            return stream.stream_id
    known = ", ".join(str(s.stream_id) for s in ordered)
    raise StreamCapacityError(
        "all review streams are busy "
        f"(occupied: {sorted(busy)}; known streams: {known}); "
        "no free stream — выбор невозможен, нужен свободный поток"
    )


def select_review_stream(
    *,
    payload_stream: int | str | None,
    busy_stream_ids: Iterable[int],
    streams: Sequence[ReviewStream] | None = None,
) -> dict[str, Any]:
    """Выбор потока по ФАКТИЧЕСКИ занятым id (lease'и) — без аппроксимаций.

    Возвращает машиночитаемый выбор с audit-метаданными::

        {"stream": 2, "stream_source": "payload",
         "busy_stream_ids": [1], "fallback_streams": "1,3"}

    - выбранный поток — всегда lowest free по переданному множеству
      занятых (канон UVA-12); все заняты → ``StreamCapacityError``;
    - ``payload_stream`` (выбор dispatcher'а) — предпочтение: если он
      совпал с lowest free, ``stream_source=payload``; если dispatcher
      выбрал занятый/не-минимальный поток, ревьюер берёт lowest free
      (``stream_source=lowest_free``) — свежий список важнее payload;
    - без payload — ``stream_source=computed``.
    """
    ordered = validate_streams(
        streams if streams is not None else DEFAULT_STREAMS
    )
    busy: set[int] = set()
    for raw in busy_stream_ids:
        if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
            raise StreamConfigError(
                f"invalid busy stream id {raw!r}: expected a positive integer"
            )
        busy.add(raw)
    chosen = select_stream(busy, ordered)
    normalized_payload: int | None = None
    if payload_stream is not None and (
        not isinstance(payload_stream, str) or payload_stream.strip()
    ):
        if isinstance(payload_stream, str):
            parsed = parse_stream_ids(payload_stream)
            if parsed is None or len(parsed) != 1:
                raise StreamConfigError(
                    f"invalid payload stream {payload_stream!r}: "
                    "expected a single stream number"
                )
            normalized_payload = parsed[0]
        elif isinstance(payload_stream, bool):
            raise StreamConfigError(
                f"invalid payload stream {payload_stream!r}: expected an integer"
            )
        else:
            normalized_payload = int(payload_stream)
        stream_by_id(ordered, normalized_payload)  # unknown — StreamConfigError
    if normalized_payload is None:
        source = "computed"
    elif normalized_payload == chosen:
        source = "payload"
    else:
        source = "lowest_free"
    fallbacks = [s.stream_id for s in ordered if s.stream_id != chosen]
    return {
        "stream": chosen,
        "stream_source": source,
        "busy_stream_ids": sorted(busy),
        "fallback_streams": ",".join(str(s) for s in fallbacks),
    }


def resolve_lease_race(
    *,
    my_lease_id: int,
    my_stream: int,
    leases: Iterable[dict[str, Any]],
) -> bool:
    """Детерминированный тай-брейк гонки lease: побеждает меньший id.

    Возвращает True, если моя lease — старейшая активная на моём потоке
    (гонок нет или я создан раньше всех); False — есть другая активная
    lease на том же потоке с меньшим id: проигравший завершает свою lease
    и берёт следующий свободный поток.
    """
    for lease in leases:
        if not isinstance(lease, dict):
            continue
        if lease.get("stream") != my_stream:
            continue
        other_id = lease.get("lease_id")
        if isinstance(other_id, bool) or not isinstance(other_id, int):
            continue
        if other_id != my_lease_id and other_id < my_lease_id:
            return False
    return True


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    print(
        "review_streams.py — библиотека конфигурации потоков; CLI выбора "
        "lease: scripts/stream_lease.py acquire|release",
        file=sys.stderr,
    )
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
