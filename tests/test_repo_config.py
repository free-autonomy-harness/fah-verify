"""A-39: пин identity-карты owner/repos (образец STREAM_ANCHOR).

Карта живёт в fah.config.yml; REPO_ANCHOR + хеш в scripts/review_streams.py.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import review_streams  # noqa: E402
from review_streams import StreamConfigError  # noqa: E402


class RepoAnchorPinTest(unittest.TestCase):
    def test_anchor_exact_pin(self) -> None:
        self.assertEqual(
            review_streams.REPO_ANCHOR,
            {
                "owner": "free-autonomy-harness",
                "repos": {
                    "core": "fah-core",
                    "manage": "fah-manage-settings",
                    "verify": "fah-verify",
                    "work": "fah-work",
                    "shell": "fah-shell",
                    "docs": "fah-docs",
                    "connection": "fah-connection",
                    "console": "fah-console",
                    "proxy": "fah-proxy",
                },
            },
        )
        self.assertEqual(
            review_streams._repo_map_digest(
                review_streams.REPO_ANCHOR["owner"],
                review_streams.REPO_ANCHOR["repos"],
            ),
            review_streams.REPO_MAP_SHA256,
        )

    def test_no_full_fah_literals_in_scripts(self) -> None:
        for path in sorted(SCRIPTS.glob("*.py")):
            text = path.read_text(encoding="utf-8")
            self.assertNotIn(
                "free-autonomy-harness/fah-", text, f"литерал в {path.name}"
            )

    def test_canonical_repo_from_real_config(self) -> None:
        self.assertEqual(review_streams.canonical_owner(), "free-autonomy-harness")
        self.assertEqual(
            review_streams.canonical_repo("work"),
            "free-autonomy-harness/fah-work",
        )
        self.assertEqual(
            review_streams.repo_anchor_payload()["repos"]["verify"], "fah-verify"
        )
        self.assertEqual(
            review_streams.canonical_repo("proxy"),
            "free-autonomy-harness/fah-proxy",
        )
        self.assertEqual(
            review_streams.canonical_repo("fah-proxy"),
            "free-autonomy-harness/fah-proxy",
        )
        self.assertEqual(
            review_streams.normalize_repo("free-autonomy-harness/fah-proxy"),
            "free-autonomy-harness/fah-proxy",
        )
        self.assertTrue(
            review_streams.same_repo("fah-proxy", "free-autonomy-harness/fah-proxy")
        )

    def test_drift_and_unknown_role_raise(self) -> None:
        drift = {
            "owner": "free-autonomy-harness",
            "repos": dict(review_streams.REPO_ANCHOR["repos"], work="fah-other"),
        }
        with self.assertRaises(StreamConfigError):
            review_streams.canonical_repo("work", drift)
        with self.assertRaises(StreamConfigError):
            review_streams.canonical_repo("no-such-role")
        with self.assertRaises(StreamConfigError):
            review_streams.canonical_repo("core", {})

    def test_mutated_anchor_raises(self) -> None:
        bad = dict(review_streams.REPO_ANCHOR["repos"], extra="fah-extra")
        with self.assertRaises(StreamConfigError):
            review_streams.validate_repo_anchor(
                {"owner": review_streams.REPO_ANCHOR["owner"], "repos": bad}
            )

    def test_normalize_repo_aliases(self) -> None:
        cfg = {
            "owner": review_streams.REPO_ANCHOR["owner"],
            "repos": dict(review_streams.REPO_ANCHOR["repos"]),
            "repo_aliases": {
                "free-autonomy-harness/fah-manage-settings-old": "manage",
                "harness-core": "core",
            },
        }
        self.assertEqual(
            review_streams.normalize_repo("free-autonomy-harness/fah-manage-settings-old", cfg),
            "free-autonomy-harness/fah-manage-settings",
        )
        self.assertEqual(review_streams.normalize_repo("harness-core", cfg), "free-autonomy-harness/fah-core")
        self.assertEqual(review_streams.normalize_repo("owner/fain", cfg), "owner/fain")
        self.assertTrue(review_streams.same_repo("harness-core", "free-autonomy-harness/fah-core", cfg))
        bad = dict(cfg, repo_aliases={"free-autonomy-harness/old": "no-such-role"})
        with self.assertRaises(StreamConfigError):
            review_streams.normalize_repo("free-autonomy-harness/old", bad)


if __name__ == "__main__":
    unittest.main()
