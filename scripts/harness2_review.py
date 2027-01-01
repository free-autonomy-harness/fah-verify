"""Движок Harness² мета-ревью (fah-verify#77, PR2).

Один meta-review-прогон при ``review.harness2.enabled=true`` выполняет N
ревью-кандидатов ПАРАЛЛЕЛЬНО поверх существующего single-call механизма
``meta_review`` (переиспользуется замыкание ``_run_review_unit``/preflight
точка meta_review, логика не копируется), после чего assembler ВСЕГДА
синтезирует СВОЙ вердикт по diff'у — выбор A|B из кандидатов запрещён
спецификацией.

Анти-хардкор (устав C0): в этом модуле нет констант схемы — число
кандидатов, потоки, стратегии, политики деградации живут в
``fah.config.yml`` (секция ``review.harness2``, парсинг/валидация — только
``review_streams``, PR1). Тексты стратегий и assembler'а — файлы
``review/strategy_*.md`` и ``review/meta_review_assembler_prompt.md``, не
строки в коде.

Fail-closed: мусор конфигурации схемы, отсутствие живых кандидатов,
непарсимый ответ assembler'а — явные ошибки/unavailable, а не молчаливый
спуск в старое single-call поведение.
"""
from __future__ import annotations

import errno
import os
import re
import stat
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable

sys.path.insert(0, str(Path(__file__).resolve().parent))

import meta_review  # noqa: E402
import review_streams  # noqa: E402
from review_streams import StreamConfigError  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
# Тексты стратегии/сборщика — файлы рядом с базовым prompt'ом (НЕ в коде).
ASSEMBLER_PROMPT_PATH = ROOT / "review" / "meta_review_assembler_prompt.md"
STRATEGY_PROMPT_DIR = ROOT / "review"


# Потолок чтения repo-owned prompt-файлов (strategy_*.md и assembler-prompt):
# реальные файлы — единицы-десятки КБ; переиспользуем BLOB_FETCH_MAX_BYTES
# из scripts/meta_review.py (1 MB). Читаем limit + 1 байт: превышение/
# симлинк/не-regular — Harness2Error (fail-closed), без unbounded read().
MAX_PROMPT_FILE_BYTES = meta_review.BLOB_FETCH_MAX_BYTES
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)


def _read_prompt_file(path: Path) -> str:
    """Прочитать repo-owned prompt-файл bounded и без следования симлинку.

    Ошибки — OSError (включая ELOOP/EINVAL/EFBIG) или UnicodeDecodeError:
    та же форма, что у прежнего ``path.read_text(encoding="utf-8")``.
    """
    fd = os.open(path, os.O_RDONLY | _NOFOLLOW | getattr(os, "O_NONBLOCK", 0))
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(errno.EINVAL, f"{path.name} is not a regular file")
        if st.st_size > MAX_PROMPT_FILE_BYTES:
            raise OSError(
                errno.EFBIG,
                f"{path.name} exceeds {MAX_PROMPT_FILE_BYTES} bytes "
                f"({st.st_size} > {MAX_PROMPT_FILE_BYTES})",
            )
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            raw = fh.read(MAX_PROMPT_FILE_BYTES + 1)
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
    if len(raw) > MAX_PROMPT_FILE_BYTES:
        raise OSError(
            errno.EFBIG,
            f"{path.name} exceeds {MAX_PROMPT_FILE_BYTES} bytes",
        )
    return raw.decode("utf-8")


# Домен вердикта — контракт ``meta_review.parse_verdict`` (код ревьюера), не
# значение схемы: конфиг её не переопределяет.
LIVE_VERDICTS = ("approve", "reject")


class Harness2Error(meta_review.ReviewError):
    """Fail-closed ошибка схемы Harness² (конфигурация или сборка вердикта).

    Наследует ``meta_review.ReviewError``: мусор конфигурации попадает в
    штатный unavailable-путь meta_review («invalid review configuration»),
    а не в тихий спуск к single-call.
    """


