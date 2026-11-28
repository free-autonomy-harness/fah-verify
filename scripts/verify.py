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
    if not isinstance(checks, list) or not checks:
        raise RuntimeError(f"no checks for target {target!r} in {path}")
    return checks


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
    args = parser.parse_args(argv)

    if not args.token:
        print("error: TARGET_TOKEN is required", file=sys.stderr)
        return 1
    checks = load_checks(Path(args.checks), args.target)
    artifact = Path(args.artifact_dir).resolve()
    patch = artifact / "patch.diff"
    if not patch.exists() or patch.stat().st_size == 0:
        raise RuntimeError("patch.diff is missing or empty")

    # Патч применяется к base_sha из артефакта: head_sha уже содержит этот
    # же патч (publish коммитит его перед dispatch), поэтому применение к
    # head_sha всегда даёт conflicts/already exists.
    meta_path = artifact / "meta.json"
    meta: dict[str, Any] = {}
    if meta_path.exists():
        loaded = json.loads(meta_path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            meta = loaded
    base_sha = str(meta.get("base_sha") or args.head_sha)

    work = Path(os.environ.get("RUNNER_TEMP", "/tmp")) / "harness-verify-target"
    if work.exists():
        import shutil

        shutil.rmtree(work)
    work.mkdir(parents=True)
    auth = base64.b64encode(f"x-access-token:{args.token}".encode()).decode()
    clone_cmd = [
        "git", "-c", f"http.https://github.com/.extraheader=AUTHORIZATION: basic {auth}",
        "clone", "--no-checkout", f"https://github.com/{args.target_repo}.git", str(work),
    ]
    run(clone_cmd)
    git_with_token(work, args.token, "fetch", "--depth=1", "origin", base_sha)
    git_with_token(work, args.token, "checkout", "--detach", "FETCH_HEAD")
    applied = git_with_token(work, args.token, "apply", "--index", "--binary", "--exclude=harness-state.json", str(patch))
    if applied.returncode != 0:
        raise RuntimeError(f"patch does not apply: {applied.stderr[-2000:]}")

    results: list[dict[str, Any]] = []
    for check in checks:
        name = str(check["name"])
        command = str(check["run"])
        timeout = int(check.get("timeout_seconds") or 600)
        try:
            proc = subprocess.run(
                ["bash", "-lc", command],
                cwd=str(work),
                text=True,
                capture_output=True,
                timeout=timeout,
            )
            ok = proc.returncode == 0
            detail = (proc.stderr or proc.stdout or "")[-1000:]
        except subprocess.TimeoutExpired:
            ok, detail = False, f"timeout after {timeout}s"
        results.append({"name": name, "ok": ok, "error": None if ok else detail})

    ok = all(r["ok"] for r in results)
    report = {
        "ok": ok,
        "target": args.target,
        "base_sha": base_sha,
        "head_sha": args.head_sha,
        "checks": results,
    }
    print(json.dumps(report, indent=2, ensure_ascii=False))
    set_status(
        args.token,
        args.target_repo,
        args.head_sha,
        "success" if ok else "failure",
        "external verify passed" if ok else "external verify failed",
        args.run_url or None,
    )
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
