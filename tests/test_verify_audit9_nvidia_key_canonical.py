"""P4 audit9: селектор nvidia_key выбирает только канонический allowlist.

``_numbered`` раньше принимал любой ``NVIDIA_API_KEY_<digits>``: ``_0`` и
``_02`` (чётные) и ``_18`` (чётный) становились кандидатами Q2, причём
``_02`` возвращал несуществующее имя ``NVIDIA_API_KEY_2`` (схлопывание
leading zero), а ``_18`` вне allowlist ``1..16`` уходил в workflow и
падал уже на разрешении секрета. Мусорные имена должны игнорироваться, а
если канонических ключей нет — fail-closed ``ValueError``.
"""
from __future__ import annotations

import unittest

from scripts.nvidia_key import select_secret_name


class CanonicalNumberedNamesTest(unittest.TestCase):
    def test_zero_and_leading_zero_are_ignored(self) -> None:
        secrets = {"NVIDIA_API_KEY_0": "zero", "NVIDIA_API_KEY_02": "leading"}
        with self.assertRaises(ValueError):
            select_secret_name({}, secrets, "service")

    def test_out_of_range_index_is_ignored(self) -> None:
        secrets = {"NVIDIA_API_KEY_18": "outside", "NVIDIA_API_KEY_32": "far"}
        with self.assertRaises(ValueError):
            select_secret_name({}, secrets, "service")

    def test_garbage_does_not_shadow_canonical_key(self) -> None:
        secrets = {
            "NVIDIA_API_KEY_0": "zero",
            "NVIDIA_API_KEY_02": "leading",
            "NVIDIA_API_KEY_18": "outside",
            "NVIDIA_API_KEY_4": "four",
        }
        self.assertEqual(
            select_secret_name({}, secrets, "service", 0), "NVIDIA_API_KEY_4"
        )

    def test_leading_zero_never_aliases_canonical_name(self) -> None:
        # _02 не должен возвращаться как NVIDIA_API_KEY_2: такого секрета нет.
        secrets = {"NVIDIA_API_KEY_02": "leading"}
        with self.assertRaises(ValueError):
            select_secret_name({}, secrets, "service")

    def test_canonical_odd_and_even_still_work(self) -> None:
        secrets = {
            "NVIDIA_API_KEY_1": "one",
            "NVIDIA_API_KEY_2": "two",
            "NVIDIA_API_KEY_16": "sixteen",
        }
        self.assertEqual(
            select_secret_name({}, secrets, "issue", 0), "NVIDIA_API_KEY_1"
        )
        self.assertEqual(
            select_secret_name({}, secrets, "service", 0), "NVIDIA_API_KEY_2"
        )
        self.assertEqual(
            select_secret_name({}, secrets, "service", 1), "NVIDIA_API_KEY_16"
        )

    def test_upper_bound_17_is_not_selected(self) -> None:
        # Граница allowlist: _17 (нечётный) — вне 1..16, issue его не берёт.
        with self.assertRaises(ValueError):
            select_secret_name({}, {"NVIDIA_API_KEY_17": "x"}, "issue")
        with self.assertRaises(ValueError):
            select_secret_name({}, {"NVIDIA_API_KEY_17": "x"}, "service")

    def test_upper_bound_16_selected_in_service_and_15_in_issue(self) -> None:
        self.assertEqual(
            select_secret_name(
                {}, {"NVIDIA_API_KEY_16": "sixteen"}, "service"
            ),
            "NVIDIA_API_KEY_16",
        )
        self.assertEqual(
            select_secret_name(
                {}, {"NVIDIA_API_KEY_15": "fifteen"}, "issue"
            ),
            "NVIDIA_API_KEY_15",
        )

    def test_17_does_not_shadow_canonical_key(self) -> None:
        self.assertEqual(
            select_secret_name(
                {},
                {
                    "NVIDIA_API_KEY_17": "outside",
                    "NVIDIA_API_KEY_16": "sixteen",
                    "NVIDIA_API_KEY_15": "fifteen",
                },
                "service",
            ),
            "NVIDIA_API_KEY_16",
        )
        self.assertEqual(
            select_secret_name(
                {},
                {
                    "NVIDIA_API_KEY_17": "outside",
                    "NVIDIA_API_KEY_15": "fifteen",
                },
                "issue",
            ),
            "NVIDIA_API_KEY_15",
        )


if __name__ == "__main__":
    unittest.main()