def enabled_config(
    config: dict[str, Any] | None = None,
    env: dict[str, str] | None = None,
) -> dict[str, Any] | None:
    """Нормализованная секция ``review.harness2`` или ``None`` (выключена).

    Валидация секции и env-оверрайдов ``REVIEW_HARNESS2_*`` — только в
    ``review_streams`` (PR1): мусор в секции/окружении поднимает
    ``Harness2Error`` на раннем этапе meta_review-прогона. ``merge_policy``
    отличный от ``synthesis`` — тоже fail-closed здесь, ДО любых вызовов
    LLM: blind в этом PR — заглушка (спека fah-verify#77).
    """
    source = env if env is not None else os.environ
    try:
        payload = review_streams.load_config() if config is None else config
        section = review_streams.harness2_config(payload, env=source)
    except StreamConfigError as exc:
        raise Harness2Error(str(exc)) from exc
    if not section or not section.get("enabled"):
        return None
    merge_policy = str(section.get("merge_policy") or "")
    if merge_policy != "synthesis":
        raise Harness2Error(
            f"harness2: merge_policy {merge_policy!r} is not implemented; "
            "only 'synthesis' is supported (blind is a stub, fah-verify#77)"
        )
    return section


def harness2_enabled(
    config: dict[str, Any] | None = None,
    env: dict[str, str] | None = None,
) -> bool:
    """Включена ли схема Harness² (``review.harness2.enabled``)."""
    return enabled_config(config=config, env=env) is not None


def immune_review_enabled(
    config: dict[str, Any] | None = None,
    env: dict[str, str] | None = None,
) -> bool:
    """Включена ли секция ``immune_review`` (default true).

    Мусор в секции/``REVIEW_IMMUNE_REVIEW_ENABLED`` — ``Harness2Error``
    (fail-closed unavailable у meta_review, не тихий default).
    """
    source = env if env is not None else os.environ
    try:
        payload = review_streams.load_config() if config is None else config
        return review_streams.immune_review_enabled(payload, env=source)
    except StreamConfigError as exc:
        raise Harness2Error(str(exc)) from exc


