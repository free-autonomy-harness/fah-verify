"""fah-verify#58: проверка утверждений об отсутствии символов по полному файлу.

Живой случай fah-shell#54: ревьюер увидел только hunk'и patch'а и решил, что
``contextlib`` не импортирован, хотя ``import contextlib`` есть в файле на
exact head вне показанного контекста. Здесь проверяется:

- разбор только явных формулировок «символа нет» (размытые причины не
  трогаются);
- поиск module-level импортов/определений в полном тексте файла;
- доказательство присутствия строится только когда символ реально
  используется и реально найден; иначе reject остаётся (fail-closed).
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import meta_review  # noqa: E402

HEAD_SHA = "a" * 40
REPO = "free-autonomy-harness/fah-shell"

SHELL54_REASON = (
    "тесты используют contextlib.redirect_stdout без импорта contextlib"
)


def diff_section(path: str, added: str) -> str:
    return (
        f"diff --git a/{path} b/{path}\n"
        f"--- a/{path}\n"
        f"+++ b/{path}\n"
        "@@ -1610,1 +1610,2 @@\n"
        " old line\n"
        f"+{added}\n"
    )


class FakeGH:
    """Минимальный gh: только get_file_text (полный файл на head)."""

    def __init__(
        self,
        texts: dict[str, str] | None = None,
        error: Exception | None = None,
    ) -> None:
        self.texts = dict(texts or {})
        self.error = error
        self.calls: list[tuple[str, str, str]] = []

    def get_file_text(self, repo: str, path: str, ref: str) -> str:
        self.calls.append((repo, path, ref))
        if self.error is not None:
            raise self.error
        if path not in self.texts:
            raise meta_review.ReviewError(f"no content for {path}")
        return self.texts[path]


class AbsenceClaimSymbolsTest(unittest.TestCase):
    """Только явные утверждения об отсутствии дают символ для проверки."""

    def test_shell54_reason_extracts_contextlib(self) -> None:
        self.assertEqual(
            meta_review._absence_claim_symbols(SHELL54_REASON), ["contextlib"]
        )

    def test_english_and_dotted_forms(self) -> None:
        self.assertEqual(
            meta_review._absence_claim_symbols("missing import json"), ["json"]
        )
        self.assertEqual(
            meta_review._absence_claim_symbols(
                "`contextlib.redirect_stdout` is not imported"
            ),
            ["contextlib.redirect_stdout"],
        )
        self.assertEqual(
            meta_review._absence_claim_symbols("helper не определён"), ["helper"]
        )

    def test_trailing_punctuation_is_not_part_of_symbol(self) -> None:
        self.assertEqual(
            meta_review._absence_claim_symbols("тест без импорта contextlib."),
            ["contextlib"],
        )

    def test_substantive_reason_has_no_symbols(self) -> None:
        for reason in (
            "правило противоречит уроку",
            "diff ослабляет guard-проверку",
            "не хватает тестов на новую ветку",
        ):
            with self.subTest(reason=reason):
                self.assertEqual(meta_review._absence_claim_symbols(reason), [])


class ModuleSymbolEvidenceTest(unittest.TestCase):
    """Module-level импорт/определение в полном тексте файла."""

    def test_plain_import(self) -> None:
        text = "import io\nimport contextlib\n"
        self.assertEqual(
            meta_review._module_symbol_evidence(text, "contextlib"),
            (2, "import contextlib"),
        )

    def test_from_import_provides_dotted_attribute(self) -> None:
        text = "from contextlib import redirect_stdout\n"
        self.assertEqual(
            meta_review._module_symbol_evidence(
                text, "contextlib.redirect_stdout"
            ),
            (1, "from contextlib import redirect_stdout"),
        )

    def test_import_alias_binds_alias(self) -> None:
        text = "import contextlib as ctx\n"
        self.assertIsNone(
            meta_review._module_symbol_evidence(text, "contextlib")
        )
        self.assertEqual(
            meta_review._module_symbol_evidence(text, "ctx"), (1, text.strip())
        )

    def test_comma_import(self) -> None:
        text = "import json, contextlib\n"
        self.assertEqual(
            meta_review._module_symbol_evidence(text, "contextlib"),
            (1, "import json, contextlib"),
        )

    def test_indented_import_is_not_module_level(self) -> None:
        text = "def f():\n    import contextlib\n    return contextlib\n"
        self.assertIsNone(
            meta_review._module_symbol_evidence(text, "contextlib")
        )

    def test_definitions(self) -> None:
        text = "def helper():\n    return 1\n\nclass Widget:\n    pass\n\nX = 1\n"
        self.assertEqual(
            meta_review._module_symbol_evidence(text, "helper"),
            (1, "def helper():"),
        )
        self.assertEqual(
            meta_review._module_symbol_evidence(text, "Widget"),
            (4, "class Widget:"),
        )
        self.assertEqual(
            meta_review._module_symbol_evidence(text, "X"), (7, "X = 1")
        )

    def test_annotation_without_value_does_not_bind(self) -> None:
        self.assertIsNone(
            meta_review._module_symbol_evidence("x: int\n", "x")
        )

    def test_missing_symbol(self) -> None:
        self.assertIsNone(
            meta_review._module_symbol_evidence("import io\n", "contextlib")
        )


class SymbolUsedTest(unittest.TestCase):
    def test_word_boundary(self) -> None:
        self.assertTrue(
            meta_review._symbol_used("x = contextlib.redirect_stdout", "contextlib")
        )
        self.assertFalse(
            meta_review._symbol_used("x = contextlibs", "contextlib")
        )
        self.assertFalse(meta_review._symbol_used("", "contextlib"))


class AbsenceRefutationNoteTest(unittest.TestCase):
    """Доказательство присутствия: только полный файл, иначе пусто."""

    PATH = "tests/test_publish_lessons.py"

    def _note(self, gh: FakeGH, reasons, *, files=None, diff=None) -> str:
        return meta_review._absence_refutation_note(
            reasons,
            files=files if files is not None else [self.PATH],
            diff_text=(
                diff
                if diff is not None
                else diff_section(
                    self.PATH, "    contextlib.redirect_stdout(io.StringIO())"
                )
            ),
            gh=gh,
            repo=REPO,
            ref=HEAD_SHA,
            cache={},
        )

    def test_import_outside_hunk_is_refuted_with_evidence(self) -> None:
        gh = FakeGH(
            {self.PATH: "import io\nimport contextlib\n\n\ndef test_x():\n    pass\n"}
        )
        note = self._note(gh, [SHELL54_REASON])
        self.assertIn("ПРОВЕРКА ОТСУТСТВИЯ СИМВОЛОВ", note)
        self.assertIn(f"{self.PATH}:2: import contextlib", note)
        self.assertIn(HEAD_SHA, note)
        self.assertEqual(gh.calls, [(REPO, self.PATH, HEAD_SHA)])

    def test_truly_missing_import_is_not_refuted(self) -> None:
        gh = FakeGH({self.PATH: "import io\n\n\ndef test_x():\n    pass\n"})
        self.assertEqual(self._note(gh, [SHELL54_REASON]), "")
        # Проверка была (файл реально прочитан), но присутствие не доказано.
        self.assertEqual(gh.calls, [(REPO, self.PATH, HEAD_SHA)])

    def test_indented_import_does_not_refute(self) -> None:
        gh = FakeGH(
            {self.PATH: "def test_x():\n    import contextlib\n    return contextlib\n"}
        )
        self.assertEqual(self._note(gh, [SHELL54_REASON]), "")

    def test_substantive_reason_is_untouched_and_no_fetch(self) -> None:
        gh = FakeGH({self.PATH: "import contextlib\n"})
        self.assertEqual(
            self._note(gh, ["правило размытое и противоречит задаче"]), ""
        )
        self.assertEqual(gh.calls, [])

    def test_mixed_reasons_are_untouched(self) -> None:
        # Одна содержательная причина отменяет весь разбор: не глушим reject.
        gh = FakeGH({self.PATH: "import contextlib\n"})
        self.assertEqual(
            self._note(gh, [SHELL54_REASON, "тест ослаблен"]), ""
        )
        self.assertEqual(gh.calls, [])

    def test_fetch_error_keeps_reject(self) -> None:
        gh = FakeGH(error=meta_review.ReviewError("API down"))
        self.assertEqual(self._note(gh, [SHELL54_REASON]), "")

    def test_symbol_not_in_shown_diff_is_not_checked(self) -> None:
        gh = FakeGH({self.PATH: "import contextlib\n"})
        diff = diff_section("other.py", "unrelated change")
        self.assertEqual(self._note(gh, [SHELL54_REASON], diff=diff), "")
        self.assertEqual(gh.calls, [])


if __name__ == "__main__":
    unittest.main()
