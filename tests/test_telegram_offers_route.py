import json
import os
import unittest
from unittest.mock import patch

os.environ["SECRET_KEY"] = "test-only-pricemind-secret-key"

import app as flask_app


class FakeCursor:
    def __init__(self, rows):
        self.rows = rows
        self.sql = None
        self.closed = False

    def execute(self, sql):
        self.sql = sql

    def fetchall(self):
        return self.rows

    def close(self):
        self.closed = True


class FakeConnection:
    def __init__(self, rows):
        self.test_cursor = FakeCursor(rows)
        self.closed = False

    def cursor(self, dictionary=False):
        if not dictionary:
            raise AssertionError("route should request dictionary rows")
        return self.test_cursor

    def close(self):
        self.closed = True


class TodaysBestDealsRouteTests(unittest.TestCase):
    def setUp(self):
        flask_app.app.config.update(TESTING=True)
        self.client = flask_app.app.test_client()

    def test_legacy_telegram_offers_url_redirects_to_current_deals_page(self):
        response = self.client.get("/telegram-offers")

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], "/today-best-deals")

    def test_product_name_fallback_price_discount_and_retailer_render(self):
        row = {
            "product_name": "Pixel 9 Pro",
            "price": "800.00",
            "original_price": "1000.00",
            "retailer_name": "Amazon",
            "product_url": "https://amazon.in/dp/PIXEL9?utm_source=telegram",
            "additional_retailer_urls": json.dumps([
                "https://amazon.in/dp/PIXEL9?ref=share",
                "https://flipkart.com/item?pid=PIXEL9&utm_medium=share",
                "https://www.flipkart.com/item?pid=PIXEL9",
                "javascript:alert(1)",
            ]),
            "offer_type": "product",
            # Legacy fields may exist in rows but are deliberately not rendered.
            "image_url": "uploads/offers/unused.jpg",
            "telegram_message_id": 41,
        }
        connection = FakeConnection([row])
        with patch.object(flask_app, "get_db_connection", return_value=connection):
            response = self.client.get("/today-best-deals")
        page = response.get_data(as_text=True)

        self.assertEqual(response.status_code, 200)
        self.assertIn("Today's Best Deals", page)
        self.assertIn("Pixel 9 Pro", page)
        self.assertIn("Product details are not available.", page)
        self.assertIn("Offer price: &#8377;800.00", page)
        self.assertIn("Original price: &#8377;1000.00", page)
        self.assertIn("20% off", page)
        self.assertIn("Amazon", page)
        self.assertIn('href="https://amazon.in/dp/PIXEL9"', page)
        self.assertEqual(page.count("View Deal"), 1)
        self.assertEqual(page.count("Compare Retailers"), 1)
        self.assertEqual(page.count('href="https://flipkart.com/item?pid=PIXEL9"'), 1)
        self.assertNotIn("javascript:", page)
        self.assertNotIn("Telegram", page)
        self.assertNotIn("LootScanner", page)
        self.assertNotIn("41", page)
        self.assertTrue(connection.closed)
        self.assertTrue(connection.test_cursor.closed)

    def test_missing_price_does_not_invent_amount_or_discount(self):
        row = {
            "product_name": "Camera",
            "price": None,
            "original_price": None,
            "retailer_name": "Myntra",
            "product_url": "https://myntra.com/camera",
            "additional_retailer_urls": "[]",
            "offer_type": "product",
        }
        with patch.object(flask_app, "get_db_connection", return_value=FakeConnection([row])):
            page = self.client.get("/today-best-deals").get_data(as_text=True)
        self.assertIn("Camera", page)
        self.assertNotIn("Offer price:", page)
        self.assertNotIn("Original price:", page)
        self.assertNotIn("% off", page)
        self.assertNotIn("&#8377;None", page)

    def test_inconsistent_prices_do_not_produce_discount(self):
        row = {
            "product_name": "Headphones", "price": 120, "original_price": 100,
            "retailer_name": "Amazon", "product_url": None,
            "additional_retailer_urls": "[]", "offer_type": "product",
        }
        with patch.object(flask_app, "get_db_connection", return_value=FakeConnection([row])):
            page = self.client.get("/today-best-deals").get_data(as_text=True)
        self.assertIn("Offer price:", page)
        self.assertIn("Original price:", page)
        self.assertNotIn("% off", page)

    def test_general_discount_remains_visible_without_invented_product_or_price(self):
        row = {
            "product_name": None, "price": None, "original_price": None,
            "retailer_name": "Myntra", "product_url": "javascript:alert(1)",
            "additional_retailer_urls": json.dumps(["https://myntra.com/sale", "//bad.example"]),
            "offer_type": "general_discount",
            "original_message": "Do not render the original message",
        }
        with patch.object(flask_app, "get_db_connection", return_value=FakeConnection([row])):
            page = self.client.get("/today-best-deals").get_data(as_text=True)
        self.assertIn("General discount offer", page)
        self.assertIn("Offer details are not available.", page)
        self.assertNotIn("Special deal", page)
        self.assertNotIn("Do not render the original message", page)
        self.assertNotIn("Offer price:", page)
        self.assertNotIn("% off", page)
        self.assertIn('href="https://myntra.com/sale"', page)
        self.assertNotIn("href=\"javascript:", page)
        self.assertNotIn('href="//bad.example"', page)
        self.assertIn("Compare Retailers", page)

    def test_no_images_placeholders_or_image_error_javascript_are_rendered(self):
        row = {
            "product_name": "Camera", "price": None, "original_price": None,
            "retailer_name": None, "product_url": None,
            "additional_retailer_urls": "[]", "offer_type": "product",
            "image_url": "C:\\private\\image.jpg",
        }
        with patch.object(flask_app, "get_db_connection", return_value=FakeConnection([row])):
            page = self.client.get("/today-best-deals").get_data(as_text=True)
        self.assertNotIn("<img", page.lower())
        self.assertNotIn("Image unavailable", page)
        self.assertNotIn("/static/uploads/", page)
        self.assertNotIn("onerror", page.lower())
        self.assertNotIn("C:\\private", page)

    def test_route_reads_saved_offers_without_mutating_records_or_calling_telegram(self):
        connection = FakeConnection([])
        with patch.object(flask_app, "get_db_connection", return_value=connection), \
             patch("services.telegram_offer_service.TelegramClient") as telegram_client:
            response = self.client.get("/today-best-deals")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(connection.test_cursor.sql.lstrip().startswith("SELECT"))
        self.assertNotIn("UPDATE", connection.test_cursor.sql.upper())
        self.assertNotIn("INSERT", connection.test_cursor.sql.upper())
        telegram_client.assert_not_called()
        self.assertNotIn("telegram_message_id", connection.test_cursor.sql.lower())
        self.assertNotIn("original_message", connection.test_cursor.sql.lower())
        self.assertNotIn("image_url", connection.test_cursor.sql.lower())

    def test_empty_result_and_database_error_have_friendly_fallbacks(self):
        with patch.object(flask_app, "get_db_connection", return_value=FakeConnection([])):
            empty_page = self.client.get("/today-best-deals")
        self.assertEqual(empty_page.status_code, 200)
        self.assertIn("No deals available yet", empty_page.get_data(as_text=True))

        with patch.object(flask_app, "get_db_connection", side_effect=RuntimeError("database offline")):
            error_page = self.client.get("/today-best-deals")
        self.assertEqual(error_page.status_code, 200)
        self.assertIn("temporarily unavailable", error_page.get_data(as_text=True))
        self.assertNotIn("database offline", error_page.get_data(as_text=True))


if __name__ == "__main__":
    unittest.main()
