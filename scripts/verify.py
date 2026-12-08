#!/usr/bin/env python3
"""Внешняя проверка патча: независима от core, ставит status external/verify."""
from __future__ import annotations

import argparse
import base64
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.node_vite import live_browser_check  # noqa: E402
from scripts.profiles import (  # noqa: E402
    STATIC_SITE,
    detect_profile,
    normalize_profile,
    profile_checks,
    static_live_check,
)


def run(cmd: list[str], *, cwd: Path | None = None, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        cwd=str(cwd) if cwd else None,
        text=True,
        capture_output=True,
        check=check,
    )


def load_checks(path: Path, target: str) -> list[dict[str, Any]]:
    import yaml

    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    checks = (data.get("targets") or {}).get(target)
    if checks is None:
        # Новый target подключается без копирования policy: общий baseline,
        # а профиль (static-site/node-app) обнаруживается позже по содержимому
        # checkout.
        return [{"name": "readme-exists", "run": "test -s README.md", "timeout_seconds": 60}]
    if not isinstance(checks, list):
        raise RuntimeError(f"checks for target {target!r} must be a list")
    return checks


def load_profile(path: Path, target: str) -> str:
    """Явный профиль target'а из checks.yml (секция `profiles`).

    Пустая строка — профиль не объявлен, verifier определит его по checkout'у.
    Неизвестное имя профиля — ошибка (fail-closed), а не «всё зелёное».
    """
    import yaml

    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    profiles = data.get("profiles") or {}
    if not isinstance(profiles, dict):
        raise RuntimeError("checks.yml: profiles must be a mapping of target -> profile")
    value = profiles.get(target)
    if value is None:
        return ""
    return str(value).strip()


def git_with_token(repo: Path, token: str, *args: str) -> subprocess.CompletedProcess[str]:
    auth = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    cmd = ["git", "-c", f"http.https://github.com/.extraheader=AUTHORIZATION: basic {auth}", "-C", str(repo), *args]
    return subprocess.run(cmd, text=True, capture_output=True)


