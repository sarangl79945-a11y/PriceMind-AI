import html
import os
import re
import unittest
from decimal import Decimal
from unittest.mock import MagicMock, patch

from bs4 import BeautifulSoup

os.environ["SECRET_KEY"] = "test-only-pricemind-secret-key"

import app as application


class SmartProductSearchTests(unittest.TestCase):
    def setUp(self):
        application.app.config["TESTING"] = True
        self.client = application.app.test_client()
        self.forecast_patcher = patch(
            "app.load_dashboard_forecasts",
            side_effect=lambda _product_id, stores: {
                store_id: {
                    7: {"available": False, "reason": "Automatic history is insufficient."},
                    30: {"available": False, "reason": "Automatic history is insufficient."},
                }
                for store_id in stores
            },
        )
        self.forecast_patcher.start()

    def tearDown(self):
        self.forecast_patcher.stop()

    def _connection(self, rows, product=None):
        connection = MagicMock()
        cursor = connection.cursor.return_value
        cursor.fetchall.return_value = rows
        cursor.fetchone.return_value = product
        return connection, cursor

    def _saved_row(self, store_id, store_name, price):
        return {
            "product_id": 7,
            "store_id": store_id,
            "product_name": "Galaxy S24",
            "brand": "Samsung",
            "category": "Phone",
            "image_url": None,
            "store_name": store_name,
            "price": Decimal(str(price)),
            "product_url": f"https://{store_name.casefold()}.com/galaxy-s24",
            "original_price": None,
            "price_source": "manual",
            "last_updated": None,
        }

    def _live(self, name="iPhone 15", store="Amazon", url="https://amazon.in/dp/iphone15", **extra):
        return {
            "product_name": name,
            "brand": "Apple",
            "store_name": store,
            "price": 70000,
            "product_url": url,
            "search_provider": "Google Search",
            **extra,
        }

    def test_saved_product_is_one_keyboard_clickable_card_with_all_retailers(self):
        rows = [self._saved_row(1, "Amazon", 50000), self._saved_row(2, "Flipkart", 51000)]
        connection, cursor = self._connection(
            rows,
            {"product_id": 7, "product_name": "Galaxy S24", "brand": "Samsung",
             "category": "Phone", "image_url": None},
        )
        with patch.object(application, "get_db_connection", return_value=connection), \
             patch.object(application, "get_live_products", return_value=[]):
            response = self.client.get("/search?query=Galaxy%20S24&page=2&retailer=Amazon")

        self.assertEqual(response.status_code, 200)
        soup = BeautifulSoup(response.get_data(as_text=True), "html.parser")
        cards = soup.select("a.product-result-card")
        self.assertEqual(len(cards), 1)
        self.assertEqual(cards[0].get("href", "").split("?", 1)[0], "/products/7")
        self.assertEqual(cards[0].name, "a")  # native anchors are keyboard-focusable
        self.assertFalse(cards[0].find("a"), "product card must not contain nested links")
        self.assertIn("Amazon", cards[0].get_text())
        self.assertIn("Flipkart", cards[0].get_text())
        self.assertIn("₹50000.00", cards[0].get_text())
        self.assertTrue(cards[0].has_attr("href"))

        details_url = html.unescape(cards[0]["href"])
        with patch.object(application, "get_db_connection", return_value=connection), \
             patch.object(application, "analyze_price_history", return_value={
                 "observation_count": 0, "observations": [], "trend": "Insufficient data",
                 "highest_price": None, "lowest_price": None, "average_price": None,
                 "previous_price": None, "current_price": None, "price_change_percentage": None,
             }):
            details = self.client.get(details_url)
        self.assertEqual(details.status_code, 200)
        self.assertIn(b"Galaxy S24", details.data)
        self.assertIn(b"Back to Search Results", details.data)
        self.assertIn(b"page=2", details.data)
        self.assertIn(b"retailer=Amazon", details.data)
        self.assertTrue(cursor.close.called)

    def test_live_cards_group_exact_same_variant_across_retailers_and_open_details(self):
        connection, _ = self._connection([])
        live = [
            self._live(price=70000, original_price=75000, price_is_structured=True),
            self._live(store="Flipkart", url="https://flipkart.com/apple-iphone-15", price=69000),
        ]
        with patch.object(application, "get_db_connection", return_value=connection), \
             patch.object(application, "get_live_products", return_value=live):
            response = self.client.post("/search", data={"query": "iPhone 15"})

        soup = BeautifulSoup(response.get_data(as_text=True), "html.parser")
        cards = soup.select("a.product-result-card")
        self.assertEqual(len(cards), 1)
        self.assertIn("Amazon", cards[0].get_text())
        self.assertIn("Flipkart", cards[0].get_text())
        self.assertIn("6.7% off", cards[0].get_text())
        self.assertFalse(cards[0].find("a"))

        details = self.client.get(html.unescape(cards[0]["href"]))
        self.assertEqual(details.status_code, 200)
        self.assertIn(b"Temporary live listing", details.data)
        self.assertIn(b"Amazon", details.data)
        self.assertIn(b"Flipkart", details.data)
        self.assertIn(b"not been saved", details.data)
        self.assertIn(b'href="/search?query=iPhone+15"', details.data)

    def test_live_product_is_not_merged_with_a_saved_different_variant(self):
        saved = {
            "product_id": 7, "store_id": 1, "product_name": "Galaxy S24 128GB",
            "brand": "Samsung", "category": "Phone", "image_url": None,
            "store_name": "Amazon", "price": Decimal("50000"),
            "product_url": "https://amazon.in/s24-128", "original_price": None,
            "price_source": "manual", "last_updated": None,
        }
        live = {
            "product_name": "Galaxy S24 256GB", "brand": "Samsung",
            "store_name": "Flipkart", "price": 51000,
            "product_url": "https://flipkart.com/s24-256",
            "search_provider": "Google Search",
        }
        connection, _ = self._connection([saved])
        with patch.object(application, "get_db_connection", return_value=connection), \
             patch.object(application, "get_live_products", return_value=[live]):
            response = self.client.get("/search?query=Galaxy%20S24")
        soup = BeautifulSoup(response.get_data(as_text=True), "html.parser")
        cards = soup.select("a.product-result-card")
        self.assertEqual(len(cards), 2)
        self.assertIn("128GB", " ".join(card.get_text(" ") for card in cards))
        self.assertIn("256GB", " ".join(card.get_text(" ") for card in cards))

    def test_live_results_with_invalid_url_store_or_missing_name_are_omitted(self):
        invalid = [
            self._live(url="javascript:alert(1)"),
            self._live(store="Flipkart", url="https://amazon.in/wrong-retailer"),
            self._live(name="", url="https://amazon.in/no-name"),
            self._live(url="https://example.test/not-a-retailer"),
        ]
        connection, _ = self._connection([])
        with patch.object(application, "get_db_connection", return_value=connection), \
             patch.object(application, "get_live_products", return_value=invalid):
            response = self.client.get("/search?query=iPhone%2015")
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(b"/products/live/", response.data)
        self.assertNotIn(b"javascript:", response.data)

    def test_unstructured_google_original_price_does_not_show_discount(self):
        item = self._live(original_price=90000, price_is_structured=False)
        connection, _ = self._connection([])
        with patch.object(application, "get_db_connection", return_value=connection), \
             patch.object(application, "get_live_products", return_value=[item]):
            response = self.client.get("/search?query=iPhone%2015")
        page = response.get_data(as_text=True)
        self.assertNotIn("% off", page)
        self.assertNotIn("Recorded original price", page)

    def test_non_inr_provider_price_is_not_rendered_as_rupees(self):
        item = self._live(currency="USD", price=70000)
        connection, _ = self._connection([])
        with patch.object(application, "get_db_connection", return_value=connection), \
             patch.object(application, "get_live_products", return_value=[item]):
            response = self.client.get("/search?query=iPhone%2015")
        page = response.get_data(as_text=True)
        self.assertIn("Price not available yet.", page)
        self.assertNotIn("₹70000.00", page)

    def test_return_url_rejects_external_redirects_and_direct_details_fall_back_home(self):
        connection, _ = self._connection(
            [],
            {"product_id": 7, "product_name": "Galaxy S24", "brand": "Samsung",
             "category": "Phone", "image_url": None},
        )
        with patch.object(application, "get_db_connection", return_value=connection), \
             patch.object(application, "analyze_price_history", return_value={
                 "observation_count": 0, "observations": [], "trend": "Insufficient data",
             }):
            response = self.client.get("/products/7?return_to=https://evil.example")
        self.assertEqual(response.status_code, 200)
        soup = BeautifulSoup(response.get_data(as_text=True), "html.parser")
        back_link = next(
            link for link in soup.find_all("a")
            if "Back to Search Results" in link.get_text(" ", strip=True)
        )
        self.assertEqual(back_link["href"], "/")
        self.assertNotIn("evil.example", response.get_data(as_text=True))

    def test_tampered_or_expired_live_token_is_not_rendered(self):
        item = self._live()
        connection, _ = self._connection([])
        with patch.object(application, "get_db_connection", return_value=connection), \
             patch.object(application, "get_live_products", return_value=[item]):
            response = self.client.get("/search?query=iPhone%2015")
        soup = BeautifulSoup(response.get_data(as_text=True), "html.parser")
        token = soup.select_one("a.product-result-card")["href"].rsplit("/", 1)[-1]
        # Change a payload character rather than a trailing base64 character:
        # the latter can alter unused padding bits without changing decoded data.
        token_parts = token.split(".")
        payload_index = next(index for index, part in enumerate(token_parts) if part)
        payload = token_parts[payload_index]
        token_parts[payload_index] = ("A" if payload[0] != "A" else "B") + payload[1:]
        tampered = ".".join(token_parts)
        self.assertEqual(self.client.get(f"/products/live/{tampered}").status_code, 404)


if __name__ == "__main__":
    unittest.main()
