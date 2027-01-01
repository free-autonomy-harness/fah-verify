"""Контракт scripts/verify.py: prepare / run-checks / post-status (H2).

Код target'а исполняется только в run-checks, где нет TARGET_TOKEN; head SHA
передаётся файлом (metadata.json), а не argv/env процесса проверок.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts import verify  # noqa: E402

OWNER = "free-autonomy-harness"
REPO = f"{OWNER}/fah-target"
HEAD_SHA = "a" * 40


def git(args: list[str], cwd: Path) -> str:
    proc = subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", *args],
        cwd=str(cwd),
        text=True,
        capture_output=True,
        check=True,
    )
    return proc.stdout.strip()


def git_diff(cwd: Path) -> str:
    # Полный stdout без strip: у патча важен завершающий перевод строки.
    proc = subprocess.run(
        ["git", "diff"], cwd=str(cwd), text=True, capture_output=True, check=True
    )
    return proc.stdout


class TargetOrigin:
    """Локальный bare-репозиторий вместо https://github.com/<repo>.git."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.seed = root / "seed"
        self.origin = root / "origin.git"
        self.seed.mkdir()
        git(["init", "-q"], self.seed)
        (self.seed / "README.md").write_text("target\n")
        (self.seed / "app.py").write_text("VALUE = 1\n")
        (self.seed / "harness-state.json").write_text('{"n": 1}\n')
        git(["add", "-A"], self.seed)
        git(["commit", "-qm", "one"], self.seed)
        (self.seed / "app.py").write_text("VALUE = 2\n")
        git(["commit", "-qam", "two"], self.seed)
        (self.seed / "app.py").write_text("VALUE = 3\n")
        git(["commit", "-qam", "three"], self.seed)
        self.base = git(["rev-parse", "HEAD"], self.seed)
        git(["clone", "-q", "--bare", str(self.seed), str(self.origin)], root)
        self.config = root / "gitconfig"
        self.config.write_text(
            "[url \"file://%s\"]\n    insteadOf = https://github.com/%s.git\n"
            % (self.origin, REPO)
        )
        # Патч, который реально меняет app.py.
        (self.seed / "app.py").write_text("VALUE = 4\n")
        self.patch = git_diff(self.seed)
        git(["checkout", "--", "app.py"], self.seed)

    def env(self) -> dict[str, str]:
        return {
            "GIT_CONFIG_GLOBAL": str(self.config),
            "GIT_CONFIG_SYSTEM": os.devnull,
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@t",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@t",
        }


class VerifyPrepareTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.origin = TargetOrigin(self.root)
        self.artifact = self.root / "artifact"
        self.artifact.mkdir()
        (self.artifact / "meta.json").write_text(
            json.dumps({"base_sha": self.origin.base})
        )
        (self.artifact / "patch.diff").write_text(self.origin.patch)
        self.prepared = self.root / "prepared"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def prepare(self, **overrides) -> dict:
        kwargs = dict(
            artifact_dir=self.artifact,
            target="core",
            target_repo=REPO,
            prepared_dir=self.prepared,
            head_sha=HEAD_SHA,
            token="test-token",
        )
        kwargs.update(overrides)
        with mock.patch.dict(os.environ, self.origin.env(), clear=False):
            return verify.prepare_target(**kwargs)

    def test_prepare_shallow_checkout_patch_and_private_metadata(self) -> None:
        metadata = self.prepare()
        self.assertEqual(metadata["base_sha"], self.origin.base)
        self.assertEqual(metadata["head_sha"], HEAD_SHA)
        self.assertEqual(metadata["target_repo"], REPO)
        work = self.prepared / metadata["work_dir"]
        self.assertTrue(work.is_dir())
        # L8: workdir создан mkdtemp внутри prepared, а не предсказуемым путём.
        self.assertTrue(work.name.startswith("fah-verify-target-"))
        self.assertEqual(work.parent, self.prepared.resolve())
        # L9: shallow init+fetch, не полный clone.
        self.assertEqual(
            git(["rev-parse", "--is-shallow-repository"], work), "true"
        )
        self.assertEqual(git(["rev-list", "--count", "HEAD"], work), "1")
        # Патч применён в индекс и worktree.
        self.assertEqual((work / "app.py").read_text(), "VALUE = 4\n")
        staged = git(["diff", "--cached", "--name-only"], work)
        self.assertIn("app.py", staged)
        # metadata с правами 0600.
        meta_path = self.prepared / verify.METADATA_FILE
        self.assertEqual(meta_path.stat().st_mode & 0o777, 0o600)

    def test_prepare_rejects_patch_that_changes_nothing(self) -> None:
        # L12: единственное изменение — исключённый harness-state.json.
        (self.artifact / "patch.diff").write_text(
            "diff --git a/harness-state.json b/harness-state.json\n"
            "--- a/harness-state.json\n"
            "+++ b/harness-state.json\n"
            "@@ -1 +1 @@\n"
            '-{"n": 1}\n'
            '+{"n": 2}\n'
        )
        with self.assertRaisesRegex(RuntimeError, "changed nothing"):
            self.prepare()

    def test_prepare_requires_token(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "TARGET_TOKEN"):
            self.prepare(token="")

    def test_prepare_requires_exact_head_sha(self) -> None:
        for bad in ("", "abc", "A" * 40, HEAD_SHA + "b"):
            with self.subTest(sha=bad):
                with self.assertRaisesRegex(RuntimeError, "head_sha"):
                    self.prepare(head_sha=bad)

    def test_prepare_ref_mode_skips_patch(self) -> None:
        # Ref-режим проверяет уже запушенный head: берём реальный SHA origin'а.
        metadata = self.prepare(skip_patch=True, head_sha=self.origin.base)
        self.assertEqual(metadata["run_mode"], "ref")
        self.assertEqual(metadata["base_sha"], self.origin.base)
        work = self.prepared / metadata["work_dir"]
        self.assertEqual((work / "app.py").read_text(), "VALUE = 3\n")


