"""Audit8: JSON bounds/форма и fail-closed источников секретов (свободные файлы)."""
from __future__ import annotations

import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts import freellmapi_redact  # noqa: E402
from scripts import node_vite  # noqa: E402
from scripts import stream_lease  # noqa: E402

SCRIPT = ROOT / "scripts" / "freellmapi_redact.py"


class _Body:
    def __init__(self, data: bytes) -> None:
        self.data = data

    def read(self, n: int = -1) -> bytes:
        return self.data

    def __enter__(self) -> "_Body":
        return self

    def __exit__(self, *exc: object) -> None:
        return None


class FreellmapiSourceShapeTest(unittest.TestCase):
    """Неожиданная форма config.json -- SourceUnavailable, а не AttributeError/тихий пропуск."""

    def _write_config(self, root: Path, raw: str) -> None:
        router = root / "router"
        router.mkdir()
        (router / "config.json").write_text(raw, encoding="utf-8")

    def test_non_dict_admin_is_fail_closed_not_attribute_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self._write_config(Path(tmp), json.dumps({"admin": "oops"}))
            with self.assertRaises(freellmapi_redact.SourceUnavailable):
                freellmapi_redact.named_secrets(
                    str(Path(tmp) / "router"), str(Path(tmp) / "absent.env")
                )

    def test_non_list_keys_is_fail_closed_not_silent_skip(self) -> None:
        # keys-словарь: раньше enumerate давал индексы и ключи терялись
        # молча (redact пропускал сырьё, --scan отвечал clean).
        with tempfile.TemporaryDirectory() as tmp:
            self._write_config(
                Path(tmp),
                json.dumps({"keys": {"k": {"key": "PROVIDER-SECRET-123"}}}),
            )
            with self.assertRaises(freellmapi_redact.SourceUnavailable):
                freellmapi_redact.named_secrets(
                    str(Path(tmp) / "router"), str(Path(tmp) / "absent.env")
                )

    def test_falsy_wrong_typed_admin_is_fail_closed(self) -> None:
        # [] и "" — falsy, но не объект admin: раньше `or {}` пропускал их молча.
        for bad in ([], "", 0, False):
            with self.subTest(admin=bad), tempfile.TemporaryDirectory() as tmp:
                self._write_config(Path(tmp), json.dumps({"admin": bad}))
                with self.assertRaises(freellmapi_redact.SourceUnavailable):
                    freellmapi_redact.named_secrets(
                        str(Path(tmp) / "router"), str(Path(tmp) / "absent.env")
                    )

    def test_falsy_wrong_typed_keys_is_fail_closed(self) -> None:
        # {} и "" — falsy, но не список keys: раньше `or []` пропускал их молча.
        for bad in ({}, "", 0, False):
            with self.subTest(keys=bad), tempfile.TemporaryDirectory() as tmp:
                self._write_config(Path(tmp), json.dumps({"keys": bad}))
                with self.assertRaises(freellmapi_redact.SourceUnavailable):
                    freellmapi_redact.named_secrets(
                        str(Path(tmp) / "router"), str(Path(tmp) / "absent.env")
                    )

    def test_null_admin_and_keys_are_empty_sections(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self._write_config(
                Path(tmp), json.dumps({"admin": None, "keys": None})
            )
            self.assertEqual(
                {
                    k: v
                    for k, v in freellmapi_redact.named_secrets(
                        str(Path(tmp) / "router"), str(Path(tmp) / "absent.env")
                    ).items()
                    if k in ("admin_password",) or k.startswith("config_key_")
                },
                {},
            )

    def test_cli_falsy_wrong_typed_keys_fails_closed_exit_2(self) -> None:
        for bad in ({}, ""):
            with self.subTest(keys=bad), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                self._write_config(root, json.dumps({"keys": bad}))
                proc = subprocess.run(
                    [
                        sys.executable,
                        str(SCRIPT),
                        str(root / "router"),
                        str(root / "absent.env"),
                    ],
                    input=b"payload",
                    capture_output=True,
                )
                self.assertEqual(proc.returncode, 2, proc.stderr)
                self.assertEqual(proc.stdout, b"")
                self.assertIn(b"fail-closed", proc.stderr)

    def test_huge_int_and_deep_nesting_are_source_unavailable(self) -> None:
        for raw in (
            '{"n": ' + "9" * 5000 + "}",
            "[" * 100000 + "]" * 100000,
        ):
            with self.subTest(raw=raw[:12]), tempfile.TemporaryDirectory() as tmp:
                self._write_config(Path(tmp), raw)
                with self.assertRaises(freellmapi_redact.SourceUnavailable):
                    freellmapi_redact.named_secrets(
                        str(Path(tmp) / "router"), str(Path(tmp) / "absent.env")
                    )

    def test_cli_non_dict_admin_fails_closed_without_raw_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write_config(root, json.dumps({"admin": "oops"}))
            proc = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPT),
                    str(root / "router"),
                    str(root / "absent.env"),
                ],
                input=b"payload",
                capture_output=True,
            )
            self.assertEqual(proc.returncode, 2, proc.stderr)
            self.assertEqual(proc.stdout, b"")
            self.assertIn(b"fail-closed", proc.stderr)


class StreamLeaseJsonBoundsTest(unittest.TestCase):
    """json.loads lease-ответа: huge-int/RecursionError -> StreamConfigError."""

    def test_huge_int_payload_is_stream_config_error(self) -> None:
        gh = stream_lease.LeaseGitHub("tok")
        body = b'{"id": ' + b"9" * 5000 + b"}"
        with mock.patch("urllib.request.urlopen", return_value=_Body(body)):
            with self.assertRaises(stream_lease.StreamConfigError):
                gh._request("GET", "/repos/x/y")

    def test_deep_nesting_payload_is_stream_config_error(self) -> None:
        gh = stream_lease.LeaseGitHub("tok")
        body = b"[" * 100000 + b"]" * 100000
        with mock.patch("urllib.request.urlopen", return_value=_Body(body)):
            with self.assertRaises(stream_lease.StreamConfigError):
                gh._request("GET", "/repos/x/y")


class NodeViteJsonBoundsTest(unittest.TestCase):
    """package.json: huge-int/RecursionError/кривые deps -> RuntimeError."""

    def _package(self, root: Path, raw: str) -> None:
        (root / "package.json").write_text(raw, encoding="utf-8")

    def test_huge_int_and_deep_nesting_are_runtime_error(self) -> None:
        for raw in (
            '{"dependencies": {"vite": "1"}, "n": ' + "9" * 5000 + "}",
            '{"dependencies": {"vite": "1"}, "x": '
            + "[" * 100000
            + "]" * 100000
            + "}",
        ):
            with self.subTest(raw=raw[:24]), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                self._package(root, raw)
                with self.assertRaises(RuntimeError):
                    node_vite.package_metadata(root)

    def test_non_object_dependencies_are_runtime_error(self) -> None:
        for raw in (
            '{"dependencies": "oops", "devDependencies": "x"}',
            '{"dependencies": ["vite"]}',
        ):
            with self.subTest(raw=raw), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                self._package(root, raw)
                with self.assertRaises(RuntimeError):
                    node_vite.package_metadata(root)

    def test_discover_checks_non_object_deps_is_runtime_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._package(
                root,
                json.dumps(
                    {
                        "scripts": {"typecheck": "tsc", "build": "vite build"},
                        "devDependencies": "oops",
                    }
                ),
            )
            (root / "package-lock.json").write_text("{}", encoding="utf-8")
            with self.assertRaises(RuntimeError):
                node_vite.discover_checks(root, "owner/app")


if __name__ == "__main__":
    unittest.main()
