import html
import os
import re
import unittest
from datetime import date, timedelta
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
        self.forecast_mock = self.forecast_patcher.start()
        self.persistence_patcher = patch(
            "app.persist_live_listing_observations", return_value={}
        )
        self.persistence_patcher.start()
        self.local_listings_patcher = patch(
            "app.find_local_shop_listings", return_value=[]
        )
        self.local_listings_patcher.start()

    def tearDown(self):
        self.forecast_patcher.stop()
        self.persistence_patcher.stop()
        self.local_listings_patcher.stop()

    def test_identity_normalizes_full_numeric_storage_units(self):
        self.assertEqual(
            application._identity_tokens("iPhone 15 128 GB", "Apple"),
            application._identity_tokens("iPhone 15 128GB", "Apple"),
        )
        self.assertEqual(
            application._identity_tokens("iPhone 15 256 GB", "Apple"),
            application._identity_tokens("iPhone 15 256GB", "Apple"),
        )
        self.assertNotEqual(
            application._identity_tokens("iPhone 15 128GB", "Apple"),
            application._identity_tokens("iPhone 15 256GB", "Apple"),
        )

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

    def _search_live(
        self, live_products, persisted_listing_ids, saved_rows=None, query="iPhone 15"
    ):
        connection, cursor = self._connection(saved_rows or [])
        with patch.object(application, "get_db_connection", return_value=connection), \
             patch.object(application, "get_live_products", return_value=live_products), \
             patch.object(
                 application,
                 "persist_live_listing_observations",
                 return_value=persisted_listing_ids,
             ):
            response = self.client.get("/search", query_string={"query": query})
        return BeautifulSoup(response.get_data(as_text=True), "html.parser"), cursor

    def _saved_live_row(self, store_id, store_name, price, url):
        return {
            "product_id": 7,
            "store_id": store_id,
            "product_name": "iPhone 15",
            "brand": "Apple",
            "category": "Phone",
            "image_url": None,
            "store_name": store_name,
            "price": Decimal(str(price)),
            "product_url": url,
            "original_price": None,
            "price_source": "automatic",
            "last_updated": None,
        }

    def _temporary_payload(self, card):
        token = card["href"].rsplit("/", 1)[-1]
        return application._live_product_serializer.loads(token)

    def test_home_primary_search_uses_only_product_name_and_keeps_manual_tracking_separate(self):
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)

        soup = BeautifulSoup(response.get_data(as_text=True), "html.parser")
        search_form = soup.select_one("#product-search-form")
        self.assertIsNotNone(search_form)
        self.assertEqual(search_form.get("action"), "/search")
        self.assertEqual(search_form.get("method"), "GET")
        self.assertEqual(
            [field.get("name") for field in search_form.select("input")],
            ["query"],
        )
        self.assertTrue(search_form.select_one('input[name="query"][required]'))
        self.assertIsNone(search_form.select_one('[name="image_url"], [name="product_url"]'))

        manual_section = soup.select_one("#manual-price-tracking")
        self.assertIsNotNone(manual_section)
        self.assertIsNotNone(manual_section.select_one('[name="image_url"]'))
        self.assertIsNotNone(manual_section.select_one('[name="product_url"]'))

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

    def test_all_live_offers_mapped_to_one_product_use_saved_details_and_forecasts(self):
        amazon_url = "https://amazon.in/dp/iphone15"
        flipkart_url = "https://flipkart.com/apple-iphone-15"
        live = [
            self._live(url=amazon_url, price=70000),
            self._live(store="Flipkart", url=flipkart_url, price=69000),
        ]
        soup, _ = self._search_live(
            live,
            {amazon_url: 7, flipkart_url: 7},
        )
        cards = soup.select("a.product-result-card")
        self.assertEqual(len(cards), 1)
        self.assertEqual(cards[0]["href"].split("?", 1)[0], "/products/7")
        self.assertIn("Amazon", cards[0].get_text())
        self.assertIn("Flipkart", cards[0].get_text())

        product = {
            "product_id": 7,
            "product_name": "iPhone 15",
            "brand": "Apple",
            "category": "Phone",
            "image_url": None,
        }
        saved_offers = [
            self._saved_live_row(1, "Amazon", 70000, amazon_url),
            self._saved_live_row(2, "Flipkart", 69000, flipkart_url),
        ]
        detail_connection, _ = self._connection(saved_offers, product)
        today = date.today().isoformat()
        target_date = date.today() + timedelta(days=7)
        self.forecast_mock.side_effect = None
        self.forecast_mock.return_value = {
            1: {
                7: {
                    "available": True,
                    "forecast": {
                        "predicted_price": Decimal("68000"),
                        "lower_bound": Decimal("67000"),
                        "upper_bound": Decimal("69000"),
                        "prediction_interval_level": Decimal("80"),
                        "horizon_days": 7,
                        "forecast_origin_date": today,
                        "prediction_date": target_date,
                        "training_observation_count": 30,
                        "model_name": "simple_exponential_smoothing",
                        "created_at": today,
                    },
                },
                30: {"available": False, "reason": "Insufficient history."},
            },
            2: {
                7: {"available": False, "reason": "Insufficient history."},
                30: {"available": False, "reason": "Insufficient history."},
            },
        }
        history = {
            "observation_count": 1,
            "observations": [{
                "price": Decimal("70000"),
                "recorded_at": today,
                "tracking_source": "automatic",
            }],
            "trend": "Insufficient data",
            "highest_price": Decimal("70000"),
            "lowest_price": Decimal("70000"),
            "average_price": Decimal("70000"),
            "previous_price": None,
            "current_price": Decimal("70000"),
            "price_change": None,
            "price_change_percentage": None,
            "price_volatility": None,
            "price_volatility_percentage": None,
            "source_counts": {"legacy": 0, "manual": 0, "automatic": 1},
            "last_collection_at": today,
            "data_quality": {},
            "weekly_trends": [],
            "monthly_trends": [],
        }
        with patch.object(application, "get_db_connection", return_value=detail_connection), \
             patch.object(application, "analyze_price_history", return_value=history):
            details = self.client.get(html.unescape(cards[0]["href"]))

        self.assertEqual(details.status_code, 200)
        self.assertIn(amazon_url.encode(), details.data)
        self.assertIn(flipkart_url.encode(), details.data)
        self.assertIn(b"\xe2\x82\xb968000.00", details.data)
        self.forecast_mock.assert_called_once_with(7, [1, 2])

    def test_only_some_mapped_offers_split_into_persistent_and_temporary_cards(self):
        amazon_url = "https://amazon.in/dp/iphone15"
        flipkart_url = "https://flipkart.com/apple-iphone-15"
        live = [
            self._live(url=amazon_url, price=70000),
            self._live(store="Flipkart", url=flipkart_url, price=69000),
        ]
        soup, _ = self._search_live(live, {amazon_url: 7})
        cards = soup.select("a.product-result-card")

        self.assertEqual(len(cards), 2)
        persistent = next(
            card
            for card in cards
            if card["href"].startswith("/products/")
            and "/products/live/" not in card["href"]
        )
        temporary = next(card for card in cards if "/products/live/" in card["href"])
        self.assertEqual(persistent["href"].split("?", 1)[0], "/products/7")
        self.assertIn("Amazon", persistent.get_text())
        self.assertNotIn("Flipkart", persistent.get_text())
        payload = self._temporary_payload(temporary)
        self.assertEqual(
            [(offer["store_name"], offer["product_url"]) for offer in payload["retailer_prices"]],
            [("Flipkart", flipkart_url)],
        )
        self.assertEqual(payload["retailer_prices"][0]["price"], "69000.00")

    def test_unmatched_offer_remains_temporary_when_a_saved_identity_exists(self):
        amazon_url = "https://amazon.in/dp/iphone15"
        flipkart_url = "https://flipkart.com/apple-iphone-15"
        live = [
            self._live(url=amazon_url, price=70000),
            self._live(store="Flipkart", url=flipkart_url, price=69000),
        ]
        saved_amazon = self._saved_live_row(1, "Amazon", 70000, amazon_url)
        soup, _ = self._search_live(
            live,
            {amazon_url: 7},
            saved_rows=[saved_amazon],
        )
        cards = soup.select("a.product-result-card")

        self.assertEqual(len(cards), 2)
        self.assertEqual(
            sum(card["href"].split("?", 1)[0] == "/products/7" for card in cards),
            1,
        )
        temporary = next(card for card in cards if "/products/live/" in card["href"])
        payload = self._temporary_payload(temporary)
        self.assertEqual(
            [(offer["store_name"], offer["product_url"]) for offer in payload["retailer_prices"]],
            [("Flipkart", flipkart_url)],
        )

    def test_offers_mapped_to_different_products_are_not_combined(self):
        amazon_url = "https://amazon.in/dp/iphone15"
        flipkart_url = "https://flipkart.com/apple-iphone-15"
        live = [
            self._live(url=amazon_url, price=70000),
            self._live(store="Flipkart", url=flipkart_url, price=69000),
        ]
        soup, _ = self._search_live(
            live,
            {amazon_url: 7, flipkart_url: 8},
        )
        cards = soup.select("a.product-result-card")

        self.assertEqual(len(cards), 2)
        by_product = {
            int(card["href"].split("?", 1)[0].rsplit("/", 1)[-1]): card
            for card in cards
        }
        self.assertEqual(set(by_product), {7, 8})
        self.assertIn("Amazon", by_product[7].get_text())
        self.assertNotIn("Flipkart", by_product[7].get_text())
        self.assertIn("Flipkart", by_product[8].get_text())
        self.assertNotIn("Amazon", by_product[8].get_text())

    def test_no_mapped_offers_remain_one_temporary_listing(self):
        amazon_url = "https://amazon.in/dp/iphone15"
        flipkart_url = "https://flipkart.com/apple-iphone-15"
        live = [
            self._live(url=amazon_url, price=70000),
            self._live(store="Flipkart", url=flipkart_url, price=69000),
        ]
        soup, _ = self._search_live(live, {})
        cards = soup.select("a.product-result-card")

        self.assertEqual(len(cards), 1)
        self.assertIn("/products/live/", cards[0]["href"])
        payload = self._temporary_payload(cards[0])
        self.assertEqual(
            {offer["product_url"] for offer in payload["retailer_prices"]},
            {amazon_url, flipkart_url},
        )

    def test_different_variants_keep_separate_persistent_routes(self):
        variant_128_url = "https://amazon.in/dp/iphone15-128"
        variant_256_url = "https://flipkart.com/apple-iphone-15-256"
        live = [
            self._live(name="iPhone 15 128GB", url=variant_128_url, price=70000),
            self._live(
                name="iPhone 15 256GB",
                store="Flipkart",
                url=variant_256_url,
                price=80000,
            ),
        ]
        soup, _ = self._search_live(
            live,
            {variant_128_url: 7, variant_256_url: 8},
        )
        cards = soup.select("a.product-result-card")

        self.assertEqual(len(cards), 2)
        by_product = {
            int(card["href"].split("?", 1)[0].rsplit("/", 1)[-1]): card
            for card in cards
        }
        self.assertIn("128GB", by_product[7].get_text())
        self.assertNotIn("256GB", by_product[7].get_text())
        self.assertIn("256GB", by_product[8].get_text())
        self.assertNotIn("128GB", by_product[8].get_text())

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
        self.assertIn(b"Market-Aware Probability Prediction", details.data)
        self.assertIn(b"no persistent product identity", details.data)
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