def set_status(token: str, repo: str, sha: str, state: str, description: str, url: str | None) -> None:
    payload = {"state": state, "context": "external/verify", "description": description}
    if url:
        payload["target_url"] = url
    req = urllib.request.Request(
        f"https://api.github.com/repos/{repo}/statuses/{sha}",
        data=json.dumps(payload).encode(),
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
            "User-Agent": "harness-verify",
            "X-GitHub-Api-Version": "2022-11-28",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            resp.read()
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"cannot set status: {exc.code} {exc.read()[:300]!r}") from exc


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--artifact-dir", required=True)
    parser.add_argument("--checks", default=str(ROOT / "checks.yml"))
    parser.add_argument("--target", required=True)
    parser.add_argument("--target-repo", required=True)
    parser.add_argument("--head-sha", required=True)
    parser.add_argument("--token", default=os.environ.get("TARGET_TOKEN", ""))
    parser.add_argument("--run-url", default="")
    parser.add_argument(
        "--profile",
        default="",
        help=(
            "явный профиль target'а: static-site или node-app "
            "(перекрывает checks.yml и auto-detect)"
        ),
    )
    parser.add_argument("--live-url", default="", help="дополнительный trusted browser smoke после deployment")
    parser.add_argument(
        "--skip-patch",
        action="store_true",
        help="проверить уже запушенный head без применения патча (реверты, verify-ref)",
    )
    args = parser.parse_args(argv)

    ok = False
    error = ""
    results: list[dict[str, Any]] = []
    profile = ""
    # Report needs a base sha even when meta.json parsing fails early.
    base_sha = args.head_sha

    # Everything that can fail (token/args/checks/artifact) must be inside the
    # try so the finally block still posts external/verify= failure. Otherwise
    # core/publish hangs 600s waiting for a status that never arrives.
    try:
        if not args.token:
            raise RuntimeError("TARGET_TOKEN is required")

        checks = load_checks(Path(args.checks), args.target)
        artifact = Path(args.artifact_dir).resolve()
        patch = artifact / "patch.diff"

        if args.skip_patch:
            # Verify-ref: проверяем уже запушенный коммит (например, revert PR).
            base_sha = args.head_sha
        else:
            meta_path = artifact / "meta.json"
            if not meta_path.exists():
                raise RuntimeError("meta.json is missing from artifact")
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except json.JSONDecodeError as exc:
                raise RuntimeError(f"invalid meta.json: {exc}") from exc
            if not isinstance(meta, dict) or not meta.get("base_sha"):
                raise RuntimeError("meta.json has no base_sha")
            if not patch.exists() or patch.stat().st_size == 0:
                raise RuntimeError("patch.diff is missing or empty")
            base_sha = str(meta["base_sha"])

        # Проверки не должны видеть токены раннера: env только самый минимум.
        check_env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": os.environ.get("HOME", "/tmp"),
            "LANG": os.environ.get("LANG", "C.UTF-8"),
            "CI": "1",
            "HARNESS_TARGET": args.target,
            "RUNNER_TEMP": os.environ.get("RUNNER_TEMP", "/tmp"),
        }

        work = Path(os.environ.get("RUNNER_TEMP", "/tmp")) / "harness-verify-target"
        import shutil

        if work.exists():
            shutil.rmtree(work)
        work.mkdir(parents=True)
        auth = base64.b64encode(f"x-access-token:{args.token}".encode()).decode()
        clone_cmd = [
            "git", "-c", f"http.https://github.com/.extraheader=AUTHORIZATION: basic {auth}",
            "clone", "--no-checkout", f"https://github.com/{args.target_repo}.git", str(work),
        ]
        clone = run(clone_cmd, check=False)
        if clone.returncode != 0:
            raise RuntimeError(f"clone failed: {clone.stderr[-1000:]}")

        for step in (
            ["fetch", "--depth=1", "origin", base_sha],
            ["checkout", "--detach", "FETCH_HEAD"],
        ):
            proc = git_with_token(work, args.token, *step)
            if proc.returncode != 0:
                raise RuntimeError(f"git {' '.join(step)} failed: {proc.stderr[-1000:]}")

        if not args.skip_patch:
            applied = git_with_token(
                work, args.token, "apply", "--index", "--binary",
                "--exclude=harness-state.json", str(patch),
            )
            if applied.returncode != 0:
                raise RuntimeError(f"patch does not apply: {applied.stderr[-2000:]}")

        # Профиль target'а: явный --profile > профиль из checks.yml > auto-detect
        # по содержимому checkout'а. Неизвестное имя — ошибка (fail-closed).
        declared = args.profile.strip() or load_profile(Path(args.checks), args.target)
        profile = normalize_profile(declared) if declared else detect_profile(work)
        checks.extend(profile_checks(work, args.target_repo, profile, strict=bool(declared)))
        if args.live_url:
            if not args.skip_patch:
                raise RuntimeError("--live-url requires --skip-patch")
            # Deployment проверяется только после полного build/install, чтобы
            # browser использовал pinned target Playwright, а не глобальный пакет.
            # У статического сайта node-зависимостей нет: проверяем опубликованную
            # страницу по HTTP, без браузера.
            if profile == STATIC_SITE:
                checks.append(static_live_check(args.live_url))
            else:
                checks.append(live_browser_check(work, args.target_repo, args.live_url))
        if not checks:
            raise RuntimeError(f"no verification checks discovered for {args.target_repo}")

        for check in checks:
            name = str(check["name"])
            command = str(check["run"])
            timeout = int(check.get("timeout_seconds") or 600)
            try:
                proc = subprocess.run(
                    ["bash", "-lc", command],
                    cwd=str(work),
                    env=check_env,
                    text=True,
                    capture_output=True,
                    timeout=timeout,
                )
                passed = proc.returncode == 0
                detail = (proc.stderr or proc.stdout or "")[-1000:]
            except subprocess.TimeoutExpired:
                passed, detail = False, f"timeout after {timeout}s"
            results.append({"name": name, "ok": passed, "error": None if passed else detail})

        ok = all(item["ok"] for item in results)
    except Exception as exc:  # noqa: BLE001
        error = f"{type(exc).__name__}: {exc}"
        results.append({"name": "external-verify", "ok": False, "error": error})
    finally:
        # Статус выставляется первым делом: даже если печать отчёта или
        # summary упадёт, publish должен получить external/verify.
        description = "external verify passed" if ok else f"external verify failed: {error or 'checks failed'}"[:140]
        status_posted = False
        try:
            if not args.token:
                print("cannot set status: TARGET_TOKEN is missing", file=sys.stderr)
            else:
                set_status(
                    args.token,
                    args.target_repo,
                    args.head_sha,
                    "success" if ok else "failure",
                    description,
                    args.run_url or None,
                )
                status_posted = True
        except Exception as exc:  # noqa: BLE001
            print(f"cannot set status: {exc}", file=sys.stderr)

        # Workflow fallback uses this marker to avoid posting a duplicate status.
        output_path = os.environ.get("GITHUB_OUTPUT")
        if status_posted and output_path:
            try:
                with open(output_path, "a", encoding="utf-8") as fh:
                    fh.write("status_posted=true\n")
            except OSError as exc:
                print(f"cannot write step output: {exc}", file=sys.stderr)

        report = {
            "ok": ok,
            "target": args.target,
            "profile": profile,
            "base_sha": base_sha,
            "head_sha": args.head_sha,
            "mode": "ref" if args.skip_patch else "patch",
            "checks": results,
        }
        print(json.dumps(report, indent=2, ensure_ascii=False))
        summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
        if summary_path:
            lines = [
                "## external / verify",
                f"- result: {'PASS' if ok else 'FAIL'}",
                f"- mode: {report['mode']}",
                f"- profile: {report['profile'] or '—'}",
                f"- base: `{base_sha[:12]}`",
                f"- head: `{args.head_sha[:12]}`",
            ]
            for item in results:
                lines.append(f"- {item['name']}: {'ok' if item['ok'] else 'fail'}")
            try:
                with open(summary_path, "a", encoding="utf-8") as fh:
                    fh.write("\n".join(lines) + "\n")
            except OSError as exc:
                print(f"cannot write step summary: {exc}", file=sys.stderr)

    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
