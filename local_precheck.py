#!/usr/bin/env python3
"""Run meta_review.review_pull locally WITHOUT publishing to GitHub.

Reads (PR, files, diff, issues) go through the real GitHub API using
GH_TOKEN; writes are captured at the GitHub.request choke point instead of sent.

Usage:
  local_precheck.py <owner/repo> <pr> [--stream N] [--fallback-streams X]
                    [--mode auto|manual-channel] [--channel-id ID]
                    [--head-sha SHA] [--issue-repo R] [--issue-number N]
"""
from __future__ import annotations

import argparse
import http.client
import json
import os
import re
import sys
from typing import Any

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "scripts"))

import meta_review as mr  # noqa: E402

REDACTED = "***"

# Имена env-переменных с секретами (включая индексированные *_<ASCII_DIGITS>,
# например NVIDIA_API_KEY_2..16, SUBQ_API_KEY_2..16, CUSTOM_TOKEN_3).
_SECRET_ENV_NAME_RE = re.compile(
    r"^(?:.*_)?(?:TOKEN|KEY|SECRET|PRIVATE_KEY)(?:_[0-9]+)?$"
)

# Shape-паттерны секретов на случай утечки ключа, отсутствующего в os.environ.
_SECRET_SHAPE_RES = (
    re.compile(r"\bnvapi-[A-Za-z0-9_-]{4,}"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{4,}"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{8,}"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{8,}"),
)


def _collect_env_secrets() -> tuple[str, ...]:
    """Собрать непустые значения секретных переменных из ``os.environ``."""
    values: list[str] = []
    for name, value in os.environ.items():
        if not value or not _SECRET_ENV_NAME_RE.match(name):
            continue
        stripped = value.strip()
        if len(stripped) >= 4:
            values.append(stripped)
        if value != stripped and len(value) >= 4:
            values.append(value)
    return tuple(values)


def _redact(text: str, *secrets: str) -> str:
    """Заменить каждый непустой секрет и shape-паттерны на ``***``."""
    candidates = {s for s in (*secrets, *_collect_env_secrets()) if s}
    for secret in sorted(candidates, key=len, reverse=True):
        text = text.replace(secret, REDACTED)
    for pattern in _SECRET_SHAPE_RES:
        text = pattern.sub(REDACTED, text)
    return text


def _error_message(exc: BaseException, *secrets: str) -> str:
    """Однострочное сообщение об ошибке без секретов.

    ``GitHubError`` уже усекает тело ответа до 400 символов в своём
    сообщении, а ``NvidiaHTTPError`` — до 300, поэтому при усечении до
    редакции токен на границе уцелел бы префиксом. Здесь сообщение
    собирается из ПОЛНОГО ``body``, сначала редактируется, и только потом
    усекается.

    Тело ответа GitHub/NVIDIA и тексты LLM-ошибок могут содержать переводы
    строк: сообщение схлопывается в одну строку, чтобы не ломать формат и не
    давать инъекцию в лог.
    """
    if isinstance(exc, mr.GitHubError):
        message = (
            f"GitHub API {exc.status} for {exc.url}: "
            f"{_redact(exc.body, *secrets)[:400]}"
        )
    elif isinstance(exc, mr.NvidiaHTTPError):
        message = (
            f"NVIDIA API {exc.status}: "
            f"{_redact(exc.body, *secrets)[:300]}"
        )
    else:
        message = _redact(str(exc), *secrets)
    return " ".join(message.split())


def _safe_text(text: str) -> str:
    """Текст, безопасный для печати в UTF-8-поток.

    ``json.dumps(..., ensure_ascii=False)`` сохраняет lone surrogate'ы из
    враждебного payload как есть; печать такого текста в UTF-8-поток падает
    ``UnicodeEncodeError`` уже вне try/except. Экранируем только то, что не
    кодируется (``\\ud800``), читаемый текст (кириллица) не трогаем.
    """
    return text.encode("utf-8", "backslashreplace").decode("utf-8")


def _invalid_token(token: str) -> bool:
    """Непригодный для HTTP-заголовка токен.

    Управляющие символы (\\n, \\r) и всё, что не кодируется в latin-1:
    http.client собирает заголовок в latin-1, и кириллица или lone
    surrogate давали UnicodeEncodeError с трейсбеком. Значение токена
    здесь не печатается.
    """
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in token):
        return True
    try:
        token.encode("latin-1")
    except UnicodeEncodeError:
        return True
    return False


