"""Редакция логов FreeLLMAPI: значения секретов не переживают редакцию."""
from __future__ import annotations

import importlib.util
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "freellmapi_redact.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("freellmapi_redact_t", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _fake_sudo_dir(tmp: Path, exit_code: int = 1) -> Path:
    """Каталог с подставным sudo: детерминированно rc!=0 без реального sudo."""
    bin_dir = tmp / "fakebin"
    bin_dir.mkdir()
    sudo = bin_dir / "sudo"
    sudo.write_text(
        "#!/bin/sh\n"
        "echo 'sudo: a password is required' >&2\n"
        "exit %d\n" % exit_code,
        encoding="utf-8",
    )
    sudo.chmod(0o755)
    return bin_dir


def _env_with_fake_sudo(tmp: Path, sudo_rc: int = 1) -> dict:
    bin_dir = _fake_sudo_dir(tmp, sudo_rc)
    env = {**os.environ}
    env["PATH"] = "%s%s%s" % (bin_dir, os.pathsep, env.get("PATH", ""))
    return env


class FreeLLMAPIRedactTest(unittest.TestCase):
    SECRETS = (
        "admin-password-value",
        "provider-key-value",
        "router-upstream-value",
        "encryption-key-value",
    )

    def _run(self, base: Path, env_file: Path, payload: bytes, env: dict) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(SCRIPT), str(base), str(env_file)],
            input=payload,
            env=env,
            capture_output=True,
        )

    def test_redacts_env_config_and_env_file_values(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "router"
            base.mkdir()
            (base / "config.json").write_text(
                json.dumps(
                    {
                        "admin": {"password": "admin-password-value"},
                        "keys": [{"key": "router-upstream-value"}],
                    }
                ),
                encoding="utf-8",
            )
            env_file = Path(tmp) / "router.env"
            env_file.write_text(
                "ENCRYPTION_KEY=encryption-key-value\n", encoding="utf-8"
            )
            env = {**os.environ, "SOME_API_KEY_1": "provider-key-value"}
            payload = (
                b"admin-password-value provider-key-value "
                b"router-upstream-value encryption-key-value keep-me"
            )
            proc = self._run(base, env_file, payload, env)

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stderr, b"")
        self.assertIn(b"keep-me", proc.stdout)
        self.assertIn(b"[REDACTED]", proc.stdout)
        for secret in self.SECRETS:
            self.assertNotIn(secret.encode(), proc.stdout)

    def test_missing_files_pass_input_through(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc = self._run(
                Path(tmp) / "absent",
                Path(tmp) / "absent.env",
                b"payload",
                {**os.environ},
            )
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, b"payload")


