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

from scripts import static_site  # noqa: E402
from scripts.static_site import (  # noqa: E402
    MAX_HTML_BYTES,
    html_pages,
    link_problems,
    structure_problems,
)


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

    def test_percent_encoded_local_link_is_resolved_not_broken(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "my file.html").write_text(
                "<html><body>ok</body></html>", encoding="utf-8"
            )
            (root / "index.html").write_text(
                '<html><body><a href="my%20file.html">ok</a></body></html>',
                encoding="utf-8",
            )
            self.assertEqual(link_problems(root), [])

    def test_percent_encoded_missing_link_is_still_broken(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "index.html").write_text(
                '<html><body><a href="no%20such.html">broken</a></body></html>',
                encoding="utf-8",
            )
            self.assertEqual(
                link_problems(root),
                ["index.html: broken local link no%20such.html"],
            )

    def test_percent_encoded_nul_and_escape_are_reported_not_crash(self) -> None:
        # unquote мог бы превратить %00 в NUL (ValueError в lstat) или
        # %2F.. в выход за репозиторий: обе ссылки — проблема, не трейсбек.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "index.html").write_text(
                '<html><body><a href="x%00y.html">nul</a>'
                '<a href="..%2F..%2Fetc%2Fpasswd">up</a></body></html>',
                encoding="utf-8",
            )
            problems = link_problems(root)
            self.assertEqual(len(problems), 2, problems)
            self.assertTrue(any("x%00y.html" in p for p in problems), problems)
            self.assertTrue(
                any("..%2F..%2Fetc%2Fpasswd" in p for p in problems), problems
            )


class StrictStructureProblemsTest(unittest.TestCase):
    def test_strict_requires_html_entry_page_in_root(self) -> None:
        # HTML только во вложенном каталоге: контракт strict — входной
        # страницы в корне нет — ошибка (раньше возвращалось []).
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "docs").mkdir()
            (root / "docs" / "index.html").write_text(
                "<html><body>nested</body></html>", encoding="utf-8"
            )
            self.assertEqual(structure_problems(root), [])
            problems = structure_problems(root, strict=True)
            self.assertTrue(problems, "strict must flag missing root entry page")
            self.assertTrue(
                any("no HTML entry page" in problem for problem in problems),
                problems,
            )

    def test_strict_accepts_root_entry_page_with_nested_fragment(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "docs").mkdir()
            (root / "docs" / "fragment.html").write_text(
                "<div>fragment</div>", encoding="utf-8"
            )
            (root / "index.html").write_text(
                "<html><body>home</body></html>", encoding="utf-8"
            )
            self.assertEqual(structure_problems(root, strict=True), [])


class SymlinkDirectoryTest(unittest.TestCase):
    def test_html_pages_skip_symlink_directory(self) -> None:
        # Каталог-симлинк может вести вне checkout'а: его HTML не обходим.
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "root"
            root.mkdir()
            (root / "index.html").write_text(
                "<html><body>home</body></html>", encoding="utf-8"
            )
            outside = base / "outside"
            outside.mkdir()
            (outside / "secret.html").write_text(
                "<html><body>outside</body></html>", encoding="utf-8"
            )
            link = root / "linked"
            try:
                link.symlink_to(outside, target_is_directory=True)
            except (OSError, NotImplementedError):
                self.skipTest("symlinks are not supported on this platform")
            pages = [p.relative_to(root).as_posix() for p in html_pages(root)]
            self.assertEqual(pages, ["index.html"])
            self.assertEqual(link_problems(root), [])
            self.assertEqual(structure_problems(root, strict=True), [])


class BoundedPageReadTest(unittest.TestCase):
    """Bounded чтение HTML из недоверенного checkout'а (fail-closed)."""

    def _page(self, root: Path, filler: str) -> None:
        body = "<html><body>" + filler + "</body></html>"
        (root / "index.html").write_text(body, encoding="utf-8")

    def test_oversized_page_is_reported_not_oom(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "index.html").write_bytes(
                b"<html><body>" + b"x" * (MAX_HTML_BYTES + 1) + b"</body></html>"
            )
            for problems in (structure_problems(root), link_problems(root)):
                self.assertTrue(
                    any("exceeds size limit" in p for p in problems), problems
                )

    def test_page_exactly_at_limit_is_valid(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            head, tail = "<html><body>", "</body></html>"
            filler = "x" * (MAX_HTML_BYTES - len(head) - len(tail))
            self._page(root, filler)
            self.assertEqual((root / "index.html").stat().st_size, MAX_HTML_BYTES)
            self.assertEqual(structure_problems(root, strict=True), [])
            self.assertEqual(link_problems(root), [])

    def test_invalid_utf8_page_does_not_crash_and_keeps_verdict(self) -> None:
        # errors="replace" (прежняя семантика): нечитаемые байты не роняют
        # проверку, битая локальная ссылка всё равно даёт fail-closed вердикт.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "index.html").write_bytes(
                b"\xff\xfe<html><body>\x80"
                b'<a href="missing.html">x</a></body></html>'
            )
            self.assertEqual(structure_problems(root), [])
            self.assertEqual(
                link_problems(root),
                ["index.html: broken local link missing.html"],
            )

    def test_symlink_page_race_is_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "root"
            root.mkdir()
            outside = base / "outside.html"
            outside.write_text("<html><body>secret</body></html>", encoding="utf-8")
            link = root / "index.html"
            try:
                link.symlink_to(outside)
            except (OSError, NotImplementedError):
                self.skipTest("symlinks are not supported on this platform")
            with self.assertRaises(static_site.PageReadError):
                static_site._read(link)


if __name__ == "__main__":
    unittest.main()
