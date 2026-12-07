import json
import sqlite3
import unittest

from services.telegram_offer_storage import save_message_offers


SCHEMA = """CREATE TABLE telegram_offers (
 telegram_offer_id INTEGER PRIMARY KEY,
 telegram_message_id INTEGER NOT NULL,
 offer_index INTEGER NOT NULL,
 product_name TEXT, price NUMERIC, original_price NUMERIC,
 retailer_name TEXT, product_url TEXT,
 additional_retailer_urls TEXT NOT NULL, original_message TEXT NOT NULL,
 message_date TEXT, image_available INTEGER, offer_type TEXT, image_url TEXT,
 created_at TEXT DEFAULT CURRENT_TIMESTAMP, updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
 UNIQUE(telegram_message_id, offer_index))"""


class TelegramOfferStorageTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.execute(SCHEMA)

    def tearDown(self):
        self.db.close()

    def test_multiple_products_from_same_message_get_separate_rows(self):
        offers = [
            {"telegram_message_id": 23, "product_name": "Shoes", "price": 100, "offer_type": "product", "original_message": "Shoes and shirt"},
            {"telegram_message_id": 23, "product_name": "Shirt", "price": 50, "offer_type": "product", "original_message": "Shoes and shirt"},
        ]
        save_message_offers(self.db, offers)
        rows = self.db.execute("SELECT telegram_message_id, offer_index, product_name FROM telegram_offers ORDER BY offer_index").fetchall()
        self.assertEqual(rows, [(23, 0, "Shoes"), (23, 1, "Shirt")])

    def test_rerun_updates_same_record_instead_of_duplicating(self):
        offer = {"telegram_message_id": 9, "product_name": "Old name", "original_message": "source", "offer_type": "product"}
        save_message_offers(self.db, [offer])
        offer["product_name"] = "Updated name"
        save_message_offers(self.db, [offer])
        row = self.db.execute("SELECT COUNT(*), product_name FROM telegram_offers").fetchone()
        self.assertEqual(row, (1, "Updated name"))

    def test_general_discount_with_null_price_and_urls_is_saved(self):
        offer = {"telegram_message_id": 4, "product_name": None, "price": None,
                 "original_price": None, "other_product_urls": ["https://myntra.com", "https://ajio.com"],
                 "original_message": "Up to 80% off", "offer_type": "general_discount"}
        save_message_offers(self.db, [offer])
        row = self.db.execute("SELECT price, offer_type, additional_retailer_urls FROM telegram_offers").fetchone()
        self.assertIsNone(row[0])
        self.assertEqual(row[1], "general_discount")
        self.assertEqual(json.loads(row[2]), ["https://myntra.com/", "https://ajio.com/"])

    def test_missing_message_id_is_rejected(self):
        with self.assertRaises(ValueError):
            save_message_offers(self.db, [{"product_name": "No ID"}])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM telegram_offers").fetchone()[0], 0)

    def test_image_path_is_saved_and_preserved_on_repeat_without_new_image(self):
        offer = {"telegram_message_id": 5, "product_name": "Camera", "image_url": "uploads/offers/a.jpg"}
        save_message_offers(self.db, [offer])
        offer["image_url"] = None
        save_message_offers(self.db, [offer])
        self.assertEqual(self.db.execute("SELECT image_url FROM telegram_offers").fetchone()[0], "uploads/offers/a.jpg")

    def test_duplicate_primary_and_tracking_urls_are_removed_before_storage(self):
        offer = {
            "telegram_message_id": 6,
            "product_url": "https://www.amazon.in/dp/ABC?utm_source=feed&variant=blue",
            "other_product_urls": [
                "https://amazon.in/dp/ABC?ref=telegram&variant=blue",
                "https://www.flipkart.com/item?pid=SKU-1&utm_medium=share",
                "https://flipkart.com/item?pid=SKU-1",
            ],
        }
        save_message_offers(self.db, [offer])
        primary, additional = self.db.execute(
            "SELECT product_url, additional_retailer_urls FROM telegram_offers"
        ).fetchone()
        self.assertEqual(primary, "https://amazon.in/dp/ABC?variant=blue")
        self.assertEqual(json.loads(additional), ["https://flipkart.com/item?pid=SKU-1"])


if __name__ == "__main__":
    unittest.main()