class FreeLLMAPIRedactScanTest(unittest.TestCase):
    """Пост-скан артефакта (--scan): fail-closed, значения не печатаются."""

    SECRET = "provider-key-value"
    UNIFIED = "freellmapi-%s" % ("a" * 48)

    def _scan(
        self,
        artifact: Path,
        base: Path,
        env_file: Path,
        env: dict,
    ) -> subprocess.CompletedProcess:
        return subprocess.run(
            [
                sys.executable,
                str(SCRIPT),
                "--scan",
                str(artifact),
                str(base),
                str(env_file),
            ],
            env=env,
            capture_output=True,
        )

    def _fixture(self, tmp: Path) -> tuple[Path, Path, dict]:
        base = tmp / "router"
        base.mkdir()
        (base / "config.json").write_text(
            json.dumps(
                {
                    "admin": {"password": "admin-password-value"},
                    "keys": [{"key": "router-upstream-value"}],
                }
            ),
            encoding="utf-8",
        )
        env_file = tmp / "router.env"
        env_file.write_text(
            "ENCRYPTION_KEY=encryption-key-value\n", encoding="utf-8"
        )
        env = {**os.environ, "SOME_API_KEY_1": self.SECRET}
        return base, env_file, env

    def test_clean_artifact_exits_zero(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base, env_file, env = self._fixture(Path(tmp))
            out_dir = Path(tmp) / "out"
            out_dir.mkdir()
            log = out_dir / "freellmapi.log"
            log.write_text("router log: [REDACTED] keep-me", encoding="utf-8")
            proc = self._scan(out_dir, base, env_file, env)

            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn(b"keep-me", log.read_bytes())
            report = json.loads(
                (out_dir / "freellmapi-scan.json").read_text(encoding="utf-8")
            )
            self.assertEqual(report["hits"], [])
            # Значения секретов не печатаются ни в stdout, ни в stderr.
            for value in (self.SECRET, "admin-password-value",
                          "router-upstream-value", "encryption-key-value"):
                self.assertNotIn(
                    value.encode(), proc.stdout + proc.stderr
                )

    def test_leaked_secret_exits_one_without_printing_value(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base, env_file, env = self._fixture(Path(tmp))
            out_dir = Path(tmp) / "out"
            out_dir.mkdir()
            log = out_dir / "freellmapi.log"
            log.write_text("leak: %s keep-me" % self.SECRET, encoding="utf-8")
            proc = self._scan(out_dir, base, env_file, env)

            self.assertEqual(proc.returncode, 1)
            # Имя источника печатается, значение -- никогда.
            output = proc.stdout + proc.stderr
            self.assertIn(b"SOME_API_KEY_1", output)
            self.assertNotIn(self.SECRET.encode(), output)
            # Артефакт перезаписан редакцией, прочий текст не тронут.
            after = log.read_bytes()
            self.assertNotIn(self.SECRET.encode(), after)
            self.assertIn(b"[REDACTED]", after)
            self.assertIn(b"keep-me", after)
            report = json.loads(
                (out_dir / "freellmapi-scan.json").read_text(encoding="utf-8")
            )
            self.assertEqual(report["hits"], ["SOME_API_KEY_1"])

    def test_unified_key_pattern_detected_and_redacted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base, env_file, env = self._fixture(Path(tmp))
            out_dir = Path(tmp) / "out"
            out_dir.mkdir()
            log = out_dir / "freellmapi.log"
            log.write_text("key: %s end" % self.UNIFIED, encoding="utf-8")
            proc = self._scan(out_dir, base, env_file, env)

            self.assertEqual(proc.returncode, 1)
            self.assertIn(b"unified_key_pattern", proc.stdout + proc.stderr)
            after = log.read_bytes()
            self.assertNotIn(self.UNIFIED.encode(), after)
            self.assertIn(b"[REDACTED]", after)

    def test_scan_covers_every_file_in_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base, env_file, env = self._fixture(Path(tmp))
            out_dir = Path(tmp) / "out"
            out_dir.mkdir()
            (out_dir / "freellmapi.log").write_text("clean", encoding="utf-8")
            other = out_dir / "meta-review-result.json"
            other.write_text(
                '{"reasons": ["leak: %s"]}' % self.SECRET, encoding="utf-8"
            )
            proc = self._scan(out_dir, base, env_file, env)

            self.assertEqual(proc.returncode, 1)
            after = other.read_bytes()
            self.assertNotIn(self.SECRET.encode(), after)
            self.assertIn(b"[REDACTED]", after)
            report = json.loads(
                (out_dir / "freellmapi-scan.json").read_text(encoding="utf-8")
            )
            self.assertEqual(report["hits"], ["SOME_API_KEY_1"])

    def test_missing_artifact_is_clean(self) -> None:
        # Нет артефакта -- не находка: шаг Stop обязан проходить и без
        # лога (роутер мог не стартовать); fail-closed -- про находки.
        with tempfile.TemporaryDirectory() as tmp:
            base, env_file, env = self._fixture(Path(tmp))
            proc = self._scan(Path(tmp) / "absent", base, env_file, env)
        self.assertEqual(proc.returncode, 0)


class FreeLLMAPIRedactFailClosedTest(unittest.TestCase):
    """Нечитаемый существующий источник секретов -- fail-closed (exit 2).

    Модель боевого сбоя: config.json существует, но chmod 0 (uid 1000/600
    в workflow), а ``sudo -n cat`` не срабатывает (rc!=0 / нет пароля).
    Тогда ровно как в аудите: admin-password и config_key_* не должны
    молча выпасть из редакции, ни --scan, ни redact-режим не вправе
    назвать артефакт чистым или пропустить сырьё.
    """

    SECRET_ADMIN = "ADMIN-SECRET-XYZ"
    SECRET_PROVIDER = "PROVIDER-SECRET-123456"

    def _fixture(
        self, tmp: Path, config_mode: int = 0, sudo_rc: int = 1
    ) -> tuple[Path, Path, dict]:
        base = tmp / "router"
        base.mkdir()
        config = base / "config.json"
        config.write_text(
            json.dumps(
                {
                    "admin": {"password": self.SECRET_ADMIN},
                    "keys": [{"key": self.SECRET_PROVIDER}],
                }
            ),
            encoding="utf-8",
        )
        config.chmod(config_mode)
        env_file = tmp / "router.env"
        env_file.write_text(
            "ENCRYPTION_KEY=encryption-key-value\n", encoding="utf-8"
        )
        env = _env_with_fake_sudo(tmp, sudo_rc)
        return base, env_file, env

    def _unreadable_for_current_user(self, path: Path) -> bool:
        try:
            path.read_bytes()
        except OSError:
            return True
        return False

    def test_scan_unreadable_config_fails_closed_not_clean(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base, env_file, env = self._fixture(Path(tmp))
            if not self._unreadable_for_current_user(base / "config.json"):
                self.skipTest("running with privileges that ignore chmod 0")
            out_dir = Path(tmp) / "out"
            out_dir.mkdir()
            log = out_dir / "freellmapi.log"
            original = (
                "leak: %s and %s keep-me"
                % (self.SECRET_ADMIN, self.SECRET_PROVIDER)
            )
            log.write_text(original, encoding="utf-8")
            proc = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPT),
                    "--scan",
                    str(out_dir),
                    str(base),
                    str(env_file),
                ],
                env=env,
                capture_output=True,
            )

            self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
            output = proc.stdout + proc.stderr
            self.assertIn(b"fail-closed", output)
            self.assertNotIn(b"clean", proc.stdout.lower())
            # Значения секретов не печатаются.
            self.assertNotIn(self.SECRET_ADMIN.encode(), output)
            self.assertNotIn(self.SECRET_PROVIDER.encode(), output)
            # Отчёт не должен лгать {"hits": []} / утверждать чистоту.
            report = out_dir / "freellmapi-scan.json"
            if report.exists():
                self.assertNotEqual(
                    json.loads(report.read_text(encoding="utf-8")).get("hits"),
                    [],
                )

    def test_redact_unreadable_config_does_not_emit_raw(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base, env_file, env = self._fixture(Path(tmp))
            if not self._unreadable_for_current_user(base / "config.json"):
                self.skipTest("running with privileges that ignore chmod 0")
            payload = (
                b"admin=%s provider=%s keep-me"
                % (self.SECRET_ADMIN.encode(), self.SECRET_PROVIDER.encode())
            )
            proc = subprocess.run(
                [sys.executable, str(SCRIPT), str(base), str(env_file)],
                input=payload,
                env=env,
                capture_output=True,
            )

            self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
            self.assertIn(b"fail-closed", proc.stderr)
            # Сырьё не выпущено на stdout.
            self.assertEqual(proc.stdout, b"")
            self.assertNotIn(self.SECRET_ADMIN.encode(), proc.stdout)
            self.assertNotIn(self.SECRET_PROVIDER.encode(), proc.stdout)

    def test_redact_readable_config_still_redacts_bytewise(self) -> None:
        # Нормальный путь не сломан: читаемый config/env редактируются
        # байт-в-байт по значениям, прочий поток сохраняется.
        with tempfile.TemporaryDirectory() as tmp:
            base, env_file, env = self._fixture(Path(tmp), config_mode=0o600)
            payload = (
                b"line1: %s\nline2: %s\nline3: encryption-key-value\nkeep"
                % (self.SECRET_ADMIN.encode(), self.SECRET_PROVIDER.encode())
            )
            proc = subprocess.run(
                [sys.executable, str(SCRIPT), str(base), str(env_file)],
                input=payload,
                env=env,
                capture_output=True,
            )

            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(proc.stderr, b"")
            expected = (
                b"line1: [REDACTED]\nline2: [REDACTED]\nline3: [REDACTED]\nkeep"
            )
            self.assertEqual(proc.stdout, expected)

    def test_sudo_cat_has_timeout_and_timeout_is_fail_closed(self) -> None:
        mod = _load_module()
        with tempfile.TemporaryDirectory() as tmp:
            base, _env_file, _env = self._fixture(Path(tmp))
            if not self._unreadable_for_current_user(base / "config.json"):
                self.skipTest("running with privileges that ignore chmod 0")
            seen = {}

            def fake_run(argv, **kwargs):
                seen["argv"] = argv
                seen["timeout"] = kwargs.get("timeout")
                raise subprocess.TimeoutExpired(argv, kwargs.get("timeout"))

            with mock.patch.object(mod.subprocess, "run", side_effect=fake_run):
                with self.assertRaises(mod.SourceUnavailable) as ctx:
                    mod._read(str(base / "config.json"))
            self.assertEqual(seen["timeout"], 10)
            self.assertEqual(seen["argv"][0], "sudo")
            self.assertIn("TimeoutExpired", str(ctx.exception))

            # И rc!=0 от sudo тоже SourceUnavailable, а не "".
            with mock.patch.object(
                mod.subprocess,
                "run",
                return_value=subprocess.CompletedProcess(
                    ["sudo"], 1, "", "sudo: a password is required"
                ),
            ):
                with self.assertRaises(mod.SourceUnavailable):
                    mod._read(str(base / "config.json"))

    def test_invalid_json_config_is_fail_closed(self) -> None:
        # Существующий, но битый config -- тоже не «пустой источник».
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "router"
            base.mkdir()
            (base / "config.json").write_text("{not json", encoding="utf-8")
            env_file = Path(tmp) / "router.env"
            env_file.write_text("ENCRYPTION_KEY=k\n", encoding="utf-8")
            proc = subprocess.run(
                [sys.executable, str(SCRIPT), str(base), str(env_file)],
                input=b"payload",
                env={**os.environ},
                capture_output=True,
            )
            self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
            self.assertEqual(proc.stdout, b"")
            self.assertIn(b"fail-closed", proc.stderr)

    def test_missing_sources_still_pass_through(self) -> None:
        # Отсутствие файлов -- штатный пустой источник, не ошибка.
        mod = _load_module()
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "absent" / "config.json"
            self.assertEqual(mod._read(str(missing)), "")
            env_file = Path(tmp) / "absent.env"
            with mock.patch.dict(os.environ, {}, clear=True):
                named = mod.named_secrets(str(Path(tmp) / "absent"), str(env_file))
            self.assertEqual(named, {})


    def test_workflow_start_validates_sources_before_router(self) -> None:
        # Статическая проверка: Start проверяет источники редакции
        # fail-closed до docker run (иначе недоступный config.json
        # пропустит сырой лог в out/freellmapi.log).
        workflow = (ROOT / ".github" / "workflows" / "meta-review.yml").read_text(
            encoding="utf-8"
        )
        check = 'python3 scripts/freellmapi_redact.py "$DIR" "$ENV_FILE" </dev/null >/dev/null'
        self.assertIn(check, workflow)
        self.assertLess(workflow.index(check), workflow.index("docker run -d --name"))


class FreeLLMAPIRedactBoundedReadTest(unittest.TestCase):
    """Bounded чтение артефакта/источников секретов: oversize/симлинк — fail-closed."""

    SCAN = "provider-key-value"

    def _fixture(self, tmp: Path) -> tuple[Path, Path, dict]:
        base = tmp / "router"
        base.mkdir()
        (base / "config.json").write_text(
            json.dumps({"admin": {"password": "admin-password-value"}}),
            encoding="utf-8",
        )
        env_file = tmp / "router.env"
        env_file.write_text("ENCRYPTION_KEY=encryption-key-value\n", encoding="utf-8")
        env = {**os.environ, "SOME_API_KEY_1": self.SCAN}
        return base, env_file, env

    def _scan(self, artifact: Path, base: Path, env_file: Path, env: dict):
        return subprocess.run(
            [sys.executable, str(SCRIPT), "--scan", str(artifact),
             str(base), str(env_file)],
            env=env, capture_output=True,
        )

    def test_oversized_artifact_fails_closed_exit_2(self) -> None:
        mod = _load_module()
        with tempfile.TemporaryDirectory() as tmp:
            base, env_file, env = self._fixture(Path(tmp))
            log = Path(tmp) / "out" / "freellmapi.log"
            log.parent.mkdir()
            with log.open("wb") as fh:
                fh.write(b"clean")
                fh.truncate(mod.MAX_ARTIFACT_BYTES + 1)
            proc = self._scan(log.parent, base, env_file, env)
            self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
            self.assertNotIn(b"clean", proc.stdout)
            # Значения секретов не напечатаны.
            self.assertNotIn(self.SCAN.encode(), proc.stdout + proc.stderr)

    def test_artifact_exactly_at_limit_is_scanned(self) -> None:
        mod = _load_module()
        with tempfile.TemporaryDirectory() as tmp:
            base, env_file, env = self._fixture(Path(tmp))
            out = Path(tmp) / "out"
            out.mkdir()
            log = out / "freellmapi.log"
            body = b"clean keep-me "
            log.write_bytes(body + b"x" * (mod.MAX_ARTIFACT_BYTES - len(body)))
            self.assertEqual(log.stat().st_size, mod.MAX_ARTIFACT_BYTES)
            proc = self._scan(out, base, env_file, env)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn(b"keep-me", log.read_bytes())

    def test_symlink_artifact_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base, env_file, env = self._fixture(Path(tmp))
            outside = Path(tmp) / "outside.log"
            outside.write_text("leak %s" % self.SCAN, encoding="utf-8")
            out = Path(tmp) / "out"
            out.mkdir()
            link = out / "freellmapi.log"
            try:
                link.symlink_to(outside)
            except (OSError, NotImplementedError):
                self.skipTest("symlinks are not supported on this platform")
            proc = self._scan(out, base, env_file, env)
            self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
            self.assertIn(self.SCAN, outside.read_text(encoding="utf-8"))

    def test_oversized_config_source_fails_closed(self) -> None:
        mod = _load_module()
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "router"
            base.mkdir()
            cfg = base / "config.json"
            with cfg.open("wb") as fh:
                fh.write(b'{"admin": {"password": "x"}}')
                fh.truncate(mod.MAX_SOURCE_BYTES + 1)
            with self.assertRaises(mod.SourceUnavailable):
                mod.named_secrets(str(base), str(Path(tmp) / "absent.env"))

if __name__ == "__main__":
    unittest.main()