class TargetRepoNormalizationTest(unittest.TestCase):
    def test_bare_name_is_normalized_with_owner(self) -> None:
        self.assertEqual(
            verify.normalize_target_repo("fah-target", default_owner=OWNER),
            REPO,
        )
        self.assertEqual(verify.normalize_target_repo(REPO), REPO)

    def test_bare_name_without_owner_is_rejected(self) -> None:
        with mock.patch.dict(os.environ, {"GITHUB_REPOSITORY_OWNER": ""}):
            with self.assertRaisesRegex(RuntimeError, "owner is unknown"):
                verify.normalize_target_repo("fah-target")

    def test_invalid_names_are_rejected(self) -> None:
        for bad in ("", "a/b/c", "owner/../x", "a b/c", "o/n\nx", "o//n"):
            with self.subTest(repo=bad):
                with self.assertRaises(RuntimeError):
                    verify.normalize_target_repo(bad, default_owner=OWNER)


class ArgvAuthRedactTest(unittest.TestCase):
    """F1: RuntimeError от run() не печатает auth-argv (extraheader/AUTHORIZATION).

    git-команды с auth строятся как ["git", *git_auth_args(token), ...]:
    cmd[:3] целиком попадает в сообщение, base64 — это токен.
    """

    def test_auth_argv_failure_is_redacted(self) -> None:
        token = "tok-" + "A" * 36
        auth = verify.git_auth_args(token)
        cmd = ["git", *auth, "-C", "x", "fetch", "--depth=1", "origin", "deadbeef"]
        with self.assertRaises(RuntimeError) as ctx:
            verify.run(cmd, check=True)
        msg = str(ctx.exception)
        self.assertIn("[REDACTED]", msg)
        for secret in ("extraheader", "EXTRAHEADER", "AUTHORIZATION", "authorization"):
            self.assertNotIn(secret, msg)
        self.assertNotIn(token, msg)
        # base64-блок не просочился даже частично
        base64_block = auth[1].split("basic ", 1)[1]
        self.assertNotIn(base64_block[:20], msg)

    def test_case_variants_are_redacted(self) -> None:
        for marker in (
            "http.https://github.com/.extraheader=AUTHORIZATION: basic Zm9v",
            "EXTRAHEADER=AUTHORIZATION: basic Zm9v",
        ):
            with self.subTest(marker=marker[:20]):
                with self.assertRaises(RuntimeError) as ctx:
                    verify.run(["git", "-c", marker, "fetch"], check=True)
                msg = str(ctx.exception)
                self.assertIn("[REDACTED]", msg)
                self.assertNotIn("basic", msg)

    def test_plain_failure_message_is_preserved(self) -> None:
        # Не-auth команды печатаются как раньше: имя + первые элементы argv.
        with self.assertRaises(RuntimeError) as ctx:
            verify.run(["false", "arg1", "arg2", "arg3"], check=True)
        msg = str(ctx.exception)
        self.assertIn("command failed (1): false arg1 arg2", msg)
        self.assertNotIn("[REDACTED]", msg)

    def test_short_plain_command_failure_message(self) -> None:
        with self.assertRaises(RuntimeError) as ctx:
            verify.run(["sh", "-c", "exit 3"], check=True)
        msg = str(ctx.exception)
        self.assertIn("command failed (3): sh -c exit", msg)
        self.assertNotIn("[REDACTED]", msg)


