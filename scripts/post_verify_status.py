#!/usr/bin/env python3
"""Last-resort external/verify failure status when verify.py could not post one.

Used by the `if: always()` fallback step in .github/workflows/verify.yml.
Self-contained on purpose: it must work even if verify.py itself is broken.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.request


def post_failure(token: str, repo: str, sha: str, description: str, url: str) -> None:
    payload = {"state": "failure", "context": "external/verify", "description": description[:140]}
    if url:
        payload["target_url"] = url
    req = urllib.request.Request(
        f"https://api.github.com/repos/{repo}/statuses/{sha}",
        data=json.dumps(payload).encode(),
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
            "User-Agent": "harness-verify-fallback",
            "X-GitHub-Api-Version": "2022-11-28",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        resp.read()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target-repo", required=True)
    parser.add_argument("--head-sha", required=True)
    parser.add_argument("--run-url", default="")
    parser.add_argument("--token", default=os.environ.get("TARGET_TOKEN", ""))
    parser.add_argument("--description", default="external verify did not run")
    args = parser.parse_args(argv)

    if not args.token:
        print("error: TARGET_TOKEN is required for fallback status", file=sys.stderr)
        return 1
    try:
        post_failure(args.token, args.target_repo, args.head_sha, args.description, args.run_url)
    except Exception as exc:  # noqa: BLE001
        print(f"cannot set fallback status: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
