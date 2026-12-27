"""F5: run_id (mode=patch) в external / verify должен быть numeric.

Прежний preflight проверял только непустоту, а `run_id` уходит в `run-id`
кросс-репного download-artifact. Мусор ('abc', '-1', '1e5') всплывал бы
поздно и с непонятной ошибкой; fail-closed — отвергать в preflight.
Ref/bootstrap-пути RUN_ID не используют (там он пуст), ref-ветка проверки
не касается — pull_request self-verify работает по-прежнему.
"""
from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "verify.yml"


def _workflow() -> dict:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8")) or {}


def _job(doc: dict, name: str) -> dict:
    return (doc.get("jobs") or {})[name]


def _step(job: dict, name: str) -> dict:
    return next(step for step in job["steps"] if step.get("name") == name)


class VerifyRunIdPreflightTest(unittest.TestCase):
    """Функциональный контракт preflight: run_id numeric при mode=patch."""

    def _run(self, **overrides: str) -> tuple[subprocess.CompletedProcess, str]:
        script = _step(_job(_workflow(), "prepare"), "Preflight coordinates")["run"]
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "GITHUB_REPOSITORY_OWNER": "free-autonomy-harness",
            "EVENT_NAME": "repository_dispatch",
            "REPOSITORY": "free-autonomy-harness/fah-verify",
            "HEAD_REPO": "",
            "MODE": "patch",
            "TARGET": "core",
            "TARGET_REPO": "fah-core",
            "WORK_REPO": "fah-work",
            "RUN_ID": "123",
            "HEAD_SHA": "a" * 40,
        }
        env.update(overrides)
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "output"
            output.write_text("")
            env["GITHUB_OUTPUT"] = str(output)
            proc = subprocess.run(
                ["bash", "-e", "-o", "pipefail", "-c", script],
                env=env,
                text=True,
                capture_output=True,
            )
            return proc, output.read_text()

    def test_numeric_run_id_passes(self) -> None:
        for run_id in ("123", "0", "1234567890"):
            with self.subTest(run_id=run_id):
                proc, outputs = self._run(RUN_ID=run_id)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn("work_repo=free-autonomy-harness/fah-work", outputs)

    def test_non_numeric_run_id_fails_closed(self) -> None:
        for bad in ("abc", "-1", "1e5", "12 3", "12\n3"):
            with self.subTest(run_id=bad):
                proc, _ = self._run(RUN_ID=bad)
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn("run_id must be numeric", proc.stderr)

    def test_empty_run_id_still_requires_in_patch_mode(self) -> None:
        proc, _ = self._run(RUN_ID="")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("run_id is required", proc.stderr)

    def test_ref_mode_ignores_garbage_run_id(self) -> None:
        proc, _ = self._run(MODE="ref", RUN_ID="abc")
        self.assertEqual(proc.returncode, 0, proc.stderr)


if __name__ == "__main__":
    unittest.main()
