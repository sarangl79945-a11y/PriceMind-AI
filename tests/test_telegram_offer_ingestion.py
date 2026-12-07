import json
import sqlite3
import unittest
from datetime import datetime

from services.telegram_offer_service import ingest_messages


class FakeTelegramMessage:
    def __init__(self, message_id, body, *, photo=None, date=None):
        self.id = message_id
        self.message = body
        self.photo = photo
        self.date = date
        self.entities = []


TEST_SCHEMA = """CREATE TABLE telegram_offers (
 telegram_offer_id INTEGER PRIMARY KEY,
 telegram_message_id INTEGER NOT NULL, offer_index INTEGER NOT NULL,
 product_name TEXT, price NUMERIC, original_price NUMERIC,
 retailer_name TEXT, product_url TEXT, additional_retailer_urls TEXT NOT NULL,
 original_message TEXT NOT NULL, message_date TEXT, image_available INTEGER,
 offer_type TEXT, image_url TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP,
 updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
 UNIQUE(telegram_message_id, offer_index))"""


class TelegramOfferIngestionTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.execute(TEST_SCHEMA)
        self.messages = [
            FakeTelegramMessage(110, "Nike Shoes Rs. 2,499 https://amazon.in/shoes\nPuma Tee Rs. 999 https://myntra.com/tee"),
            FakeTelegramMessage(111, "Smartwatch Rs. 1,500 https://amazon.in/watch https://ajio.com/watch"),
            FakeTelegramMessage(112, "Up to 80% off across selected styles https://myntra.com https://ajio.com"),
        ]

    def tearDown(self):
        self.db.close()

    def test_ingestion_preserves_products_and_retailer_links(self):
        offers = ingest_messages(self.db, self.messages)
        self.assertEqual(len(offers), 4)
        rows = self.db.execute("SELECT telegram_message_id, offer_index, product_url, additional_retailer_urls, offer_type FROM telegram_offers ORDER BY telegram_message_id, offer_index").fetchall()
        self.assertEqual(len(rows), 4)
        self.assertEqual(rows[0][:2], (110, 0))
        smartwatch = rows[2]
        self.assertEqual(smartwatch[2], "https://amazon.in/watch")
        self.assertEqual(json.loads(smartwatch[3]), ["https://ajio.com/watch"])
        self.assertEqual(rows[3][4], "general_discount")

    def test_running_ingestion_twice_updates_without_duplicate_rows(self):
        ingest_messages(self.db, self.messages)
        ingest_messages(self.db, self.messages)
        count = self.db.execute("SELECT COUNT(*) FROM telegram_offers").fetchone()[0]
        self.assertEqual(count, 4)

    def test_message_level_image_is_not_assigned_to_multiple_product_cards(self):
        message = FakeTelegramMessage(
            120, "Camera Rs. 100 https://amazon.in/camera\nHeadphones Rs. 50 https://flipkart.com/headphones",
            photo=True,
        )
        message.image_url = "uploads/offers/" + "a" * 64 + ".jpg"
        offers = ingest_messages(self.db, [message])
        self.assertEqual(len(offers), 2)
        saved_paths = self.db.execute(
            "SELECT image_url FROM telegram_offers WHERE telegram_message_id = 120"
        ).fetchall()
        self.assertEqual(saved_paths, [(None,), (None,)])


if __name__ == "__main__":
    unittest.main()