class NoPublishGitHub(mr.GitHub):
    """Real read client; every write is captured at the ``request`` choke point.

    ``meta_review.GitHub`` sends all publications through ``request`` (via
    ``post``), but a future write path could call ``request`` directly.
    Overriding ``request`` keeps the precheck fail-closed: anything that is
    not a GET is suppressed without being sent.
    """

    def __init__(self, token: str) -> None:
        super().__init__(token)
        self.suppressed: list[dict[str, Any]] = []

    def request(
        self, method: str, path: str, data: Any = None, **kwargs: Any
    ) -> Any:
        if method.upper() != "GET":
            self.suppressed.append(
                {
                    "method": method.upper(),
                    "path": path,
                    # Копия, не ссылка: вызывающий код может мутировать
                    # payload после вызова, а отчёт должен хранить отправленное.
                    "payload": dict(data) if isinstance(data, dict) else data,
                    "kwargs": dict(kwargs),
                }
            )
            return {}
        return super().request(method, path, data, **kwargs)

    def post(self, path: str, data: Any = None, **kwargs: Any) -> Any:
        return self.request("POST", path, data, **kwargs)

    def get_pull(self, repo: str, number: int) -> dict[str, Any]:
        """Прочитать PR и провалидировать вложенную форму ``head`` и ``base``.

        Без этой проверки кривой payload (``{"head": "oops"}`` или
        ``{"base": "oops"}``) падал бы ``AttributeError`` внутри
        ``review_pull``; здесь это доменная ошибка. ``base`` может
        отсутствовать или быть ``None`` - ``review_pull`` заменяет его на
        ``{}``.
        """
        data = super().get_pull(repo, number)
        head = data.get("head")
        if (
            not isinstance(head, dict)
            or not isinstance(head.get("sha"), str)
            or not head.get("sha")
        ):
            raise mr.ReviewError(f"malformed PR payload for {repo}#{number}: head")
        base = data.get("base")
        if base is not None and not isinstance(base, dict):
            raise mr.ReviewError(f"malformed PR payload for {repo}#{number}: base")
        return data


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("repo")
    parser.add_argument("pr", type=int)
    parser.add_argument("--stream", default="")
    parser.add_argument("--fallback-streams", default="")
    parser.add_argument("--mode", default="auto", choices=("auto", "manual-channel"))
    parser.add_argument("--channel-id", default="")
    parser.add_argument("--head-sha", default="")
    parser.add_argument("--issue-repo", default="")
    parser.add_argument("--issue-number", type=int, default=0)
    args = parser.parse_args(argv)

    token = os.environ.get("GH_TOKEN", "").strip()
    if not token:
        print("local_precheck: GH_TOKEN is not set", file=sys.stderr)
        return 2
    if _invalid_token(token):
        # Значение токена не печатаем: сообщение нейтрально.
        print("local_precheck: invalid GH_TOKEN", file=sys.stderr)
        return 2
    gh = NoPublishGitHub(token)
    # Секреты, которые могут попасть в текст ошибки (эхо upstream, отладочная
    # строка LLM-клиента): редактируем все, не только GH_TOKEN.
    llm_keys = (
        os.environ.get("REVIEW_API_KEY", ""),
        os.environ.get("SUBQ_API_KEY", ""),
    )
    secrets = (gh.token, *llm_keys)
    try:
        result = mr.review_pull(
            gh,
            repo=args.repo,
            pr_number=args.pr,
            head_sha_hint=args.head_sha,
            review_api_key=llm_keys[0] or llm_keys[1],
            model=os.environ.get("REVIEW_MODEL", mr.DEFAULT_MODEL),
            stream=args.stream,
            fallback_streams=args.fallback_streams,
            requested_mode=args.mode,
            channel_id=args.channel_id,
            issue_repo=args.issue_repo,
            issue_number=args.issue_number,
            run_url="local://precheck",
        )
    except (
        mr.GitHubError,
        mr.ReviewError,
        TimeoutError,
        ConnectionError,
        http.client.HTTPException,
    ) as exc:
        # Доменные ошибки и транспортные сбои сети (TimeoutError и
        # ConnectionError - подклассы OSError, IncompleteRead -
        # http.client.HTTPException): один сжатый формат, без трейсбека.
        # Секреты никогда не печатаются. Записи перехвачены NoPublishGitHub,
        # поэтому ничего не опубликовано.
        message = _error_message(exc, *secrets)
        # «GitHub API error» - только для настоящего ответа GitHub API;
        # ReviewError мог прийти из LLM-маршрута, поэтому префикс нейтральный.
        prefix = (
            "GitHub API error"
            if isinstance(exc, mr.GitHubError)
            else "error"
        )
        print(f"local_precheck: {prefix}: {message}", file=sys.stderr)
        return 2
    except OSError as exc:
        # Прочий OSError - это локальный I/O-сбой (например, FileNotFoundError
        # из вспомогательного файла или subprocess), а не ответ GitHub API:
        # не маскируем его под сетевую ошибку, но формат и rc те же.
        message = _error_message(exc, *secrets)
        print(f"local_precheck: error: {message}", file=sys.stderr)
        return 2
    # NoPublishGitHub перехватывает все публикации, поэтому review_pull
    # доходит до конца и выставляет check_posted/comment_posted=true, хотя
    # ничего не отправлено. В локальном отчёте оба флага всегда false.
    result["check_posted"] = False
    result["comment_posted"] = False
    # Финальный JSON проходит ту же редакцию секретов, что и error-путь
    # (для текста без секретов _redact - no-op): secrets могут попасть в
    # result (например, error_detail из model_attempts).
    print(
        _safe_text(
            _redact(
                json.dumps(
                    {"result": result, "suppressed_publications": gh.suppressed},
                    ensure_ascii=False,
                    indent=2,
                ),
                *secrets,
            )
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