def panel_config(
    config: dict[str, Any] | None = None,
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Секция ``review.harness2`` для ОБЯЗАТЕЛЬНОЙ панели immune-путей.

    В отличие от ``enabled_config`` игнорирует ``enabled: false`` и env
    ``REVIEW_HARNESS2_ENABLED=0``: панель обязательна для immune-touching PR,
    даже когда глобально схема выключена. Секция обязана существовать и
    проходить полную валидацию (включая ``merge_policy: synthesis``);
    отсутствие/мусор — ``Harness2Error`` (fail-closed).
    """
    source = env if env is not None else os.environ
    try:
        payload = review_streams.load_config() if config is None else config
        section = review_streams.harness2_config(payload, env=source)
    except StreamConfigError as exc:
        raise Harness2Error(str(exc)) from exc
    if not section:
        raise Harness2Error(
            "harness2: review.harness2 section is required for the immune "
            "review panel"
        )
    merge_policy = str(section.get("merge_policy") or "")
    if merge_policy != "synthesis":
        raise Harness2Error(
            f"harness2: merge_policy {merge_policy!r} is not implemented; "
            "only 'synthesis' is supported (blind is a stub, fah-verify#77)"
        )
    return section


def load_strategy_suffix(strategy: str) -> str:
    """Текст strategy-суффикса из ``review/strategy_<name>.md`` (не из кода).

    Имя стратегии приходит из конфига схемы; отсутствие файла — fail-closed
    ошибка: тихий пропуск стратегии менял бы поведение кандидата незаметно
    для владельца.
    """
    name = str(strategy or "").strip()
    if not name or "/" in name or "\\" in name or name in (".", ".."):
        raise Harness2Error(f"harness2: invalid strategy name {name!r}")
    path = STRATEGY_PROMPT_DIR / f"strategy_{name}.md"
    try:
        return _read_prompt_file(path)
    except (OSError, UnicodeDecodeError) as exc:
        raise Harness2Error(
            f"harness2: cannot read strategy file {path.name}: {exc}"
        ) from exc


def validate_plan(
    harness2: dict[str, Any], *, stream_ids: list[int] | None = None
) -> dict[str, Any]:
    """Ранняя проверка плана прогона ДО любых вызовов LLM (fail-closed).

    ``stream_ids`` — известные потоки review.streams: потоки кандидатов и
    assembler обязаны существовать (повторная сверка с review_streams нужна
    потому, что env REVIEW_STREAMS мог измениться после чтения конфига).
    Каждый файл стратегии обязан читаться. Возвращает план без изменений.
    """
    if str(harness2.get("merge_policy") or "") != "synthesis":
        raise Harness2Error(
            f"harness2: merge_policy {harness2.get('merge_policy')!r} is not "
            "implemented; only 'synthesis' is supported (blind is a stub, "
            "fah-verify#77)"
        )
    strategies = list(harness2.get("strategies") or ())
    if not strategies:
        raise Harness2Error("harness2: strategies list is empty")
    for strategy in strategies:
        load_strategy_suffix(str(strategy))
    load_assembler_prompt_template()
    if int(harness2.get("candidates") or 0) < 1:
        raise Harness2Error("harness2: candidates must be a positive integer")
    candidate_streams = list(harness2.get("candidate_streams") or ())
    if not candidate_streams:
        raise Harness2Error("harness2: candidate_streams list is empty")
    if stream_ids is not None:
        known = set(stream_ids)
        unknown = [sid for sid in candidate_streams if sid not in known]
        if unknown:
            raise Harness2Error(
                f"harness2: candidate_streams {unknown} do not exist in "
                f"review.streams (known: {sorted(known)})"
            )
        assembler_stream = int(harness2.get("assembler_stream") or 0)
        if assembler_stream not in known:
            raise Harness2Error(
                f"harness2: assembler_stream {assembler_stream} does not "
                f"exist in review.streams (known: {sorted(known)})"
            )
    return harness2


def _render_placeholders(template: str, values: dict[str, str]) -> str:
    """Подставить ``{{PLACEHOLDER}}`` за один проход (канон render_prompt).

    Значения (вердикты кандидатов) — недоверенные данные: если внутри них
    встретится текст другого плейсхолдера, он останется данными и не будет
    раскрыт повторной заменой.
    """

    def replace(match: re.Match[str]) -> str:
        return values.get(match.group(1), match.group(0))

    return re.sub(r"\{\{([A-Z_]+)\}\}", replace, template)


def _neutralize_data(text: object) -> str:
    """Однострочная нейтрализация недоверенных данных кандидата.

    Переводы строк и серии ``=====`` в причине/вердикте не должны создавать
    фальшивый блок ``===== Кандидат N ... =====`` в assembler-prompt'е:
    все пробельные серии схлопываются в один пробел, длинные серии ``=``
    укорачиваются до двух.
    """
    collapsed = re.sub(r"\s+", " ", str(text)).strip()
    return re.sub(r"={3,}", "==", collapsed)


def format_candidates_block(candidates: list[dict[str, Any]]) -> str:
    """Блок {{CANDIDATES}} assembler-prompt'а (кандидаты — UNTRUSTED DATA).

    Формат фиксированный, без секретов: поток/модель/стратегия, вердикт и
    причины. Разделители ``=====` ` вокруг каждого кандидата: текст вердикта
    кандидата не должен смешиваться с инструкциями assembler'а. Причины и
    вердикт — недоверенные данные: переводы строк и ``=====`` в них
    нейтрализуются, чтобы подделать заголовок/блок кандидата было нельзя.
    """
    lines: list[str] = []
    for index, item in enumerate(candidates, start=1):
        raw_reasons = item.get("reasons")
        reasons = raw_reasons if isinstance(raw_reasons, list) else []
        clipped = [
            _neutralize_data(reason)[: meta_review.MAX_REASON_CHARS]
            for reason in reasons
            if str(reason).strip()
        ][: meta_review.MAX_REASONS]
        reasons_text = "\n".join(f"- {reason}" for reason in clipped) or (
            "- (причин нет)"
        )
        lines.extend(
            [
                f"===== Кандидат {index} "
                f"(stream {item.get('stream')}, стратегия "
                f"{item.get('strategy')}, модель {item.get('model')}) =====",
                f"Вердикт: {_neutralize_data(item.get('verdict'))}",
                "Причины:",
                reasons_text,
            ]
        )
    return "\n".join(lines) if lines else "(кандидатов нет)"


def load_assembler_prompt_template() -> str:
    """Прочитать шаблон assembler-prompt'а fail-closed (OSError → Harness2Error)."""
    try:
        return _read_prompt_file(ASSEMBLER_PROMPT_PATH)
    except (OSError, UnicodeDecodeError) as exc:
        raise Harness2Error(
            f"harness2: cannot read assembler prompt file "
            f"{ASSEMBLER_PROMPT_PATH.name}: {exc}"
        ) from exc


def build_assembler_prompt(
    base_prompt: str, candidates: list[dict[str, Any]]
) -> str:
    """Собрать assembler-prompt: базовый prompt (с diff'ом) + suffix-файл.

    Базовый prompt уже содержит diff/урок/манифест и правила ответа;
    suffix ``review/meta_review_assembler_prompt.md`` добавляет вердикты
    кандидатов как НЕДОТЕРЕННЫЕ данные и требование синтезировать СВОЙ
    вердикт (не выбор A|B).
    """
    template = _read_prompt_file(ASSEMBLER_PROMPT_PATH)
    suffix = _render_placeholders(
        template, {"CANDIDATES": format_candidates_block(candidates)}
    )
    return base_prompt + "\n\n" + suffix


def _candidate_stream_id(harness2: dict[str, Any], index: int) -> int:
    """Поток кандидата ``index``: ``candidate_streams[i % len]`` (конфиг)."""
    stream_ids = list(harness2.get("candidate_streams") or ())
    if not stream_ids:
        raise Harness2Error("harness2: candidate_streams list is empty")
    return int(stream_ids[index % len(stream_ids)])


def _stream_chain(
    stream_id: int,
    *,
    cfg: Any,
    streams: tuple[Any, ...],
) -> list[tuple[int | None, str]]:
    """Цепочка попыток потока: ``meta_review._resolve_attempt_chain``.

    Резолв пары (stream, model) делает существующий резолвер meta_review
    (та же механика, что у основного пути), fallback_streams ограничен
    самим потоком: кандидат/assembler не заимствуют модели чужих потоков.
    """
    try:
        _primary, entries = meta_review._resolve_attempt_chain(
            model="",
            cfg=cfg,
            stream=stream_id,
            fallback_streams=str(stream_id),
        )
    except meta_review.ReviewError as exc:
        raise Harness2Error(f"harness2: stream {stream_id}: {exc}") from exc
    chain = [entry for entry in entries if entry[0] == stream_id]
    if not chain:
        raise Harness2Error(
            f"harness2: stream {stream_id} produced an empty model chain"
        )
    return chain


def _candidate_record(
    strategy: str, unit: dict[str, Any]
) -> dict[str, Any]:
    """Нормализованная запись кандидата для result.harness2/блока assembler."""
    verdict = str(unit.get("verdict") or "unavailable")
    reasons = [str(reason) for reason in (unit.get("reasons") or [])]
    return {
        "stream": unit.get("stream"),
        "model": str(unit.get("model") or ""),
        "strategy": strategy,
        "verdict": verdict if verdict in LIVE_VERDICTS else "unavailable",
        "reasons": reasons,
    }


def _dead_candidate(strategy: str, exc: Exception) -> dict[str, Any]:
    """Кандидат, чей вызов упал исключением: unavailable, не падение прогона."""
    detail = meta_review._redact_error_text(str(exc))
    return {
        "stream": None,
        "model": "",
        "strategy": strategy,
        "verdict": "unavailable",
        "reasons": [
            f"harness2: candidate call failed: "
            f"{type(exc).__name__}: {detail}"
        ],
    }


def consensus_or_reject(
    candidates: list[dict[str, Any]],
) -> tuple[str, list[str]]:
    """fallback_policy ``consensus_or_reject`` (значение — из конфига).

    Живые кандидаты согласны → консенсус-вердикт с объединёнными причинами;
    расходятся или живых нет → явный REJECT (молчаливого спуска к
    single-call нет). Порог «живых < min_candidates» проверяет вызывающий
    код: здесь согласие только среди живых.
    """
    live = [
        item for item in candidates if str(item.get("verdict")) in LIVE_VERDICTS
    ]
    verdicts = {str(item.get("verdict")) for item in live}
    if live and len(verdicts) == 1:
        verdict = verdicts.pop()
        reasons: list[str] = []
        for item in live:
            for reason in item.get("reasons") or ():
                text = str(reason).strip()
                if text and text not in reasons:
                    reasons.append(text)
            if len(reasons) >= meta_review.MAX_REASONS:
                break
        return verdict, reasons[: meta_review.MAX_REASONS]
    if not live:
        return "reject", ["harness2: no live candidates; fail-closed reject"]
    return (
        "reject",
        [
            "harness2: live candidates disagree ("
            + ", ".join(sorted(verdicts))
            + "); fallback_policy consensus_or_reject: reject"
        ],
    )


def _candidate_majority(candidates: list[dict[str, Any]]) -> str:
    """Вердикт большинства живых кандидатов или ``""`` (нет большинства)."""
    live = [
        str(item.get("verdict"))
        for item in candidates
        if str(item.get("verdict")) in LIVE_VERDICTS
    ]
    approve = live.count("approve")
    reject = live.count("reject")
    if approve > reject:
        return "approve"
    if reject > approve:
        return "reject"
    return ""


def _agreement_of(
    candidates: list[dict[str, Any]], assembler_verdict: str
) -> str:
    """Уровень согласия кандидатов и assembler'а (result.harness2.agreement).

    unanimous — все живые кандидаты и assembler дают один вердикт;
    majority — большинство живых совпало с assembler'ом;
    split — нет большинства среди живых;
    assembler_overrides — вердикт assembler'а против большинства.
    """
    majority = _candidate_majority(candidates)
    if not majority:
        return "split"
    if majority != assembler_verdict:
        return "assembler_overrides"
    live = [
        str(item.get("verdict"))
        for item in candidates
        if str(item.get("verdict")) in LIVE_VERDICTS
    ]
    if len(live) >= 2 and all(verdict == assembler_verdict for verdict in live):
        # Единственный живой кандидат мажоритарен тривиально, но majority
        # осмыслен только при двух и более живых (минимальный кворум схемы).
        return "unanimous"
    return "majority"


def _unavailable_outcome(
    candidates: list[dict[str, Any]], *, note: str
) -> dict[str, Any]:
    """Исход «живых кандидатов нет»: штатный fail-closed unavailable-путь.

    Аналог preflight «все кандидаты отсеяны» (meta_review): вердикт
    unavailable с явной диагностикой по каждому кандидату, не reject и не
    пустой вердикт; assembler не запускается вовсе.
    """
    details = [
        f"candidate {index} (stream {item.get('stream')}, стратегия "
        f"{item.get('strategy')}): "
        + (item["reasons"][0] if item["reasons"] else "no verdict")
        for index, item in enumerate(candidates, start=1)
    ]
    return {
        "verdict": "unavailable",
        "reasons": [note + ": " + "; ".join(details)],
        "model": "",
        "stream": None,
        "unavailable": True,
        "degraded": True,
        "harness2": {
            "candidates": candidates,
            "assembler": {
                "stream": None,
                "model": "",
                "verdict": "",
                "rationale": "not run: no live candidates",
            },
            "agreement": "split",
            "degraded": True,
            "assembler_changed_majority": False,
        },
    }


def _degraded_outcome(
    candidates: list[dict[str, Any]],
    *,
    verdict: str,
    reasons: list[str],
    note: str,
) -> dict[str, Any]:
    """Исход деградации (fallback_policy): вердикт кандидатов, без assembler.

    Живых кандидатов меньше ``min_candidates`` (или assembler не уложился в
    резерв бюджета): fallback_policy из конфига даёт консенсус живых или
    явный reject — молчаливого спуска к single-call нет.
    """
    live = [
        item for item in candidates if str(item.get("verdict")) in LIVE_VERDICTS
    ]
    first = live[0] if live else None
    return {
        "verdict": verdict,
        "reasons": [note] + reasons,
        "model": str((first or {}).get("model") or ""),
        "stream": (first or {}).get("stream"),
        "unavailable": False,
        "degraded": True,
        "harness2": {
            "candidates": candidates,
            "assembler": {
                "stream": None,
                "model": "",
                "verdict": "",
                "rationale": "not run: degraded (" + note + ")",
            },
            "agreement": (
                "unanimous"
                if len({str(item.get("verdict")) for item in live}) == 1
                else "split"
            ),
            "degraded": True,
            "assembler_changed_majority": False,
        },
    }


def run_harness2_review(
    *,
    harness2: dict[str, Any],
    base_prompt: str,
    run_for: Callable[
        [list[tuple[int | None, str]], list[dict[str, Any]], tuple[Any, ...]],
        Callable[[str], dict[str, Any]],
    ],
    cfg: Any,
    review_started: float,
    clock_fn: Callable[[], float],
    attempts: list[dict[str, Any]],
) -> dict[str, Any]:
    """Прогнать Harness²-прогон: N кандидатов параллельно + assembler.

    ``run_for`` — фабрика meta_review: по (цепочка попыток, список attempt-
    записей, потоки) возвращает вызов, переиспользующий ``_run_review_unit``
    (те же ключи/бюджет/ретраи/audit trail — логика не копируется). Бюджет
    общий (часы от ``review_started``); attempt-записи дополняют общий
    ``attempts`` в детерминированном порядке: кандидаты по индексу, потом
    assembler. Возвращает исход для result.meta_review (verdict/reasons/
    model/stream/unavailable/degraded + блок harness2).
    """
    merge_policy = str(harness2.get("merge_policy") or "")
    if merge_policy != "synthesis":
        # Спека fah-verify#77: merge_policy=blind в этом PR не реализован;
        # заглушка с понятной ошибкой, fail-closed до любых вызовов LLM.
        raise Harness2Error(
            f"harness2: merge_policy {merge_policy!r} is not implemented; "
            "only 'synthesis' is supported (blind is a stub, fah-verify#77)"
        )
    try:
        streams = review_streams.load_streams()
    except StreamConfigError as exc:
        raise Harness2Error(f"harness2: review streams: {exc}") from exc

    count = int(harness2.get("candidates") or 0)
    if count < 1:
        raise Harness2Error("harness2: candidates must be a positive integer")
    plans: list[dict[str, Any]] = []
    for index in range(count):
        strategy = _candidate_strategy(harness2, index)
        plans.append(
            {
                "strategy": strategy,
                "suffix": load_strategy_suffix(strategy),
                "chain": _stream_chain(
                    _candidate_stream_id(harness2, index),
                    cfg=cfg,
                    streams=streams,
                ),
                "attempts": [],
            }
        )
    assembler_chain = _stream_chain(
        int(harness2.get("assembler_stream") or 0), cfg=cfg, streams=streams
    )
    assembler_attempts: list[dict[str, Any]] = []

    def candidate_job(index: int) -> dict[str, Any]:
        plan = plans[index]
        prompt = base_prompt + "\n\n" + plan["suffix"]
        try:
            unit = run_for(plan["chain"], plan["attempts"], streams)(prompt)
        except Exception as exc:  # noqa: BLE001 — смерть кандидата не роняет прогон
            return _dead_candidate(plan["strategy"], exc)
        return _candidate_record(plan["strategy"], unit)

    with ThreadPoolExecutor(max_workers=max(1, count)) as pool:
        candidates = list(pool.map(candidate_job, range(count)))
    for plan in plans:
        attempts.extend(plan["attempts"])

    live = [
        item for item in candidates if str(item.get("verdict")) in LIVE_VERDICTS
    ]
    min_candidates = int(harness2.get("min_candidates") or 1)
    if not live:
        # Все кандидаты мертвы: существующий fail-closed unavailable-путь.
        return _unavailable_outcome(
            candidates,
            note=f"harness2: all {count} candidate(s) unavailable",
        )
    if len(live) < min_candidates:
        # Деградация: fallback_policy из конфига (consensus_or_reject).
        verdict, reasons = consensus_or_reject(candidates)
        note = (
            f"harness2: {len(live)} live candidate(s) < min_candidates "
            f"{min_candidates}; fallback_policy "
            f"{harness2.get('fallback_policy')!r}"
        )
        print(f"meta_review: {note}", file=sys.stderr)
        return _degraded_outcome(
            candidates, verdict=verdict, reasons=reasons, note=note
        )

    # Резерв бюджета на assembler внутри общего таймаута прогона (конфиг).
    reserve = int(harness2.get("assembler_reserve_seconds") or 0)
    remaining = cfg.budget_seconds - (float(clock_fn()) - review_started)
    if remaining < reserve:
        verdict, reasons = consensus_or_reject(candidates)
        note = (
            f"harness2: remaining budget {int(remaining)}s < assembler "
            f"reserve {reserve}s; fallback_policy "
            f"{harness2.get('fallback_policy')!r}"
        )
        print(f"meta_review: {note}", file=sys.stderr)
        return _degraded_outcome(
            candidates, verdict=verdict, reasons=reasons, note=note
        )

    assembler_prompt = build_assembler_prompt(base_prompt, candidates)
    assembler_unit = run_for(
        assembler_chain, assembler_attempts, streams
    )(assembler_prompt)
    attempts.extend(assembler_attempts)
    assembler_verdict = str(assembler_unit.get("verdict") or "unavailable")
    if assembler_verdict not in LIVE_VERDICTS:
        # Assembler мёртв: fallback_policy из конфига, молчаливого спуска нет.
        verdict, reasons = consensus_or_reject(candidates)
        note = (
            "harness2: assembler unavailable on stream "
            f"{assembler_unit.get('stream')}; fallback_policy "
            f"{harness2.get('fallback_policy')!r}"
        )
        print(f"meta_review: {note}", file=sys.stderr)
        outcome = _degraded_outcome(
            candidates, verdict=verdict, reasons=reasons, note=note
        )
        outcome["harness2"]["assembler"] = {
            "stream": assembler_unit.get("stream"),
            "model": str(assembler_unit.get("model") or ""),
            "verdict": "unavailable",
            "rationale": "; ".join(
                str(reason)[:200] for reason in (assembler_unit.get("reasons") or [])
            )[:400],
        }
        # Консенсус-исход виден в reasons: раскрываем согласие/расхождение
        # живых кандидатов второй строкой (диагностика fallback_policy).
        if reasons and reasons[0] not in outcome["reasons"]:
            outcome["reasons"].append(reasons[0])
        return outcome

    majority = _candidate_majority(candidates)
    return {
        "verdict": assembler_verdict,
        "reasons": [str(reason) for reason in (assembler_unit.get("reasons") or [])],
        "model": str(assembler_unit.get("model") or ""),
        "stream": assembler_unit.get("stream"),
        "unavailable": False,
        "degraded": False,
        "harness2": {
            "candidates": candidates,
            "assembler": {
                "stream": assembler_unit.get("stream"),
                "model": str(assembler_unit.get("model") or ""),
                "verdict": assembler_verdict,
                "rationale": "; ".join(
                    str(reason)[:200]
                    for reason in (assembler_unit.get("reasons") or [])
                )[:400],
            },
            "agreement": _agreement_of(candidates, assembler_verdict),
            "degraded": False,
            "assembler_changed_majority": bool(
                majority and majority != assembler_verdict
            ),
        },
    }


def _candidate_strategy(harness2: dict[str, Any], index: int) -> str:
    """Стратегия кандидата ``index``: ``strategies[i % len]`` (конфиг)."""
    strategies = list(harness2.get("strategies") or ())
    if not strategies:
        raise Harness2Error("harness2: strategies list is empty")
    return str(strategies[index % len(strategies)])
