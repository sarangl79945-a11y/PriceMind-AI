import json
import unittest
from unittest.mock import patch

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


class TelegramOffersRouteTests(unittest.TestCase):
    def setUp(self):
        flask_app.app.config.update(TESTING=True)
        self.client = flask_app.app.test_client()

    def test_displays_saved_general_offer_and_safe_retailer_links(self):
        row = {
            "product_name": None, "price": None, "original_price": None,
            "retailer_name": "Myntra", "product_url": "javascript:alert(1)",
            "additional_retailer_urls": json.dumps(["https://myntra.com/sale", "//bad.example"]),
            "message_date": "2026-12-01", "image_available": True,
            "offer_type": "general_discount", "original_message": "Up to 80% off <script>alert(1)</script>",
        }
        connection = FakeConnection([row])
        with patch.object(flask_app, "get_db_connection", return_value=connection):
            response = self.client.get("/telegram-offers")
        page = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn("General offer", page)
        self.assertIn("Up to 80% off &lt;script&gt;alert(1)&lt;/script&gt;", page)
        self.assertIn('href="https://myntra.com/sale"', page)
        self.assertNotIn('href="javascript:', page)
        self.assertNotIn('href="//bad.example"', page)
        self.assertIn('rel="noopener noreferrer"', page)
        self.assertIn("Image available in Telegram", page)
        self.assertTrue(connection.closed)
        self.assertTrue(connection.test_cursor.closed)

    def test_empty_result_has_friendly_message(self):
        with patch.object(flask_app, "get_db_connection", return_value=FakeConnection([])):
            response = self.client.get("/telegram-offers")
        self.assertEqual(response.status_code, 200)
        self.assertIn("No saved Telegram offers yet", response.get_data(as_text=True))

    def test_database_error_shows_fallback_message(self):
        with patch.object(flask_app, "get_db_connection", side_effect=RuntimeError("database offline")):
            response = self.client.get("/telegram-offers")
        self.assertEqual(response.status_code, 200)
        self.assertIn("temporarily unavailable", response.get_data(as_text=True))
        self.assertNotIn("database offline", response.get_data(as_text=True))


if __name__ == "__main__":
    unittest.main()
