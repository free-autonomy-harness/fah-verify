#!/usr/bin/env python3
"""Last-resort external/verify failure status when verify.py could not post one.

Used by the `if: failure()` fallback step in the `status` job of
.github/workflows/verify.yml: if `verify.py post-status` itself crashed, this
script posts `external/verify=failure` for the event head SHA. It only ever
posts FAILURE (never success), so it cannot approve a PR.

Self-contained on purpose: it must work even if verify.py itself is broken.
Head SHA приходит файлом (не argv) в штатном пути; --head-sha оставлен
только для bootstrap-пути, когда base checkout ещё на legacy CLI.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.request

_EXACT_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_REPO_FULL_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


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
            "User-Agent": "fah-verify-fallback",
            "X-GitHub-Api-Version": "2022-11-28",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        resp.read()


def read_head_sha(path: str) -> str:
    with open(path, encoding="utf-8") as fh:
        text = fh.read().strip()
    if not _EXACT_SHA_RE.fullmatch(text):
        raise RuntimeError(f"{path} does not contain an exact 40-hex head SHA")
    return text


def validate_repo(repo: str) -> str:
    text = str(repo or "")
    if text != text.strip() or "\n" in text or "\r" in text:
        raise RuntimeError(f"target repo is not owner/name: {repo!r}")
    if not _REPO_FULL_NAME_RE.fullmatch(text):
        raise RuntimeError(f"target repo is not owner/name: {repo!r}")
    owner, name = text.split("/", 1)
    if owner in (".", "..") or name in (".", ".."):
        raise RuntimeError(f"target repo is not owner/name: {repo!r}")
    return text


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target-repo", required=True)
    parser.add_argument("--head-sha-file", default="")
    parser.add_argument(
        "--head-sha",
        default="",
        help="exact head SHA; --head-sha-file имеет приоритет (bootstrap-путь)",
    )
    parser.add_argument("--run-url", default="")
    parser.add_argument("--description", default="external verify did not run")
    args = parser.parse_args(argv)

    token = os.environ.get("TARGET_TOKEN", "")
    if not token:
        print("error: TARGET_TOKEN is required for fallback status", file=sys.stderr)
        return 1
    try:
        repo = validate_repo(args.target_repo)
        if args.head_sha_file:
            sha = read_head_sha(args.head_sha_file)
        elif args.head_sha:
            if not _EXACT_SHA_RE.fullmatch(args.head_sha):
                raise RuntimeError(
                    f"--head-sha is not an exact 40-hex SHA: {args.head_sha!r}"
                )
            sha = args.head_sha
        else:
            raise RuntimeError("--head-sha-file or --head-sha is required")
        post_failure(token, repo, sha, args.description, args.run_url)
    except Exception as exc:  # noqa: BLE001
        print(f"cannot set fallback status: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
