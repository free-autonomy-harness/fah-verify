"""Identity-check reviewer App: JWT (RS256) -> GET /app -> сверка id.

GitHub App JWT минтится подписью RS256 приватным ключом reviewer App.
Зависимостей вне stdlib нет: подпись делает `openssl dgst -sha256 -sign`
(доступен в стандартном runner-образе), PyJWT/cryptography в
requirements.txt отсутствуют, а отдельные зависимости ради одного шага
не тащим. Preflight workflow уже гарантировал selected id == ожидаемому,
поэтому ожидаемый id используется и как `iss` JWT, и как эталон сверки.

Fail-closed: пустой ввод, ошибка подписи, ошибка HTTP, не-JSON ответ,
отсутствие/несовпадение `id` — всё возвращает mismatch и код 1. В лог
попадают только постоянные строки match/mismatch: ни id, ни ключ, ни
JWT, ни payload не печатаются.
"""
from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request

APP_URL = "https://api.github.com/app"


def _origin(url: str) -> tuple[str, str, int | None]:
    try:
        parts = urllib.parse.urlsplit(url)
        port = parts.port
    except ValueError:
        return ("", "", None)
    scheme = parts.scheme.lower()
    if port is None:
        if scheme == "https":
            port = 443
        elif scheme == "http":
            port = 80
    return (scheme, (parts.hostname or "").lower(), port)


class _SameOriginRedirectHandler(urllib.request.HTTPRedirectHandler):
    """GET /app с JWT: cross-origin редирект не должен уносить Bearer."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        if _origin(resolved) != _origin(req.full_url):
            return None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_HTTP_OPENER = urllib.request.build_opener(_SameOriginRedirectHandler())
_STDLIB_URLOPEN = urllib.request.urlopen
# Граница чтения тела ответа GET /app (защита от unbounded read()).
# Выровнена с MAX_RESPONSE_BYTES из scripts/stream_lease.py (4 MiB на
# успешный JSON-ответ GitHub API): сам /app — маленький объект, но лимит
# не даёт враждебному/сломанному ответу разрастись в памяти. Читаем
# максимум limit + 1 байт; превышение трактуется как mismatch (return False).
MAX_APP_RESPONSE_BYTES = 4 * 1024 * 1024


class IdentityError(Exception):
    """Ошибка выпуска JWT (причина наружу не выходит)."""


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _normalize_pem(private_key_pem: str) -> str:
    pem = private_key_pem.strip()
    # Секрет мог сохраниться с экранированными \n вместо переводов строк.
    if "\\n" in pem and "\n" not in pem:
        pem = pem.replace("\\n", "\n")
    return pem


def mint_jwt(private_key_pem: str, app_id: str, now: int | None = None) -> str:
    """RS256 JWT для GitHub App: iss=app_id, iat в прошлом (clock skew),
    exp не позже 10 минут от iat (лимит GitHub)."""
    app_id = (app_id or "").strip()
    pem = _normalize_pem(private_key_pem or "")
    if not app_id or not pem:
        raise IdentityError("empty input")
    moment = int(time.time()) if now is None else int(now)
    header = {"alg": "RS256", "typ": "JWT"}
    payload = {"iat": moment - 60, "exp": moment + 480, "iss": app_id}
    signing_input = ".".join(
        _b64url(json.dumps(part, separators=(",", ":")).encode("utf-8"))
        for part in (header, payload)
    ).encode("ascii")
    with tempfile.TemporaryDirectory() as tmp:
        key_path = os.path.join(tmp, "key.pem")
        fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(pem)
                if not pem.endswith("\n"):
                    handle.write("\n")
            result = subprocess.run(
                ["openssl", "dgst", "-sha256", "-sign", key_path],
                input=signing_input,
                capture_output=True,
                check=False,
            )
        except OSError as exc:
            raise IdentityError("openssl unavailable") from exc
    if result.returncode != 0 or not result.stdout:
        raise IdentityError("signing failed")
    return signing_input.decode("ascii") + "." + _b64url(result.stdout)


def verify_app_id(expected_app_id: str, jwt_token: str, urlopen_fn=None) -> bool:
    """GET /app с JWT; True только при точном совпадении id с ожидаемым."""
    expected = (expected_app_id or "").strip()
    token = (jwt_token or "").strip()
    if not expected or not token:
        return False
    if urlopen_fn is not None:
        opener = urlopen_fn
    elif urllib.request.urlopen is not _STDLIB_URLOPEN:
        opener = urllib.request.urlopen
    else:
        opener = _HTTP_OPENER.open
    request = urllib.request.Request(
        APP_URL,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "User-Agent": "harness-meta-review/1.0",
            "X-GitHub-Api-Version": "2022-11-28",
        },
        method="GET",
    )
    try:
        with opener(request, timeout=30) as response:
            raw = response.read(MAX_APP_RESPONSE_BYTES + 1)
            if len(raw) > MAX_APP_RESPONSE_BYTES:
                return False
            payload = json.loads(raw.decode("utf-8"))
    except Exception:
        return False
    if not isinstance(payload, dict):
        return False
    actual = payload.get("id")
    if actual is None or isinstance(actual, bool):
        return False
    return str(actual) == expected


def main() -> int:
    expected = os.environ.get("EXPECTED_APP_ID", "")
    private_key = os.environ.get("APP_PRIVATE_KEY", "")
    try:
        jwt_token = mint_jwt(private_key, expected)
    except IdentityError:
        print("reviewer App identity: mismatch", file=sys.stderr)
        return 1
    if not verify_app_id(expected, jwt_token):
        print("reviewer App identity: mismatch", file=sys.stderr)
        return 1
    print("reviewer App identity: match")
    return 0


if __name__ == "__main__":
    sys.exit(main())
