"""Focused route tests for product details and historical price display."""

import os
import unittest
from datetime import datetime
from decimal import Decimal
from unittest.mock import MagicMock, patch

os.environ["SECRET_KEY"] = "test-only-pricemind-secret-key"

import app as application


class ProductDetailsRouteTests(unittest.TestCase):
    def setUp(self):
        application.app.config["TESTING"] = True
        self.client = application.app.test_client()
        self.forecast_patcher = patch(
            "app.load_dashboard_forecasts",
            side_effect=lambda _product_id, stores: {
                store_id: {
                    7: {"available": False, "reason": "Collect at least 30 valid automatic observations."},
                    30: {"available": False, "reason": "Collect at least 90 valid automatic observations."},
                }
                for store_id in stores
            },
        )
        self.load_forecasts = self.forecast_patcher.start()

    def tearDown(self):
        self.forecast_patcher.stop()

    def _mock_product_database(self, product=None, offers=None):
        connection = MagicMock()
        cursor = connection.cursor.return_value
        cursor.fetchone.return_value = product
        cursor.fetchall.return_value = offers or []
        return connection, cursor

    def _offer(self, store_id, name, price, *, original_price=None, product_url=None, last_updated=None):
        return {
            "store_id": store_id,
            "store_name": name,
            "price": Decimal(str(price)),
            "last_updated": last_updated or datetime(2026, 2, 1),
            "original_price": Decimal(str(original_price)) if original_price is not None else None,
            "product_url": product_url,
            "price_source": "manual",
        }

    def _history(self, store_id, price, *, count=2, trend="Increasing"):
        timestamp = datetime(2026, 1, 1)
        observations = [
            {"price": Decimal(str(price)), "recorded_at": timestamp},
        ]
        if count > 1:
            observations.append({"price": Decimal(str(price + 10)), "recorded_at": datetime(2026, 1, 2)})
        return {
            "store_id": store_id,
            "observation_count": count,
            "observations": observations,
            "highest_price": max(item["price"] for item in observations),
            "lowest_price": min(item["price"] for item in observations),
            "average_price": sum((item["price"] for item in observations), Decimal(0)) / count,
            "previous_price": observations[-2]["price"] if count > 1 else None,
            "current_price": observations[-1]["price"],
            "price_change_percentage": Decimal("10") if count > 1 else None,
            "price_change": Decimal("10") if count > 1 else None,
            "price_volatility": Decimal("5") if count > 1 else None,
            "price_volatility_percentage": Decimal("5") if count > 1 else None,
            "trend": trend if count > 1 else "Insufficient data",
            "source_counts": {"legacy": 1, "manual": 0, "automatic": max(0, count - 1)},
            "last_collection_at": timestamp if count > 1 else None,
            "data_quality": {"invalid_observation_count": 0, "duplicate_timestamp_count": 0},
            "weekly_trends": [],
            "monthly_trends": [],
        }

    @patch("app.analyze_price_history")
    @patch("app.get_db_connection")
    def test_valid_product_renders_details_and_history(self, get_connection, analyze):
        connection, cursor = self._mock_product_database(
            {"product_id": 7, "product_name": "Example Phone", "brand": "Example",
             "category": "Phones", "image_url": "https://example.test/phone.jpg"},
            [self._offer(2, "Store A", 100)],
        )
        get_connection.return_value = connection
        analyze.return_value = self._history(2, 90)

        response = self.client.get("/products/7")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Price forecast", response.data)
        self.assertIn(b"No prediction or buy/wait recommendation is being shown", response.data)
        self.assertIn(b"Example Phone", response.data)
        self.assertIn(b"Highest", response.data)
        self.assertIn(b"Lowest", response.data)
        self.assertIn(b"Average", response.data)
        self.assertIn(b"Latest recorded", response.data)
        self.assertIn(b"Price history chart for Store A", response.data)
        self.assertIn(b"Forecast unavailable", response.data)
        self.assertIn(b"Collect at least 30 valid automatic observations", response.data)
        analyze.assert_called_once_with(7, 2)
        cursor.close.assert_called_once_with()
        connection.close.assert_called_once_with()

    @patch("app.analyze_price_history")
    @patch("app.get_db_connection")
    def test_saved_forecasts_render_estimate_interval_and_disclaimer(self, get_connection, analyze):
        connection, _ = self._mock_product_database(
            {"product_id": 7, "product_name": "Example Phone", "brand": "Example",
             "category": "Phones", "image_url": None},
            [self._offer(2, "Store A", 100)],
        )
        get_connection.return_value = connection
        analyze.return_value = self._history(2, 90)
        self.load_forecasts.side_effect = None
        self.load_forecasts.return_value = {
            2: {
                7: {"available": True, "forecast": {
                    "predicted_price": Decimal("95"), "lower_bound": Decimal("90"),
                    "upper_bound": Decimal("100"), "prediction_interval_level": Decimal("80"),
                    "created_at": datetime(2026, 2, 4), "model_name": "simple_exponential_smoothing",
                    "training_observation_count": 35,
                }},
                30: {"available": False, "reason": "Collect more automatic history."},
            }
        }

        response = self.client.get("/products/7")
        page = response.get_data(as_text=True)

        self.assertEqual(response.status_code, 200)
        self.assertIn("7-day estimate", page)
        self.assertIn("₹95.00", page)
        self.assertIn("80% range", page)
        self.assertIn("not guaranteed future prices", page)
        self.assertIn("Forecast unavailable — Collect more automatic history.", page)

    @patch("app.analyze_price_history")
    @patch("app.get_db_connection")
    def test_nonexistent_product_returns_404(self, get_connection, analyze):
        connection, _ = self._mock_product_database(product=None)
        get_connection.return_value = connection

        response = self.client.get("/products/9876")

        self.assertEqual(response.status_code, 404)
        analyze.assert_not_called()
        connection.close.assert_called_once_with()

    @patch("app.analyze_price_history")
    @patch("app.get_db_connection")
    def test_multiple_retailers_are_analyzed_separately(self, get_connection, analyze):
        connection, _ = self._mock_product_database(
            {"product_id": 7, "product_name": "Example Phone", "brand": None,
             "category": None, "image_url": None},
            [self._offer(2, "Store A", 100), self._offer(3, "Store B", 120)],
        )
        get_connection.return_value = connection
        analyze.side_effect = [self._history(2, 80), self._history(3, 110)]

        response = self.client.get("/products/7")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(analyze.call_args_list, [unittest.mock.call(7, 2), unittest.mock.call(7, 3)])
        self.assertEqual(response.data.count(b"Price history chart for Store"), 2)
        self.assertEqual(self.load_forecasts.call_args.args[1], [2, 3])
        self.assertIn(b"Price history chart for Store A", response.data)
        self.assertIn(b"Price history chart for Store B", response.data)

    @patch("app.analyze_price_history")
    @patch("app.get_db_connection")
    def test_insufficient_history_is_clearly_displayed(self, get_connection, analyze):
        connection, _ = self._mock_product_database(
            {"product_id": 7, "product_name": "Example Phone", "brand": None,
             "category": None, "image_url": None},
            [self._offer(2, "Store A", 100)],
        )
        get_connection.return_value = connection
        analyze.return_value = self._history(2, 100, count=1)

        response = self.client.get("/products/7")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"only one recorded observation", response.data)
        self.assertNotIn(b"Buy Now", response.data)
        self.assertNotIn(b"Wait", response.data)

    @patch("app.analyze_price_history")
    @patch("app.get_db_connection")
    def test_comparison_marks_lowest_and_shows_only_supported_discounts_and_retailer_links(self, get_connection, analyze):
        connection, _ = self._mock_product_database(
            {"product_id": 7, "product_name": "Example Phone", "brand": "Example",
             "category": "Phones", "image_url": None},
            [
                self._offer(2, "Amazon", 900, original_price=1000,
                            product_url="https://www.amazon.in/dp/example?ref=tracking"),
                self._offer(3, "Flipkart", 850,
                            product_url="https://www.flipkart.com/example-phone"),
            ],
        )
        get_connection.return_value = connection
        analyze.side_effect = [self._history(2, 880), self._history(3, 840)]

        response = self.client.get("/products/7")
        page = response.get_data(as_text=True)

        self.assertEqual(response.status_code, 200)
        self.assertIn("₹850.00", page)
        self.assertIn("₹900.00", page)
        self.assertIn("₹1000.00", page)
        self.assertIn("10.0% off", page)
        self.assertIn('href="https://amazon.in/dp/example"', page)
        self.assertIn('href="https://flipkart.com/example-phone"', page)
        self.assertIn("Lowest available price", page)
        self.assertIn("No reliably matched offers are available", page)
        self.assertNotIn("Buy Now", page)
        self.assertNotIn("Wait for a better deal", page)

    @patch("app.analyze_price_history")
    @patch("app.get_db_connection")
    def test_purchase_link_is_hidden_when_url_does_not_match_retailer(self, get_connection, analyze):
        connection, _ = self._mock_product_database(
            {"product_id": 7, "product_name": "Example Phone", "brand": None,
             "category": None, "image_url": None},
            [self._offer(2, "Amazon", 100, product_url="https://evil.example/product")],
        )
        get_connection.return_value = connection
        analyze.return_value = self._history(2, 100, count=1)

        response = self.client.get("/products/7")
        page = response.get_data(as_text=True)

        self.assertEqual(response.status_code, 200)
        self.assertIn("Link unavailable", page)
        self.assertNotIn('href="https://evil.example/product"', page)

    @patch("app.analyze_price_history")
    @patch("app.get_db_connection")
    def test_missing_current_and_original_prices_are_not_filled_in(self, get_connection, analyze):
        missing_offer = self._offer(
            2, "Amazon", 0, original_price=None,
            product_url="https://amazon.in/dp/example",
        )
        missing_offer["last_updated"] = None
        connection, _ = self._mock_product_database(
            {"product_id": 7, "product_name": "Example Phone", "brand": None,
             "category": None, "image_url": None},
            [missing_offer],
        )
        get_connection.return_value = connection
        analyze.return_value = {
            "observation_count": 0, "observations": [], "trend": "Insufficient data",
            "highest_price": None, "lowest_price": None, "average_price": None,
            "previous_price": None, "current_price": None, "price_change_percentage": None,
            "price_change": None, "price_volatility": None, "price_volatility_percentage": None,
            "source_counts": {"legacy": 0, "manual": 0, "automatic": 0},
            "last_collection_at": None,
            "data_quality": {"invalid_observation_count": 0, "duplicate_timestamp_count": 0},
            "weekly_trends": [], "monthly_trends": [],
        }

        response = self.client.get("/products/7")
        page = response.get_data(as_text=True)

        self.assertEqual(response.status_code, 200)
        self.assertIn("No valid current price recorded", page)
        self.assertIn("Not recorded", page)
        self.assertNotIn("% off", page)
        self.assertNotIn("₹0.00", page)

    @patch("app.get_db_connection", side_effect=RuntimeError("database unavailable"))
    def test_database_error_returns_service_unavailable(self, _get_connection):
        response = self.client.get("/products/7")
        self.assertEqual(response.status_code, 503)

    @patch("app.get_live_products", return_value=[{
        "product_name": "iPhone 15",
        "brand": "Apple",
        "product_id": None,
        "store_name": "Amazon",
        "price": 99.0,
        "product_url": "https://amazon.in/dp/iphone15",
        "search_provider": "Google Search",
        "price_is_structured": True,
    }])
    @patch("app.get_db_connection")
    def test_live_search_result_opens_signed_details_without_saving(self, get_connection, _live_search):
        connection, cursor = self._mock_product_database(product=None, offers=[])
        cursor.fetchall.return_value = []
        get_connection.return_value = connection

        response = self.client.post("/search", data={"query": "iPhone 15"})

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"iPhone 15", response.data)
        self.assertIn(b"/products/live/", response.data)
        self.assertNotIn(b"/products/None", response.data)

        import re
        details_path = re.search(rb'href="([^"]*/products/live/[^"]+)"', response.data).group(1).decode()
        details = self.client.get(details_path)
        self.assertEqual(details.status_code, 200)
        self.assertIn(b"Temporary live listing", details.data)
        self.assertIn(b"iPhone 15", details.data)
        self.assertIn(b"Amazon", details.data)
        self.assertIn(b"99.00", details.data)
        self.assertIn(b"Back to Search Results", details.data)
        self.assertIn(b"Persistent price tracking is not yet available", details.data)
        self.assertIn(b"A forecast is unavailable because this temporary listing", details.data)
        self.assertNotIn(b"Historical prices for Amazon", details.data)
        self.assertFalse(any("INSERT INTO products" in str(call) for call in cursor.execute.call_args_list))


if __name__ == "__main__":
    unittest.main()
