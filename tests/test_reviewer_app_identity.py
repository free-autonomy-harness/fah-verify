"""Поведение scripts/reviewer_app_identity.py (offline, мок-HTTP).

Ключ генерируется openssl'ом (PyJWT/cryptography в requirements.txt нет),
подпись проверяется тем же openssl'ом. Сеть не нужна: urlopen подменяется
фабрикой, возвращающей заранее заданный JSON ответ.
"""
from __future__ import annotations

import base64
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "scripts", "reviewer_app_identity.py")

_spec = importlib.util.spec_from_file_location("reviewer_app_identity", SCRIPT)
identity = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = identity
_spec.loader.exec_module(identity)


class _FakeResponse:
    def __init__(self, body: bytes) -> None:
        self._body = body
        self.bytes_read = 0

    def read(self, size: int = -1) -> bytes:
        if size is None or size < 0:
            chunk = self._body
        else:
            chunk = self._body[:size]
        self.bytes_read += len(chunk)
        return chunk

    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, *args) -> bool:
        return False


def _opener(payload, captured: dict | None = None):
    def fake_open(request, timeout=None):
        if captured is not None:
            captured["url"] = request.full_url
            captured["method"] = request.get_method()
            captured["auth"] = request.get_header("Authorization")
            captured["timeout"] = timeout
        return _FakeResponse(json.dumps(payload).encode("utf-8"))

    return fake_open


def _gen_rsa_key() -> str:
    result = subprocess.run(
        ["openssl", "genpkey", "-algorithm", "RSA",
         "-pkeyopt", "rsa_keygen_bits:2048"],
        capture_output=True, check=True,
    )
    return result.stdout.decode("utf-8")


def _b64url_decode(part: str) -> bytes:
    return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))


class MintJwtTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.pem = _gen_rsa_key()

    def test_mint_rs256_header_payload_and_signature(self) -> None:
        token = identity.mint_jwt(self.pem, "424242", now=1_700_000_000)
        header_b64, payload_b64, signature_b64 = token.split(".")
        self.assertEqual(
            json.loads(_b64url_decode(header_b64)),
            {"alg": "RS256", "typ": "JWT"},
        )
        payload = json.loads(_b64url_decode(payload_b64))
        self.assertEqual(payload["iss"], "424242")
        self.assertLessEqual(payload["exp"] - payload["iat"], 600)

        signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
        signature = _b64url_decode(signature_b64)
        with tempfile.TemporaryDirectory() as tmp:
            key_path = os.path.join(tmp, "key.pem")
            pub_path = os.path.join(tmp, "pub.pem")
            sig_path = os.path.join(tmp, "sig.bin")
            with open(key_path, "w", encoding="utf-8") as handle:
                handle.write(self.pem)
            subprocess.run(
                ["openssl", "pkey", "-in", key_path, "-pubout", "-out", pub_path],
                capture_output=True, check=True,
            )
            with open(sig_path, "wb") as handle:
                handle.write(signature)
            verified = subprocess.run(
                ["openssl", "dgst", "-sha256", "-verify", pub_path,
                 "-signature", sig_path],
                input=signing_input, capture_output=True, check=False,
            )
        self.assertEqual(verified.returncode, 0, verified.stderr)
        self.assertIn(b"Verified OK", verified.stdout)

    def test_mint_accepts_escaped_newlines(self) -> None:
        escaped = self.pem.replace("\n", "\\n")
        token = identity.mint_jwt(escaped, "7", now=1_700_000_000)
        self.assertEqual(len(token.split(".")), 3)

    def test_mint_rejects_empty_inputs_and_bad_key(self) -> None:
        with self.assertRaises(identity.IdentityError):
            identity.mint_jwt("", "1")
        with self.assertRaises(identity.IdentityError):
            identity.mint_jwt(self.pem, "")
        with self.assertRaises(identity.IdentityError):
            identity.mint_jwt("not a pem", "1")


