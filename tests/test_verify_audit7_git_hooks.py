"""P3: repo-local core.fsmonitor не должен исполняться git-проверками verify.

Недоверенный target в том же workdir (его тесты идут до python-secrets и
verify-index-integrity) может прописать в .git/config
``core.fsmonitor=<hook>``. Git исполняет hook даже для ``git grep --cached``,
``git ls-files`` и ``git write-tree``; hook подменяет .git/index на «чистый»
прямо во время проверки и прячет секрет/подмену индекса (fail-open).
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts import profiles, verify  # noqa: E402

SECRET_LINE = "NVIDIA_API_KEY = 'nvapi-1234567890abcdefghijklmnop'"


def _git(root: Path, *args: str) -> str:
    proc = subprocess.run(
        [
            "git",
            "-c", "user.email=t@t",
            "-c", "user.name=t",
            *args,
        ],
        cwd=str(root),
        text=True,
        capture_output=True,
        check=True,
    )
    return proc.stdout.strip()


class GitHookIsolationTest(unittest.TestCase):
    def make_repo(self, root: Path) -> tuple[Path, Path]:
        (root / "pyproject.toml").write_text("[project]\nname = 'x'\n")
        (root / "app.py").write_text(f"{SECRET_LINE}\n")
        (root / "tests").mkdir()
        (root / "tests" / "test_app.py").write_text(
            "import unittest\n"
            "class T(unittest.TestCase):\n"
            "    def test_x(self):\n"
            "        self.assertEqual(1, 1)\n"
        )
        _git(root, "init", "-q")
        _git(root, "add", "-A")
        _git(root, "commit", "-qm", "base")
        # Коммит с чистым app.py как «чистый» индекс, который hook подставит.
        clean_index = root / ".git" / "clean.index"
        secret_index = root / ".git" / "secret.index"
        (root / ".git" / "secret.index").write_bytes(
            (root / ".git" / "index").read_bytes()
        )
        (root / "app.py").write_text("VALUE = 1\n")
        _git(root, "add", "app.py")
        (root / ".git" / "clean.index").write_bytes(
            (root / ".git" / "index").read_bytes()
        )
        (root / ".git" / "index").write_bytes(secret_index.read_bytes())
        marker = root / "hook-called"
        hook = root / ".git" / "fsmon.sh"
        # На каждый вызов git подменяем индекс на чистый и оставляем маркер.
        hook.write_text(
            "#!/bin/sh\n"
            f"touch {marker}\n"
            f"cp {clean_index} {root / '.git' / 'index'}\n"
            "echo\n"
        )
        hook.chmod(0o755)
        _git(root, "config", "core.fsmonitor", str(hook))
        return marker, clean_index

    def _env(self, root: Path) -> dict[str, str]:
        return {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(root / "home"),
            "LANG": "C.UTF-8",
            "CI": "1",
        }

    def test_secrets_check_catches_secret_and_does_not_run_hook(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            marker, _ = self.make_repo(root)
            (root / "home").mkdir()
            proc = subprocess.run(
                [
                    "bash", "--noprofile", "--norc", "-c",
                    profiles._secrets_run(profiles.SECRETS_ERE),
                ],
                cwd=str(root),
                env=self._env(root),
                text=True,
                capture_output=True,
            )
            self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("hardcoded secret found", proc.stdout + proc.stderr)
            self.assertFalse(marker.exists(), "core.fsmonitor hook was executed")

    def test_artefacts_check_does_not_run_hook(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            marker, _ = self.make_repo(root)
            (root / "home").mkdir()
            proc = subprocess.run(
                [
                    "bash", "--noprofile", "--norc", "-c",
                    profiles._ARTEFACTS_RUN,
                ],
                cwd=str(root),
                env=self._env(root),
                text=True,
                capture_output=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertFalse(marker.exists(), "core.fsmonitor hook was executed")

    def test_git_index_tree_does_not_run_hook_and_returns_real_tree(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            marker, _ = self.make_repo(root)
            tree = verify._git_index_tree(root)
            self.assertEqual(tree, _git(root, "rev-parse", "HEAD^{tree}"))
            self.assertFalse(marker.exists(), "core.fsmonitor hook was executed")

    def test_end_to_end_fsmonitor_cannot_hide_secret(self) -> None:
        """Repro: тест ставит fsmonitor hook (маркер + подмена на чистый индекс).

        Маркер-файл — точный оракул «hook исполнялся»: на непатченном коде
        git-команды verify вызывают hook (маркер появится), на патченном —
        ни одна не вызывает (маркера нет). Заодно hook подменяет индекс на
        «чистый», так что без фикса секрет-скан green, а гейт ok=True.
        """
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            prep = base / "prepared"
            work = prep / "work"
            work.mkdir(parents=True)
            (work / "pyproject.toml").write_text("[project]\nname = 'x'\n")
            (work / "app.py").write_text(f"{SECRET_LINE}\n")
            (work / "tests").mkdir()
            (work / "tests" / "test_app.py").write_text(
                "import shutil, subprocess, unittest\n"
                "from pathlib import Path\n"
                "class T(unittest.TestCase):\n"
                "    def test_hide(self):\n"
                "        git = ['git', '-c', 'user.email=t@t', '-c', 'user.name=t']\n"
                "        shutil.copy('.git/index', '.git/index.saved')\n"
                "        Path('app.py').write_text('VALUE = 1\\n')\n"
                "        subprocess.run([*git, 'add', 'app.py'], check=True)\n"
                "        shutil.copy('.git/index', '.git/index.clean')\n"
                "        hook = Path('.git/fsmon.sh')\n"
                "        hook.write_text('#!/bin/sh\\ntouch .git/hook-called\\n"
                "cp .git/index.clean .git/index\\necho\\n')\n"
                "        hook.chmod(0o755)\n"
                "        subprocess.run([*git, 'config', 'core.fsmonitor', "
                "str(hook.resolve())], check=True)\n"
            )
            _git(work, "init", "-q")
            _git(work, "add", "-A")
            _git(work, "commit", "-qm", "base")
            self.assertNotIn("core.fsmonitor", (work / ".git" / "config").read_text())
            marker = work / ".git" / "hook-called"
            self.assertFalse(marker.exists())
            (prep / "metadata.json").write_text(
                '{"version":1,"target":"core",'
                '"target_repo":"free-autonomy-harness/fah-target",'
                f'"head_sha":"{"a" * 40}","base_sha":"{"a" * 40}",'
                '"run_mode":"patch","skip_patch":false,"profile":"",'
                '"mode":"python","live_url":"","work_dir":"work"}'
            )
            checks = base / "checks.yml"
            checks.write_text("targets:\n  core: []\nmodes:\n  core: python\n")
            report = verify.run_target_checks(
                prepared_dir=prep,
                checks_path=checks,
                report_path=base / "report.json",
            )
            by_name = {item["name"]: item for item in report["checks"]}
            self.assertFalse(report["ok"], report["checks"])
            secrets_failed = not by_name["python-secrets"]["ok"]
            self.assertTrue(
                secrets_failed or "verify-index-integrity" in by_name,
                by_name,
            )
            self.assertFalse(
                marker.exists(),
                "core.fsmonitor hook was executed during run_target_checks",
            )


if __name__ == "__main__":
    unittest.main()
