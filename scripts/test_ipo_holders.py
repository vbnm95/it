from datetime import date
from decimal import Decimal
import unittest

from dart_client import DARTClient


class IpoHolderTests(unittest.TestCase):
    def parse(self, *rows: list[str]):
        parsed, _ = DARTClient()._parse_ipo_holder_table(
            table=[
                ["주주명", "공모 전 주식수", "공모 전 지분율", "공모 후 주식수", "공모 후 지분율"],
                *rows,
            ],
            rcept_no="20250512000574",
            source_date=date(2025, 5, 12),
        )
        return [(row["base_shares"], row["base_pct"]) for row in parsed]

    def test_pre_ipo_stake_is_not_added_to_post_ipo_total(self):
        rows = self.parse(
            ["주주A", "48,891,724", "67.22%", "48,891,724", "66.97%"],
            ["주주B", "9,140,482", "12.57%", "-", "-"],
            ["주주C", "4,948,350", "6.80%", "4,948,350", "6.78%"],
            ["합계", "62,980,556", "86.59%", "53,840,074", "73.75%"],
        )
        self.assertEqual(len(rows), 2)
        self.assertEqual(sum(pct for _, pct in rows), Decimal("73.75"))

    def test_zero_percent_does_not_restore_pre_ipo_shares(self):
        rows = self.parse(
            ["주주A", "866,120주", "6.53%", "-", "0.00%"],
            ["주주B", "300", "0.00%", "300", "0.00%"],
            ["주주C", "500", "0.20%", "0", "0.00%"],
        )
        self.assertEqual(rows, [(None, 0), (300, 0), (0, 0)])

    def test_only_after_values_contribute_when_names_repeat(self):
        rows = self.parse(
            ["주주A", "2,000", "2%", "-", "-"],
            ["주주A", "1,000", "1%", "500", "0.45%"],
            ["주주B", "1,000", "1%", "", ""],
        )
        self.assertEqual(rows, [(500, Decimal("0.45"))])


if __name__ == "__main__":
    unittest.main()