class ProcessGroupTimeoutTest(unittest.TestCase):
    def test_timeout_kills_whole_process_group(self) -> None:
        # M6: timeout убивает не только bash, но и потомков (npm/node и т.п.).
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "HOME": tmp,
                "LANG": "C.UTF-8",
                "CI": "1",
            }
            started = time.monotonic()
            ok, detail = verify.run_check(
                "sleep 60 & echo $! > child.pid; wait",
                cwd=root,
                env=env,
                timeout=1,
            )
            elapsed = time.monotonic() - started
            self.assertFalse(ok)
            self.assertIn("timeout", detail)
            self.assertIn("process group killed", detail)
            self.assertLess(elapsed, 20, "timeout не должен ждать потомков")
            child = int((root / "child.pid").read_text().strip())
            for _ in range(50):
                if not Path(f"/proc/{child}").exists():
                    break
                time.sleep(0.1)
            self.assertFalse(
                Path(f"/proc/{child}").exists(),
                "потомок пережил timeout: process group не убит",
            )

    def test_success_and_failure_details(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": tmp}
            ok, detail = verify.run_check("true", cwd=Path(tmp), env=env, timeout=30)
            self.assertTrue(ok)
            self.assertEqual(detail, "")
            ok, detail = verify.run_check(
                "echo boom >&2; exit 7", cwd=Path(tmp), env=env, timeout=30
            )
            self.assertFalse(ok)
            self.assertIn("boom", detail)


class IsolationAndBackgroundP1Test(unittest.TestCase):
    """P1 аудита post-merge: shared HOME, bash -lc, фоновые потомки, helper'ы."""

    def test_check_env_uses_isolated_home_not_runner_home(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            real_home = Path(tmp) / "real-home"
            real_home.mkdir()
            (real_home / ".bash_profile").write_text("grep() { return 1; }\n")
            with mock.patch.dict(os.environ, {"HOME": str(real_home)}):
                env = verify._check_env("t")
            try:
                self.assertNotEqual(env["HOME"], str(real_home))
                self.assertNotEqual(env["HOME"], os.environ["HOME"])
                self.assertTrue(Path(env["HOME"]).is_dir())
            finally:
                import shutil

                shutil.rmtree(env["HOME"], ignore_errors=True)

    def test_bash_profile_hijack_does_not_hide_secret(self) -> None:
        from scripts import profiles

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            (root / "app.py").write_text('NVIDIA_API_KEY = "nvapi-abcdef1234567890"\n')
            git(["init", "-q"], root)
            git(["add", "-A"], root)
            # Изолированный HOME с враждебным .bash_profile (как после тестов).
            home = Path(tmp) / "home"
            home.mkdir()
            (home / ".bash_profile").write_text(
                "grep() { return 1; }\n"
                "git() { return 0; }\n"
            )
            env = verify._check_env("t", home=home)
            self.assertEqual(env["HOME"], str(home))
            ok, detail = verify.run_check(
                profiles._secrets_run(profiles.SECRETS_ERE),
                cwd=root,
                env=env,
                timeout=30,
            )
            self.assertFalse(ok, "секрет должен ловиться, а не скрываться .bash_profile")
            self.assertIn("hardcoded secret found", detail)

    def test_background_child_killed_after_successful_check(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "HOME": tmp,
                "LANG": "C.UTF-8",
                "CI": "1",
            }
            ok, detail = verify.run_check(
                "(sleep 0.4; touch marker) >/dev/null 2>&1 & echo $! > child.pid",
                cwd=root,
                env=env,
                timeout=10,
            )
            self.assertTrue(ok, detail)
            child = int((root / "child.pid").read_text().strip())
            time.sleep(0.9)
            self.assertFalse(
                (root / "marker").exists(),
                "фоновый потомок пережил успешный check и дописал маркер",
            )
            self.assertFalse(Path(f"/proc/{child}").exists())

    def test_modified_helper_file_is_detected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            helper = Path(tmp) / "static_site.py"
            helper.write_text("print('original')\n")
            with mock.patch.object(verify, "_TRUSTED_HELPER_FILES", (helper,)), \
                    mock.patch.object(
                        verify,
                        "_INITIAL_HELPER_DIGESTS",
                        {str(helper): verify.hashlib.sha256(helper.read_bytes()).hexdigest()},
                    ):
                self.assertEqual(verify._tampered_helpers(), [])
                helper.write_text("print('tampered')\n")
                self.assertEqual(verify._tampered_helpers(), [str(helper)])


class EmptyTestRunTest(unittest.TestCase):
    """Пустой прогон тестов = failure, даже при коде возврата 0."""

    def _env(self, home: str) -> dict[str, str]:
        return {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": home}

    def test_zero_test_unittest_run_is_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "tests").mkdir()
            ok, detail = verify.run_check(
                "python3 -m unittest discover -s tests -q",
                cwd=root,
                env=self._env(tmp),
                timeout=60,
            )
            # Новый Python возвращает 5 («NO TESTS RAN»), старый или другой
            # раннер может вернуть 0: failure обязателен в обоих случаях.
            self.assertFalse(ok, "Ran 0 tests должен быть failure")
            self.assertTrue(
                "Ran 0 tests" in detail or "NO TESTS RAN" in detail, detail
            )

    def test_zero_tests_marker_with_zero_exit_is_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ok, detail = verify.run_check(
                "echo 'Ran 0 tests in 0.000s' >&2; exit 0",
                cwd=Path(tmp),
                env=self._env(tmp),
                timeout=30,
            )
            self.assertFalse(ok, "exit 0 + Ran 0 tests не должен быть ok")
            self.assertIn("empty test run", detail)
            self.assertIn("Ran 0 tests", detail)

    def test_non_empty_unittest_run_is_ok(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tests = root / "tests"
            tests.mkdir()
            (tests / "test_ok.py").write_text(
                "import unittest\n"
                "class T(unittest.TestCase):\n"
                "    def test_ok(self):\n"
                "        self.assertTrue(True)\n"
            )
            ok, detail = verify.run_check(
                "python3 -m unittest discover -s tests -q",
                cwd=root,
                env=self._env(tmp),
                timeout=60,
            )
            self.assertTrue(ok, detail)
            self.assertEqual(detail, "")


class RunChecksTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.origin = TargetOrigin(self.root)
        self.artifact = self.root / "artifact"
        self.artifact.mkdir()
        (self.artifact / "meta.json").write_text(
            json.dumps({"base_sha": self.origin.base})
        )
        (self.artifact / "patch.diff").write_text(self.origin.patch)
        self.prepared = self.root / "prepared"
        with mock.patch.dict(os.environ, self.origin.env(), clear=False):
            verify.prepare_target(
                artifact_dir=self.artifact,
                target="t",
                target_repo=REPO,
                prepared_dir=self.prepared,
                head_sha=HEAD_SHA,
                token="test-token",
            )
        self.checks = self.root / "checks.yml"
        self.checks.write_text(
            "targets:\n"
            "  t:\n"
            "    - name: first\n"
            "      run: 'true'\n"
            "      timeout_seconds: 30\n"
            "    - name: second\n"
            "      run: 'test -f app.py'\n"
            "      timeout_seconds: 30\n"
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_checks_run_without_token_and_report_head_sha(self) -> None:
        # H2: в окружении проверок нет токена/head SHA/output-файлов.
        env = verify._check_env("t")
        for forbidden in ("TARGET_TOKEN", "HEAD_SHA", "GITHUB_OUTPUT",
                          "GITHUB_STEP_SUMMARY", "GH_TOKEN"):
            self.assertNotIn(forbidden, env)
        report = verify.run_target_checks(
            prepared_dir=self.prepared, checks_path=self.checks
        )
        self.assertTrue(report["ok"])
        self.assertEqual(report["head_sha"], HEAD_SHA)
        self.assertEqual(report["target_repo"], REPO)
        self.assertEqual([c["name"] for c in report["checks"]], ["first", "second"])
        # Отчёт записан в prepared и содержит только результат, не токен.
        saved = json.loads((self.prepared / verify.REPORT_FILE).read_text())
        self.assertNotIn("test-token", json.dumps(saved))

    def test_failed_check_makes_report_not_ok(self) -> None:
        self.checks.write_text(
            "targets:\n  t:\n    - name: boom\n      run: 'exit 3'\n"
        )
        report = verify.run_target_checks(
            prepared_dir=self.prepared, checks_path=self.checks
        )
        self.assertFalse(report["ok"])
        self.assertEqual(report["checks"][0]["name"], "boom")

    def test_global_budget_stops_chain(self) -> None:
        # M2: общий deadline ограничивает сумму проверок, а не только каждую.
        self.checks.write_text(
            "targets:\n"
            "  t:\n"
            "    - name: slow\n"
            "      run: 'sleep 30'\n"
            "      timeout_seconds: 600\n"
            "    - name: never\n"
            "      run: 'true'\n"
        )
        started = time.monotonic()
        report = verify.run_target_checks(
            prepared_dir=self.prepared,
            checks_path=self.checks,
            budget_seconds=2,
        )
        elapsed = time.monotonic() - started
        self.assertFalse(report["ok"])
        self.assertLess(elapsed, 20)
        names = [c["name"] for c in report["checks"]]
        self.assertIn("verify-deadline", names)
        self.assertNotIn("never", names)

    def test_index_tampering_during_checks_is_detected(self) -> None:
        # Тест target'а переписал app.py и переиндексировал — индекс изменился.
        self.checks.write_text(
            "targets:\n  t:\n    - name: hide\n"
            "      run: 'echo CLEAN > app.py && git add app.py && true'\n"
            "      timeout_seconds: 30\n"
        )
        report = verify.run_target_checks(
            prepared_dir=self.prepared, checks_path=self.checks
        )
        self.assertFalse(report["ok"])
        names = [c["name"] for c in report["checks"]]
        self.assertIn("verify-index-integrity", names)

    def test_bash_profile_left_in_isolated_home_cannot_poison_later_checks(self) -> None:
        # Первая проверка пишет ~/.bash_profile; вторая должна работать
        # обычным bash, а не подменённым grep/git.
        self.checks.write_text(
            "targets:\n  t:\n"
            "    - name: leave-profile\n"
            "      run: 'printf \"grep() { return 1; }\\n\" > \"$HOME/.bash_profile\"; echo hi | grep hi'\n"
            "      timeout_seconds: 30\n"
            "    - name: uses-grep\n"
            "      run: 'echo hi | grep -q hi'\n"
            "      timeout_seconds: 30\n"
        )
        report = verify.run_target_checks(
            prepared_dir=self.prepared, checks_path=self.checks
        )
        self.assertTrue(report["ok"], report)

    def test_helper_tampering_during_checks_is_detected(self) -> None:
        helper = self.root / "static_site.py"
        helper.write_text("print('original')\n")
        digest = verify.hashlib.sha256(helper.read_bytes()).hexdigest()
        self.checks.write_text(
            "targets:\n  t:\n    - name: tamper\n"
            f"      run: 'echo tampered > {helper}'\n"
            "      timeout_seconds: 30\n"
        )
        with mock.patch.object(verify, "_TRUSTED_HELPER_FILES", (helper,)), \
                mock.patch.object(verify, "_INITIAL_HELPER_DIGESTS", {str(helper): digest}):
            report = verify.run_target_checks(
                prepared_dir=self.prepared, checks_path=self.checks
            )
        self.assertFalse(report["ok"])
        names = [c["name"] for c in report["checks"]]
        self.assertIn("verify-helpers-integrity", names)

    def test_missing_metadata_is_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(RuntimeError, "metadata"):
                verify.run_target_checks(
                    prepared_dir=Path(tmp), checks_path=self.checks
                )


class PostStatusTest(unittest.TestCase):
    def _capture(self):
        captured: dict = {}

        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return None

            def read(self) -> bytes:
                return b"{}"

        def fake_urlopen(req, timeout=0):
            captured["url"] = req.full_url
            captured["payload"] = json.loads(req.data)
            return Response()

        return captured, fake_urlopen

    def _report(self, tmp: str, **overrides) -> Path:
        payload = {
            "ok": True,
            "head_sha": HEAD_SHA,
            "target_repo": REPO,
            "checks": [{"name": "x", "ok": True}],
        }
        payload.update(overrides)
        path = Path(tmp) / "report.json"
        path.write_text(json.dumps(payload))
        return path

    def test_report_drives_success_status(self) -> None:
        captured, fake = self._capture()
        with tempfile.TemporaryDirectory() as tmp:
            report = self._report(tmp)
            with mock.patch("urllib.request.urlopen", fake):
                self.assertTrue(
                    verify.post_verify_status(
                        report_path=report,
                        token="tok",
                        fallback_head_sha=HEAD_SHA,
                        fallback_target_repo=REPO,
                        checks_result="success",
                    )
                )
        self.assertEqual(
            captured["url"], f"https://api.github.com/repos/{REPO}/statuses/{HEAD_SHA}"
        )
        self.assertEqual(captured["payload"]["state"], "success")
        self.assertEqual(captured["payload"]["context"], "external/verify")

    def test_checks_job_failed_with_forged_success_report_is_failure(self) -> None:
        # БЛОКЕР H2: отчёт создан в недоверенном checks job. Job упал ->
        # success запрещён, даже если отчёт говорит ok=true и координаты верные.
        captured, fake = self._capture()
        with tempfile.TemporaryDirectory() as tmp:
            report = self._report(tmp)
            with mock.patch("urllib.request.urlopen", fake):
                verify.post_verify_status(
                    report_path=report,
                    token="tok",
                    fallback_head_sha=HEAD_SHA,
                    fallback_target_repo=REPO,
                    checks_result="failure",
                )
        self.assertEqual(captured["payload"]["state"], "failure")
        self.assertIn("checks job result", captured["payload"]["description"])

    def test_report_head_or_target_mismatch_is_failure(self) -> None:
        for overrides in (
            {"head_sha": "c" * 40},
            {"target_repo": "free-autonomy-harness/other-repo"},
            {"target_repo": ""},
        ):
            with self.subTest(**{k: str(v)[:20] for k, v in overrides.items()}):
                captured, fake = self._capture()
                with tempfile.TemporaryDirectory() as tmp:
                    report = self._report(tmp, **overrides)
                    with mock.patch("urllib.request.urlopen", fake):
                        verify.post_verify_status(
                            report_path=report,
                            token="tok",
                            fallback_head_sha=HEAD_SHA,
                            fallback_target_repo=REPO,
                            checks_result="success",
                        )
                self.assertEqual(captured["payload"]["state"], "failure")
                # Публикуем на координаты события, а не отчёта.
                self.assertIn(HEAD_SHA, captured["url"])

    def test_report_directory_instead_of_file_is_failure(self) -> None:
        # Воспроизведение обхода: checks-код создаёт КАТАЛОГ с именем
        # verify-report.json. Настоящая запись падает, upload загружает
        # каталог, status job обязан поставить failure.
        captured, fake = self._capture()
        with tempfile.TemporaryDirectory() as tmp:
            report = Path(tmp) / "verify-report.json"
            report.mkdir()
            (report / "fake.json").write_text(
                json.dumps({"ok": True, "head_sha": HEAD_SHA, "target_repo": REPO})
            )
            with mock.patch("urllib.request.urlopen", fake):
                verify.post_verify_status(
                    report_path=report,
                    token="tok",
                    fallback_head_sha=HEAD_SHA,
                    fallback_target_repo=REPO,
                    checks_result="success",
                )
        self.assertEqual(captured["payload"]["state"], "failure")
        self.assertIn("did not run", captured["payload"]["description"])

    def test_missing_report_posts_failure_from_fallback_file(self) -> None:
        captured, fake = self._capture()
        with tempfile.TemporaryDirectory() as tmp:
            sha_file = Path(tmp) / "head-sha"
            sha_file.write_text(HEAD_SHA)
            with mock.patch("urllib.request.urlopen", fake):
                verify.post_verify_status(
                    report_path=Path(tmp) / "absent.json",
                    token="tok",
                    fallback_head_sha=verify._read_sha_file(sha_file),
                    fallback_target_repo=REPO,
                    checks_result="success",
                )
        self.assertEqual(captured["payload"]["state"], "failure")
        self.assertIn("did not run", captured["payload"]["description"])

    def test_no_head_sha_is_an_error(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "head SHA"):
            verify.post_verify_status(
                report_path=None, token="tok", fallback_target_repo=REPO
            )

    def test_report_coordinates_cannot_address_status(self) -> None:
        # Report создан недоверенным кодом target'а: без координат события он
        # не должен ни адресовать статус, ни вообще приводить к публикации.
        captured, fake = self._capture()
        with tempfile.TemporaryDirectory() as tmp:
            report = self._report(tmp)
            with mock.patch("urllib.request.urlopen", fake):
                with self.assertRaisesRegex(RuntimeError, "not trusted"):
                    verify.post_verify_status(
                        report_path=report, token="tok", checks_result="success"
                    )
        self.assertEqual(captured, {})

    def test_forged_report_cannot_choose_status_target(self) -> None:
        # Подделка: отчёт указывает на чужой SHA/репозиторий и ok=true.
        # Статус обязан уйти на доверенные координаты события и быть failure.
        captured, fake = self._capture()
        other_sha = "d" * 40
        with tempfile.TemporaryDirectory() as tmp:
            report = self._report(
                tmp, head_sha=other_sha, target_repo=f"{OWNER}/other-repo"
            )
            with mock.patch("urllib.request.urlopen", fake):
                verify.post_verify_status(
                    report_path=report,
                    token="tok",
                    fallback_head_sha=HEAD_SHA,
                    fallback_target_repo=REPO,
                    checks_result="success",
                )
        self.assertEqual(
            captured["url"],
            f"https://api.github.com/repos/{REPO}/statuses/{HEAD_SHA}",
        )
        self.assertEqual(captured["payload"]["state"], "failure")
        self.assertNotIn(other_sha, captured["url"])

    def test_forged_report_head_is_named_in_failure(self) -> None:
        # Причина failure должна называть подделанный SHA явно, а не только
        # «mismatch»: иначе по статусу не понять, что отчёт подменён.
        captured, fake = self._capture()
        forged_head = "d" * 40
        with tempfile.TemporaryDirectory() as tmp:
            report = self._report(tmp, head_sha=forged_head)
            with mock.patch("urllib.request.urlopen", fake):
                verify.post_verify_status(
                    report_path=report,
                    token="tok",
                    fallback_head_sha=HEAD_SHA,
                    fallback_target_repo=REPO,
                    checks_result="success",
                )
        description = captured["payload"]["description"]
        self.assertEqual(captured["payload"]["state"], "failure")
        self.assertIn(forged_head, description)
        self.assertIn(HEAD_SHA, description)

    def test_malformed_checks_in_report_still_posts_failure(self) -> None:
        # checks в report тоже недоверенный: мусорная форма не должна
        # мешать публикации failure исключением.
        for checks in ("not-a-list", {"x": 1}, [None, 5, {"name": "x", "ok": False}]):
            with self.subTest(checks=str(checks)[:20]):
                captured, fake = self._capture()
                with tempfile.TemporaryDirectory() as tmp:
                    report = self._report(tmp, checks=checks)
                    with mock.patch("urllib.request.urlopen", fake):
                        verify.post_verify_status(
                            report_path=report,
                            token="tok",
                            fallback_head_sha=HEAD_SHA,
                            fallback_target_repo=REPO,
                            checks_result="failure",
                        )
                self.assertEqual(captured["payload"]["state"], "failure")
                self.assertIn(
                    "checks job result", captured["payload"]["description"]
                )

    def test_pull_request_api_head_is_authoritative(self) -> None:
        # Head события мог устареть: для PR статус адресуется только head'ом
        # из API по номеру, а расхождение с событием даёт failure.
        event_head = "e" * 40
        api_head = HEAD_SHA
        calls: list[str] = []
        statuses: list[tuple[str, dict]] = []

        class Response:
            def __init__(self, body: dict) -> None:
                self._body = body

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return None

            def read(self) -> bytes:
                return json.dumps(self._body).encode()

        def fake_urlopen(req, timeout=0):
            calls.append(req.full_url)
            if "/pulls/" in req.full_url:
                return Response({"head": {"sha": api_head}})
            statuses.append((req.full_url, json.loads(req.data)))
            return Response({})

        with tempfile.TemporaryDirectory() as tmp:
            report = self._report(tmp, head_sha=event_head)
            with mock.patch("urllib.request.urlopen", fake_urlopen):
                verify.post_verify_status(
                    report_path=report,
                    token="tok",
                    fallback_head_sha=event_head,
                    fallback_target_repo=REPO,
                    checks_result="success",
                    pull_request_number="12",
                    pull_request_token="gh",
                )
        self.assertEqual(
            calls[:1], [f"https://api.github.com/repos/{REPO}/pulls/12"]
        )
        self.assertEqual(
            statuses[0][0],
            f"https://api.github.com/repos/{REPO}/statuses/{api_head}",
        )
        self.assertEqual(statuses[0][1]["state"], "failure")
        self.assertIn("stale event head", statuses[0][1]["description"])
        self.assertNotIn(event_head, statuses[0][0])

    def test_sha_file_with_garbage_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sha"
            path.write_text("not-a-sha\n")
            with self.assertRaisesRegex(RuntimeError, "exact SHA"):
                verify._read_sha_file(path)


class PullRequestHeadTest(unittest.TestCase):
    """pull_request_head: единственный доверенный источник head для PR."""

    class Response:
        def __init__(self, body: bytes) -> None:
            self._body = body

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def read(self) -> bytes:
            return self._body

    def _resolve(self, body: bytes, number: str = "12") -> tuple[str, str]:
        seen: dict[str, str] = {}

        def fake_urlopen(req, timeout=0):
            seen["url"] = req.full_url
            return self.Response(body)

        with mock.patch("urllib.request.urlopen", fake_urlopen):
            head = verify.pull_request_head(REPO, number, "tok")
        return head, seen["url"]

    def test_reads_head_sha_from_api(self) -> None:
        head, url = self._resolve(json.dumps({"head": {"sha": HEAD_SHA}}).encode())
        self.assertEqual(head, HEAD_SHA)
        self.assertEqual(url, f"https://api.github.com/repos/{REPO}/pulls/12")

    def test_non_exact_sha_is_rejected(self) -> None:
        for body in (
            {"head": {"sha": "A" * 40}},
            {"head": {"sha": "a" * 39}},
            {"head": {}},
            {},
        ):
            with self.subTest(body=body):
                with self.assertRaisesRegex(RuntimeError, "exact"):
                    self._resolve(json.dumps(body).encode())

    def test_invalid_json_and_number_are_rejected(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "invalid JSON"):
            self._resolve(b"not json")
        for number in ("", "0", "-1", "abc"):
            with self.subTest(number=number):
                with self.assertRaisesRegex(RuntimeError, "pull request number"):
                    verify.pull_request_head(REPO, number, "tok")


class FallbackStatusScriptTest(unittest.TestCase):
    """post_verify_status.py: last-resort failure, никогда не success."""

    def test_posts_failure_from_sha_file(self) -> None:
        from scripts import post_verify_status as fallback

        captured: dict = {}

        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return None

            def read(self, size: int = -1) -> bytes:
                return b"{}"

        def fake_urlopen(req, timeout=0):
            captured["url"] = req.full_url
            captured["payload"] = json.loads(req.data)
            return Response()

        with tempfile.TemporaryDirectory() as tmp:
            sha_file = Path(tmp) / "head-sha"
            sha_file.write_text(HEAD_SHA)
            with mock.patch.dict(os.environ, {"TARGET_TOKEN": "tok"}), mock.patch(
                "urllib.request.urlopen", fake_urlopen
            ):
                rc = fallback.main(
                    ["--target-repo", REPO, "--head-sha-file", str(sha_file)]
                )
        self.assertEqual(rc, 0)
        self.assertEqual(captured["payload"]["state"], "failure")
        self.assertEqual(captured["payload"]["context"], "external/verify")
        self.assertEqual(
            captured["url"], f"https://api.github.com/repos/{REPO}/statuses/{HEAD_SHA}"
        )

    def test_posts_failure_from_head_sha_argument(self) -> None:
        from scripts import post_verify_status as fallback

        captured: dict = {}

        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return None

            def read(self, size: int = -1) -> bytes:
                return b"{}"

        def fake_urlopen(req, timeout=0):
            captured["url"] = req.full_url
            captured["payload"] = json.loads(req.data)
            return Response()

        with mock.patch.dict(os.environ, {"TARGET_TOKEN": "tok"}), mock.patch(
            "urllib.request.urlopen", fake_urlopen
        ):
            rc = fallback.main(["--target-repo", REPO, "--head-sha", HEAD_SHA])
        self.assertEqual(rc, 0)
        self.assertEqual(captured["payload"]["state"], "failure")
        self.assertEqual(
            captured["url"], f"https://api.github.com/repos/{REPO}/statuses/{HEAD_SHA}"
        )

    def test_rejects_bad_sha_and_repo(self) -> None:
        from scripts import post_verify_status as fallback

        with tempfile.TemporaryDirectory() as tmp:
            sha_file = Path(tmp) / "head-sha"
            sha_file.write_text("not-a-sha")
            with mock.patch.dict(os.environ, {"TARGET_TOKEN": "tok"}):
                self.assertEqual(
                    fallback.main(
                        ["--target-repo", REPO, "--head-sha-file", str(sha_file)]
                    ),
                    1,
                )
            sha_file.write_text(HEAD_SHA)
            for bad in ("owner", "owner/../repo", "o/r\nx"):
                with self.subTest(repo=bad):
                    with mock.patch.dict(os.environ, {"TARGET_TOKEN": "tok"}):
                        self.assertEqual(
                            fallback.main(
                                ["--target-repo", bad, "--head-sha-file", str(sha_file)]
                            ),
                            1,
                        )


class CliSurfaceTest(unittest.TestCase):
    def test_head_sha_is_not_a_cli_argument_of_untrusted_phase(self) -> None:
        # H2: head SHA нельзя передать argv'ом в фазу, исполняющую код
        # target'а. prepare/post-status - доверенные фазы: им --head-sha
        # разрешён (bootstrap-совместимость с base workflow).
        with mock.patch("sys.stderr"), self.assertRaises(SystemExit):
            verify.main(["run-checks", "--head-sha", HEAD_SHA])

    def test_profile_help_lists_aliases_and_modes(self) -> None:
        # L4: --profile help объясняет алиасы и fail-closed, а не молчит.
        import contextlib
        import io

        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer), self.assertRaises(SystemExit):
            verify.main(["prepare", "--help"])
        text = buffer.getvalue()
        self.assertIn("static-site", text)
        self.assertIn("node-app", text)
        self.assertIn("site", text)
        self.assertIn("fail-closed", text)


class HeadShaCliTest(unittest.TestCase):
    """--head-sha: argv для доверенных фаз, никогда для run-checks."""

    def _prepare_args(self, head_sha: str) -> list[str]:
        return [
            "prepare",
            "--artifact-dir", "artifact",
            "--target", "core",
            "--target-repo", REPO,
            "--prepared-dir", "prepared",
            "--head-sha", head_sha,
        ]

    def test_prepare_cli_passes_head_sha(self) -> None:
        with mock.patch.object(verify, "prepare_target", return_value={}) as prepare:
            with mock.patch.dict(os.environ, {"TARGET_TOKEN": "tok"}):
                rc = verify.main(self._prepare_args(HEAD_SHA))
        self.assertEqual(rc, 0)
        self.assertEqual(prepare.call_args.kwargs["head_sha"], HEAD_SHA)

    def test_prepare_cli_rejects_mismatched_env_head_sha(self) -> None:
        with mock.patch.dict(os.environ, {"HEAD_SHA": "b" * 40}):
            rc = verify.main(self._prepare_args(HEAD_SHA))
        self.assertEqual(rc, 1)

    def test_post_status_cli_accepts_head_sha(self) -> None:
        captured: dict = {}

        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return None

            def read(self, size: int = -1) -> bytes:
                return b"{}"

        def fake_urlopen(req, timeout=0):
            captured["url"] = req.full_url
            return Response()

        with mock.patch("urllib.request.urlopen", fake_urlopen):
            with mock.patch.dict(os.environ, {"TARGET_TOKEN": "tok"}):
                rc = verify.main(
                    [
                        "post-status",
                        "--head-sha", HEAD_SHA,
                        "--fallback-target-repo", REPO,
                    ]
                )
        self.assertEqual(rc, 0)
        self.assertEqual(
            captured["url"], f"https://api.github.com/repos/{REPO}/statuses/{HEAD_SHA}"
        )


class WriteJsonPrivateSafetyTest(unittest.TestCase):
    """P3: _write_json_private не следует по симлинку и не пишет вне prepared."""

    def test_symlink_target_is_replaced_not_followed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            victim = root / "victim.txt"
            victim.write_text("SECRET-CONTENT\n", encoding="utf-8")
            os.chmod(victim, 0o644)
            report = root / verify.REPORT_FILE
            report.symlink_to(victim)
            verify._write_json_private(report, {"ok": True})
            # victim не перезаписан и его права не тронуты chmod'ом по ссылке.
            self.assertEqual(victim.read_text(encoding="utf-8"), "SECRET-CONTENT\n")
            self.assertEqual(victim.stat().st_mode & 0o777, 0o644)
            # На месте ссылки — обычный private-файл с JSON.
            self.assertFalse(report.is_symlink())
            self.assertEqual(report.stat().st_mode & 0o777, 0o600)
            self.assertEqual(json.loads(report.read_text(encoding="utf-8")), {"ok": True})

    def test_normal_write_creates_private_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "nested" / verify.REPORT_FILE
            verify._write_json_private(path, {"ok": True, "n": 1})
            self.assertTrue(path.is_file())
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(
                json.loads(path.read_text(encoding="utf-8")),
                {"ok": True, "n": 1},
            )
            # Повторная запись перезаписывает атомарно, без tmp-мусора.
            verify._write_json_private(path, {"ok": False})
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), {"ok": False})
            self.assertEqual(
                sorted(p.name for p in path.parent.iterdir()),
                [verify.REPORT_FILE],
            )

    def test_containment_refuses_path_outside_prepared(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            prepared = root / "prepared"
            prepared.mkdir()
            outside = root / "outside.json"
            with self.assertRaisesRegex(RuntimeError, "outside prepared dir"):
                verify._write_json_private(
                    outside, {"ok": True}, contain_in=prepared
                )
            self.assertFalse(outside.exists())
            # Отказ не должен создавать каталог назначения вне prepared.
            nested = root / "newdir" / "outside.json"
            with self.assertRaisesRegex(RuntimeError, "outside prepared dir"):
                verify._write_json_private(
                    nested, {"ok": True}, contain_in=prepared
                )
            self.assertFalse((root / "newdir").exists())
            # Внутри prepared запись разрешена.
            inside = prepared / "metadata.json"
            verify._write_json_private(inside, {"ok": True}, contain_in=prepared)
            self.assertTrue(inside.is_file())

    def test_containment_rejects_symlinked_parent_outside(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            prepared = root / "prepared"
            prepared.mkdir()
            outside = root / "outside"
            outside.mkdir()
            (prepared / "link").symlink_to(outside)
            with self.assertRaisesRegex(RuntimeError, "outside prepared dir"):
                verify._write_json_private(
                    prepared / "link" / "report.json",
                    {"ok": True},
                    contain_in=prepared,
                )
            self.assertFalse((outside / "report.json").exists())


class RunChecksHardeningTest(unittest.TestCase):
    """P3: work_dir из metadata не выходит за prepared; неизвестный target fail-closed."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.prepared = self.root / "prepared"
        self.work = self.prepared / "work"
        self.work.mkdir(parents=True)
        self.checks = self.root / "checks.yml"
        self.checks.write_text(
            "targets:\n"
            "  t:\n"
            "    - name: first\n"
            "      run: 'true'\n"
            "      timeout_seconds: 30\n"
        )
        self.metadata = {
            "version": 1,
            "target": "t",
            "target_repo": REPO,
            "head_sha": HEAD_SHA,
            "base_sha": "b" * 40,
            "run_mode": "patch",
            "skip_patch": False,
            "profile": "",
            "mode": "",
            "live_url": "",
            "work_dir": "work",
        }
        self.meta_path = self.prepared / verify.METADATA_FILE
        self._write_meta(self.metadata)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _write_meta(self, metadata: dict) -> None:
        self.meta_path.write_text(json.dumps(metadata), encoding="utf-8")

    def test_work_dir_parent_traversal_is_rejected(self) -> None:
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "app.py").write_text("x")
        for bad in ("../outside", str(outside), "..", "."):
            with self.subTest(work_dir=bad):
                meta = dict(self.metadata, work_dir=bad)
                self._write_meta(meta)
                with self.assertRaisesRegex(RuntimeError, "work_dir|prepared workdir"):
                    verify.run_target_checks(
                        prepared_dir=self.prepared, checks_path=self.checks
                    )

    def test_work_dir_symlink_escaping_prepared_is_rejected(self) -> None:
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "app.py").write_text("x")
        (self.prepared / "link").symlink_to(outside)
        self._write_meta(dict(self.metadata, work_dir="link"))
        with self.assertRaisesRegex(RuntimeError, "escapes prepared dir"):
            verify.run_target_checks(
                prepared_dir=self.prepared, checks_path=self.checks
            )

    def test_valid_work_dir_still_runs(self) -> None:
        report = verify.run_target_checks(
            prepared_dir=self.prepared, checks_path=self.checks
        )
        self.assertTrue(report["ok"])
        self.assertEqual(report["target"], "t")
        self.assertTrue((self.prepared / verify.REPORT_FILE).is_file())

    def test_unknown_target_is_fail_closed(self) -> None:
        # Целиком неизвестный target (ни targets, ни profiles, ни modes) —
        # fail-closed; раньше получал baseline readme-exists и ok=True.
        with self.assertRaisesRegex(RuntimeError, "unknown target"):
            verify.load_checks(self.checks, "not-declared")
        # Известный target по-прежнему читается.
        self.assertEqual(
            [c["name"] for c in verify.load_checks(self.checks, "t")], ["first"]
        )

    def test_unknown_target_run_checks_is_failure(self) -> None:
        self._write_meta(dict(self.metadata, target="not-declared"))
        with self.assertRaisesRegex(RuntimeError, "unknown target"):
            verify.run_target_checks(
                prepared_dir=self.prepared, checks_path=self.checks
            )

    def test_profile_or_mode_only_target_gets_baseline(self) -> None:
        # fain/lab объявлены в profiles:/modes:, но не в targets: —
        # не должны падать unknown target, получают baseline readme-exists.
        checks_yml = self.root / "checks-modes.yml"
        checks_yml.write_text(
            "modes:\n"
            "  lab: app\n"
            "  fain: site\n"
            "profiles:\n"
            "  lab: node-app\n"
            "  fain: static-site\n"
            "targets:\n"
            "  t:\n"
            "    - name: first\n"
            "      run: 'true'\n"
            "      timeout_seconds: 30\n"
        )
        for target in ("fain", "lab"):
            with self.subTest(target=target):
                checks = verify.load_checks(checks_yml, target)
                self.assertEqual(
                    [c["name"] for c in checks], ["readme-exists"]
                )
        # Всё ещё неизвестный target — fail-closed.
        with self.assertRaisesRegex(RuntimeError, "unknown target"):
            verify.load_checks(checks_yml, "nope")

    def test_repo_checks_yml_declares_fain_and_lab(self) -> None:
        # Регрессия гейта: реальный checks.yml не должен ронять fain/lab.
        for target in ("fain", "lab"):
            with self.subTest(target=target):
                checks = verify.load_checks(ROOT / "checks.yml", target)
                self.assertEqual(
                    [c["name"] for c in checks], ["readme-exists"]
                )
                self.assertEqual(
                    verify.load_mode(ROOT / "checks.yml", target) != "", True
                )
        with self.assertRaisesRegex(RuntimeError, "unknown target"):
            verify.load_checks(ROOT / "checks.yml", "not-declared")

    def test_work_dir_symlink_to_sibling_inside_prepared_is_rejected(self) -> None:
        sibling = self.prepared / "other"
        sibling.mkdir()
        (self.prepared / "link").symlink_to(sibling)
        self._write_meta(dict(self.metadata, work_dir="link"))
        with self.assertRaisesRegex(RuntimeError, "symlink"):
            verify.run_target_checks(
                prepared_dir=self.prepared, checks_path=self.checks
            )


class GitEnvIsolationTest(unittest.TestCase):
    """P3: _git_env не тащит всё окружение (TARGET_TOKEN/HEAD_SHA) в git."""

    def test_secret_env_vars_are_not_passed_to_git(self) -> None:
        secrets = {
            "TARGET_TOKEN": "tok-secret",
            "GITHUB_TOKEN": "ghp_secret",
            "HEAD_SHA": HEAD_SHA,
            "GITHUB_OUTPUT": "/tmp/out",
            "GH_TOKEN": "gh-secret",
            "PATH": "/usr/bin:/bin",
            "GIT_CONFIG_GLOBAL": "/tmp/gitconfig",
        }
        with mock.patch.dict(os.environ, secrets, clear=False):
            env = verify._git_env()
        for forbidden in (
            "TARGET_TOKEN",
            "GITHUB_TOKEN",
            "HEAD_SHA",
            "GITHUB_OUTPUT",
            "GH_TOKEN",
        ):
            self.assertNotIn(forbidden, env)
        self.assertEqual(env["GIT_TERMINAL_PROMPT"], "0")
        self.assertEqual(env["PATH"], "/usr/bin:/bin")
        self.assertEqual(env["GIT_CONFIG_GLOBAL"], "/tmp/gitconfig")


class ShaFileBoundsTest(unittest.TestCase):
    """Bounded чтение head-sha файла: oversize/симлинк/не-UTF-8 — fail-closed."""

    def test_at_limit_sha_file_is_accepted(self) -> None:
        old = verify.MAX_SHA_FILE_BYTES
        try:
            verify.MAX_SHA_FILE_BYTES = 64
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "sha"
                path.write_text(HEAD_SHA.ljust(64), encoding="utf-8")
                self.assertEqual(verify._read_sha_file(path), HEAD_SHA)
        finally:
            verify.MAX_SHA_FILE_BYTES = old

    def test_oversized_sha_file_fails_closed(self) -> None:
        old = verify.MAX_SHA_FILE_BYTES
        try:
            verify.MAX_SHA_FILE_BYTES = 64
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "sha"
                path.write_text(HEAD_SHA.ljust(65), encoding="utf-8")
                with self.assertRaisesRegex(RuntimeError, "exceeds"):
                    verify._read_sha_file(path)
        finally:
            verify.MAX_SHA_FILE_BYTES = old

    def test_symlink_sha_file_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            real = Path(tmp) / "real-sha"
            real.write_text(HEAD_SHA, encoding="utf-8")
            link = Path(tmp) / "sha"
            try:
                link.symlink_to(real)
            except (OSError, NotImplementedError):
                self.skipTest("symlinks are not supported on this platform")
            with self.assertRaises(OSError):
                verify._read_sha_file(link)

    def test_non_utf8_sha_file_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sha"
            path.write_bytes(b"\xff" * 20)
            with self.assertRaisesRegex(RuntimeError, "exact SHA"):
                verify._read_sha_file(path)

class ChecksConfigBoundsTest(unittest.TestCase):
    """Bounded чтение checks.yml: oversize/симлинк — OSError (fail-closed)."""

    def test_at_limit_config_is_loadable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "checks.yml"
            raw = "targets:\n  t:\n    - name: x\n      run: 'true'\n"
            path.write_text(raw, encoding="utf-8")
            with mock.patch.object(verify, "MAX_CONFIG_BYTES", len(raw)):
                self.assertEqual(
                    verify._read_config_text(path), raw
                )

    def test_oversized_config_is_rejected_by_all_loaders(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "checks.yml"
            raw = "targets: {}\n"
            path.write_text(raw, encoding="utf-8")
            with mock.patch.object(
                verify, "MAX_CONFIG_BYTES", len(raw) - 1
            ):
                for loader in (
                    verify.load_checks,
                    verify.load_profile,
                    verify.load_mode,
                ):
                    with self.subTest(loader=loader.__name__):
                        with self.assertRaisesRegex(OSError, "exceeds"):
                            loader(path, "t")

    def test_symlink_checks_config_is_rejected_by_all_loaders(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            real = Path(tmp) / "real.yml"
            real.write_text("targets: {}\n", encoding="utf-8")
            link = Path(tmp) / "checks.yml"
            try:
                link.symlink_to(real)
            except (OSError, NotImplementedError):
                self.skipTest("symlinks are not supported on this platform")
            for loader in (
                verify.load_checks,
                verify.load_profile,
                verify.load_mode,
            ):
                with self.subTest(loader=loader.__name__):
                    with self.assertRaises(OSError):
                        loader(link, "t")

if __name__ == "__main__":
    unittest.main()
