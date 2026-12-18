"""Unit-тесты scripts/static_site.py: относительный root в проверке ссылок.

Регрессия: `_local_target` сравнивал resolved-кандидата с неresolved root,
поэтому `link_problems(Path("."))` давал ложное «link leaves the repository»
для ссылок внутри репозитория. CLI спасал `root.resolve()` в `main`, а
библиотечный вызов ломался. Эталон фикса: fah-core#320 (verify/site_checks.py).
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts.static_site import link_problems  # noqa: E402


class RelativeRootLinkProblemsTest(unittest.TestCase):
    def test_relative_root_dot_does_not_false_positive_outside_repo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "about.html").write_text("<html><body>about</body></html>", encoding="utf-8")
            (root / "index.html").write_text(
                '<html><body><a href="about.html">about</a><a href="../out">out</a></body></html>',
                encoding="utf-8",
            )
            prev_cwd = Path.cwd()
            os.chdir(root)
            try:
                self.assertEqual(
                    link_problems(Path(".")),
                    ["index.html: link leaves the repository: ../out"],
                )
            finally:
                os.chdir(prev_cwd)

    def test_traversal_outside_repository_reported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "site"
            root.mkdir()
            (base / "secret.txt").write_text("secret", encoding="utf-8")
            (root / "index.html").write_text(
                '<html><body><a href="../secret.txt">leak</a></body></html>',
                encoding="utf-8",
            )
            self.assertEqual(
                link_problems(root),
                ["index.html: link leaves the repository: ../secret.txt"],
            )

    def test_symlink_root_links_inside_repo_are_not_reported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            real = base / "real"
            real.mkdir()
            (real / "about.html").write_text("<html><body>about</body></html>", encoding="utf-8")
            (real / "index.html").write_text(
                '<html><body><a href="about.html">about</a></body></html>',
                encoding="utf-8",
            )
            link = base / "link"
            try:
                link.symlink_to(real, target_is_directory=True)
            except (OSError, NotImplementedError):
                self.skipTest("symlinks are not supported on this platform")
            self.assertEqual(link_problems(link), [])

    def test_absolute_root_behaviour_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "about.html").write_text("<html><body>about</body></html>", encoding="utf-8")
            (root / "index.html").write_text(
                '<html><body>'
                '<a href="about.html">ok</a>'
                '<a href="missing.html">broken</a>'
                '<a href="https://example.com">ext</a>'
                '<a href="mailto:user@example.com">mail</a>'
                '<a href="#top">anchor</a>'
                '<a href="/repo/page.html">abs</a>'
                "</body></html>",
                encoding="utf-8",
            )
            self.assertEqual(
                link_problems(root),
                ["index.html: broken local link missing.html"],
            )


if __name__ == "__main__":
    unittest.main()
