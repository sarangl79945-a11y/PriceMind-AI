"""Unit tests for services/telegram_product_matcher.py."""

import os
import sys
import unittest
from decimal import Decimal
from unittest.mock import MagicMock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from services.telegram_product_matcher import (
    calculate_verified_discount,
    detect_price_change,
    extract_model_variant,
    match_offer_to_product,
    record_telegram_price_observation,
)


class TestTelegramProductMatcher(unittest.TestCase):
    def test_extract_model_variant(self):
        self.assertEqual(extract_model_variant("Apple iPhone 15 (Black, 128 GB)"), "128GB")
        self.assertEqual(extract_model_variant("Samsung Galaxy S24 8GB RAM 256 GB"), "8GB 256GB")
        self.assertIsNone(extract_model_variant("Generic USB Cable"))

    def test_calculate_verified_discount(self):
        self.assertEqual(calculate_verified_discount(69999, 79900), Decimal("12.39"))
        self.assertIsNone(calculate_verified_discount(79900, 69999))
        self.assertIsNone(calculate_verified_discount(0, 69999))
        self.assertIsNone(calculate_verified_discount(None, 69999))

    def test_match_offer_to_product_exact_and_variant_mismatch(self):
        candidates = [
            {"product_id": 1, "product_name": "Apple iPhone 15 128GB"},
            {"product_id": 2, "product_name": "Apple iPhone 15 256GB"},
        ]
        exact = match_offer_to_product("Apple iPhone 15 128 GB", candidates)
        self.assertEqual(exact["matched_product_id"], 1)
        self.assertEqual(exact["match_status"], "matched")

        uncertain = match_offer_to_product("Apple iPhone 15 512 GB", candidates)
        self.assertIn(uncertain["match_status"], ("review", "unmatched"))

    def test_long_descriptive_offer_title_matches_concise_catalog_product(self):
        candidates = [
            {"product_id": 1, "product_name": "Apple iPhone 15 128GB"},
            {"product_id": 2, "product_name": "Apple iPhone 15 256GB"},
        ]
        long_title = "Apple iPhone 15 (Black, 128 GB) - Super Retina XDR Display, A16 Bionic Chip"
        res = match_offer_to_product(long_title, candidates)
        self.assertEqual(res["matched_product_id"], 1)
        self.assertIn(res["match_status"], ("matched", "review"))

        wrong_variant = "Apple iPhone 15 (Black, 256 GB) - Super Retina XDR Display"
        res_256 = match_offer_to_product(wrong_variant, candidates)
        self.assertEqual(res_256["matched_product_id"], 2)

    def test_detect_price_change(self):
        down = detect_price_change(79900, 69999)
        self.assertEqual(down["direction"], "down")
        self.assertEqual(down["difference"], Decimal("-9901.00"))
        self.assertIsNone(detect_price_change(None, 69999))

    def test_record_telegram_price_observation_uses_separate_source(self):
        mock_conn = MagicMock()
        mock_cursor = MagicMock()
        mock_conn.cursor.return_value = mock_cursor

        ok = record_telegram_price_observation(mock_conn, 1, 2, 69999, 79900)
        self.assertTrue(ok)
        sql = mock_cursor.execute.call_args[0][0]
        self.assertIn("'telegram_offer'", sql)
        mock_conn.commit.assert_called_once()


if __name__ == "__main__":
    unittest.main()
