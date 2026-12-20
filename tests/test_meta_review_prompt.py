"""Контракт prompt meta-review: ссылки на код ревьюера и отсутствие запрещённого.

Prompt не дублирует детали реализации, но обязан указывать, где они живут:
chunking/finalize_verdict/публикация результата в meta_review, выбор потока и
lease в review_streams, сверка head SHA через API. При этом prompt не место для
секретов/значений и инструкций обойти гейт или смержить вручную.
"""
from __future__ import annotations

import re
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
PROMPT = ROOT / "review" / "meta_review_prompt.md"

# Ссылки на код, которые prompt обязан сохранять: ревьюер сверяется с ними,
# когда текст prompt'а неоднозначен.
CODE_REFERENCES = (
    "scripts/meta_review.py",
    "scripts/review_streams.py",
    "chunking",
    "finalize_verdict",
    "artifact",
    "lease",
)

# Запрещённые строки: имена env-ключей и токен-подобные префиксы (значения
# секретов в prompt не попадают никогда), а также инструкции обойти гейт или
# смержить вручную.
FORBIDDEN = (
    "REVIEW_API_KEY",
    "SUBQ_API_KEY",
    "NVIDIA_API_KEY",
    "ghp_",
    "gho_",
    "ghs_",
    "github_pat_",
    "-----BEGIN",
    "bypass",
    "FORCE_MERGE",
    "force merge",
    "manual merge",
    "merge manually",
    "ручной merge",
    "обойти гейт",
    "обход гейта",
)

# Токен-подобные значения: длинные hex/base64-хвосты и "sk-..." ключи.
TOKEN_LIKE = re.compile(
    r"(?:gh[pousr]_[A-Za-z0-9]{20,}|sk-[A-Za-z0-9_-]{20,}|[A-Fa-f0-9]{32,})"
)


class MetaReviewPromptCodeReferencesTest(unittest.TestCase):
    def setUp(self) -> None:
        self.text = PROMPT.read_text(encoding="utf-8")

    def test_prompt_references_reviewer_code(self) -> None:
        for reference in CODE_REFERENCES:
            with self.subTest(reference=reference):
                self.assertIn(reference, self.text)

    def test_prompt_points_to_head_sha_check_via_api(self) -> None:
        lowered = self.text.lower()
        self.assertIn("head sha", lowered)
        self.assertIn("api", lowered)

    def test_prompt_has_no_secrets_or_gate_bypass(self) -> None:
        lowered = self.text.lower()
        for forbidden in FORBIDDEN:
            with self.subTest(forbidden=forbidden):
                self.assertNotIn(forbidden.lower(), lowered)

    def test_prompt_has_no_token_like_values(self) -> None:
        self.assertIsNone(TOKEN_LIKE.search(self.text))


if __name__ == "__main__":
    unittest.main()