class VerifyAppIdTest(unittest.TestCase):
    def test_match_int_id_against_string_expected(self) -> None:
        captured: dict = {}
        ok = identity.verify_app_id(
            "424242", "fake-jwt", urlopen_fn=_opener({"id": 424242}, captured)
        )
        self.assertTrue(ok)
        self.assertEqual(captured["url"], "https://api.github.com/app")
        self.assertEqual(captured["method"], "GET")
        self.assertEqual(captured["auth"], "Bearer fake-jwt")

    def test_mismatch_and_missing_id_fail(self) -> None:
        self.assertFalse(
            identity.verify_app_id("1", "t", urlopen_fn=_opener({"id": 2}))
        )
        self.assertFalse(
            identity.verify_app_id("1", "t", urlopen_fn=_opener({"slug": "x"}))
        )
        self.assertFalse(
            identity.verify_app_id("1", "t", urlopen_fn=_opener(["id"]))
        )

    def test_empty_inputs_and_http_error_fail(self) -> None:
        self.assertFalse(identity.verify_app_id("", "t", urlopen_fn=_opener({"id": 1})))
        self.assertFalse(identity.verify_app_id("1", "", urlopen_fn=_opener({"id": 1})))

        def boom(request, timeout=None):
            raise OSError("network down")

        self.assertFalse(identity.verify_app_id("1", "t", urlopen_fn=boom))

    def test_non_json_body_fails(self) -> None:
        def bad_json(request, timeout=None):
            return _FakeResponse(b"<html>404</html>")

        self.assertFalse(identity.verify_app_id("1", "t", urlopen_fn=bad_json))

    def test_oversized_body_fails_without_reading_past_limit_plus_one(self) -> None:
        limit = identity.MAX_APP_RESPONSE_BYTES
        valid = json.dumps({"id": 424242}).encode("utf-8")
        # Хвостовые пробелы — валидный JSON: без границы ответ дал бы True.
        body = valid + b" " * (limit + 100)
        response = _FakeResponse(body)

        def oversized(request, timeout=None):
            return response

        self.assertFalse(
            identity.verify_app_id("424242", "t", urlopen_fn=oversized)
        )
        self.assertEqual(response.bytes_read, limit + 1)
        self.assertLess(response.bytes_read, len(body))

    def test_body_exactly_at_limit_with_valid_id_matches(self) -> None:
        limit = identity.MAX_APP_RESPONSE_BYTES
        valid = json.dumps({"id": 424242}).encode("utf-8")
        body = b" " * (limit - len(valid)) + valid
        self.assertEqual(len(body), limit)
        response = _FakeResponse(body)

        def at_limit(request, timeout=None):
            return response

        self.assertTrue(
            identity.verify_app_id("424242", "t", urlopen_fn=at_limit)
        )
        self.assertEqual(response.bytes_read, limit)

    def test_invalid_utf8_body_fails(self) -> None:
        self.assertFalse(
            identity.verify_app_id(
                "1",
                "t",
                urlopen_fn=lambda request, timeout=None: _FakeResponse(
                    b'{"id": 1, "slug": "\xff\xfe"}'
                ),
            )
        )

    def test_deeply_nested_json_fails_without_traceback(self) -> None:
        depth = 100_000
        body = b"[" * depth + b"]" * depth
        self.assertFalse(
            identity.verify_app_id(
                "1",
                "t",
                urlopen_fn=lambda request, timeout=None: _FakeResponse(body),
            )
        )


class MainTest(unittest.TestCase):
    def _run_main(self, env: dict) -> tuple[int, str, str]:
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True), \
                redirect_stdout(stdout), redirect_stderr(stderr):
            code = identity.main()
        return code, stdout.getvalue(), stderr.getvalue()

    def test_empty_env_is_mismatch_without_secrets(self) -> None:
        code, out, err = self._run_main({})
        self.assertEqual(code, 1)
        self.assertIn("mismatch", err)
        self.assertNotIn("match\n", out.replace("mismatch", ""))

    def test_match_and_mismatch_paths(self) -> None:
        pem = _gen_rsa_key()
        env = {"EXPECTED_APP_ID": "99", "APP_PRIVATE_KEY": pem}
        real_verify = identity.verify_app_id

        def fake_verify(expected, token, urlopen_fn=None):
            return real_verify(expected, token, urlopen_fn=_opener({"id": 99}))

        with mock.patch.object(identity, "verify_app_id", fake_verify):
            code, out, err = self._run_main(env)
        self.assertEqual(code, 0)
        self.assertIn("match", out)
        self.assertNotIn("99", out)
        self.assertNotIn(pem.splitlines()[1], out + err)

        with mock.patch.object(
            identity, "verify_app_id", lambda *a, **k: False
        ):
            code, out, err = self._run_main(env)
        self.assertEqual(code, 1)
        self.assertIn("mismatch", err)
        self.assertNotIn("99", err)


if __name__ == "__main__":
    unittest.main()
