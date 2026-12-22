#!/usr/bin/env python3
"""Run meta_review.review_pull locally WITHOUT publishing to GitHub.

Reads (PR, files, diff, issues) go through the real GitHub API using
GH_TOKEN; writes are captured at the GitHub.post choke point instead of sent.

Usage:
  local_precheck.py <owner/repo> <pr> [--stream N] [--fallback-streams X]
                    [--mode auto|manual-channel] [--channel-id ID]
                    [--head-sha SHA] [--issue-repo R] [--issue-number N]
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "scripts"))

import meta_review as mr  # noqa: E402


class NoPublishGitHub(mr.GitHub):
    """Real read client; every write is captured at the ``post`` choke point.

    ``meta_review.GitHub`` sends all publications (check run, comment and any
    future write path) through ``post``. Overriding that one method keeps the
    precheck fail-closed without enumerating individual publish methods.
    """

    def __init__(self, token: str) -> None:
        super().__init__(token)
        self.suppressed: list[dict[str, Any]] = []

    def post(self, path: str, data: Any = None, **kwargs: Any) -> Any:
        self.suppressed.append({"path": path, "payload": data})
        return {}


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("repo")
    parser.add_argument("pr", type=int)
    parser.add_argument("--stream", default="")
    parser.add_argument("--fallback-streams", default="")
    parser.add_argument("--mode", default="auto", choices=("auto", "manual-channel"))
    parser.add_argument("--channel-id", default="")
    parser.add_argument("--head-sha", default="")
    parser.add_argument("--issue-repo", default="")
    parser.add_argument("--issue-number", type=int, default=0)
    args = parser.parse_args(argv)

    token = os.environ.get("GH_TOKEN", "")
    if not token:
        print("local_precheck: GH_TOKEN is not set", file=sys.stderr)
        return 2
    gh = NoPublishGitHub(token)
    try:
        result = mr.review_pull(
            gh,
            repo=args.repo,
            pr_number=args.pr,
            head_sha_hint=args.head_sha,
            review_api_key=os.environ.get("REVIEW_API_KEY", "")
            or os.environ.get("SUBQ_API_KEY", ""),
            model=os.environ.get("REVIEW_MODEL", mr.DEFAULT_MODEL),
            stream=args.stream,
            fallback_streams=args.fallback_streams,
            requested_mode=args.mode,
            channel_id=args.channel_id,
            issue_repo=args.issue_repo,
            issue_number=args.issue_number,
            run_url="local://precheck",
        )
    except (mr.GitHubError, mr.ReviewError) as exc:
        # Garbage token / API failure / read error: same single concise error
        # format as the missing-token guard, never the token itself. Writes are
        # captured by NoPublishGitHub, so nothing was published.
        message = str(exc)
        if gh.token:
            message = message.replace(gh.token, "***")
        print(f"local_precheck: GitHub API error: {message}", file=sys.stderr)
        return 2
    print(
        json.dumps(
            {"result": result, "suppressed_publications": gh.suppressed},
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
