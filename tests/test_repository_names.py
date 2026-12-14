"""Регрессия: живые ссылки fah-verify используют текущие имена репозиториев.

После rename `harness-core` → `fah-core` и `harness-work` → `fah-work`
промпты ревьюера не должны продолжать предлагать старые репозитории.
"""
from __future__ import annotations

import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
PROMPTS = {
    "kernel": ROOT / "review" / "kernel_review_prompt.md",
    "meta": ROOT / "review" / "meta_review_prompt.md",
    "target-register": ROOT / "review" / "target_register_review_prompt.md",
}


class RepositoryNameTest(unittest.TestCase):
    def test_kernel_prompts_use_fah_core(self) -> None:
        for name in ("kernel", "target-register"):
            with self.subTest(prompt=name):
                text = PROMPTS[name].read_text(encoding="utf-8")
                self.assertIn("fah-core", text)
                self.assertNotIn("harness-core", text)

    def test_meta_prompt_uses_fah_work(self) -> None:
        text = PROMPTS["meta"].read_text(encoding="utf-8")
        self.assertIn("fah-work", text)
        self.assertNotIn("harness-work", text)


if __name__ == "__main__":
    unittest.main()
