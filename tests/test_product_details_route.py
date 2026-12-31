"""Focused route tests for product details and historical price display."""

import json
import os
import re
import unittest
from datetime import date, datetime, timedelta
from decimal import Decimal
from unittest.mock import MagicMock, patch

os.environ["SECRET_KEY"] = "test-only-pricemind-secret-key"

import app as application
from services import price_forecast_service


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
        self.local_listings_patcher = patch(
            "app.find_local_shop_listings", return_value=[]
        )
        self.load_local_listings = self.local_listings_patcher.start()

    def tearDown(self):
        self.forecast_patcher.stop()
        self.local_listings_patcher.stop()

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

    def _recommendation_history(self, prices, as_of):
        offsets = (20, 15, 10, 5, 0)
        observations = [
            {
                "price": Decimal(str(price)),
                "recorded_at": datetime.combine(
                    as_of - timedelta(days=offset), datetime.min.time()
                ),
                "tracking_source": "automatic",
            }
            for price, offset in zip(prices, offsets)
        ]
        return {
            "store_id": 2,
            "observation_count": len(observations),
            "observations": observations,
            "highest_price": max(item["price"] for item in observations),
            "lowest_price": min(item["price"] for item in observations),
            "average_price": sum(
                (item["price"] for item in observations), Decimal("0")
            ) / len(observations),
            "current_price": observations[-1]["price"],
            "previous_price": observations[-2]["price"],
            "price_change": observations[-1]["price"] - observations[-2]["price"],
            "price_change_percentage": Decimal("0"),
            "price_volatility": Decimal("0"),
            "price_volatility_percentage": Decimal("0"),
            "trend": "Stable",
            "source_counts": {"legacy": 0, "manual": 0, "automatic": len(observations)},
            "last_collection_at": observations[-1]["recorded_at"],
            "data_quality": {
                "invalid_observation_count": 0,
                "duplicate_timestamp_count": 0,
                "missing_timestamp_count": 0,
            },
            "weekly_trends": [],
            "monthly_trends": [],
        }

    def _automatic_forecast_observations(self, store_id, origin, count=105):
        start = origin - timedelta(days=count - 1)
        observations = []
        for index in range(count):
            recorded_at = datetime.combine(
                start + timedelta(days=index), datetime.min.time()
            ).replace(hour=12)
            observations.append({
                "history_id": store_id * 1000 + index,
                "product_id": 7,
                "store_id": store_id,
                "price": Decimal("100"),
                "recorded_at": recorded_at,
                "tracking_source": "automatic",
                "collection_run_id": store_id * 1000 + index,
                "collection_completed_at": recorded_at + timedelta(hours=1),
                "collection_status": "completed",
            })
        return observations

    def _saved_forecast(self, store_id, horizon, price, origin):
        price = Decimal(str(price))
        return {
            "store_id": store_id,
            "horizon_days": horizon,
            "forecast_origin_date": origin,
            "predicted_price": price,
            "prediction_date": origin + timedelta(days=horizon),
            "lower_bound": price - Decimal("5"),
            "upper_bound": price + Decimal("5"),
            "prediction_interval_level": Decimal("80.00"),
            "model_name": "simple_exponential_smoothing",
            "training_observation_count": 35,
            "created_at": datetime(origin.year, origin.month, origin.day, 14),
        }

    def test_price_chart_data_keeps_actual_history_and_saved_horizons_separate(self):
        history = {
            "observations": [
                {"recorded_at": datetime(2026, 1, 2, 12), "price": Decimal("120.25")},
                {"recorded_at": datetime(2026, 1, 1, 12), "price": Decimal("110.00")},
                {"recorded_at": datetime(2026, 1, 3, 12), "price": Decimal("NaN")},
                {"recorded_at": None, "price": Decimal("115.00")},
            ]
        }
        forecasts = {
            7: {
                "available": True,
                "forecast": {
                    "prediction_date": date(2026, 1, 9),
                    "predicted_price": Decimal("105.50"),
                    "lower_bound": Decimal("98.00"),
                    "upper_bound": Decimal("112.00"),
                    "prediction_interval_level": Decimal("80.00"),
                },
            },
            30: {"available": False, "reason": "More observations are needed."},
        }

        data = application._prepare_price_chart_data(history, forecasts, "Store A")

        self.assertEqual(data["store_name"], "Store A")
        self.assertEqual(
            data["observations"],
            [
                {"date": "2026-01-01T12:00:00", "price": "110.00"},
                {"date": "2026-01-02T12:00:00", "price": "120.25"},
            ],
        )
        self.assertEqual(data["forecasts"][7]["date"], "2026-01-09")
        self.assertEqual(data["forecasts"][7]["price"], "105.50")
        self.assertEqual(data["forecasts"][7]["lower_bound"], "98.00")
        self.assertEqual(data["forecasts"][7]["upper_bound"], "112.00")
        self.assertFalse(data["forecasts"][30]["available"])
        self.assertEqual(data["forecasts"][30]["reason"], "More observations are needed.")

        empty_history = application._prepare_price_chart_data(
            {"observations": []}, {7: forecasts[7]}, "Store A"
        )
        self.assertEqual(empty_history["observations"], [])
        self.assertEqual(empty_history["forecasts"][7]["date"], "2026-01-09")

    def test_saved_forecast_without_bounds_remains_chartable_without_a_confidence_band(self):
        status = application._normalize_forecast_status({
            "available": True,
            "forecast": {
                "prediction_date": date(2026, 2, 11),
                "predicted_price": Decimal("100.00"),
                "model_name": "ses",
                "training_observation_count": 35,
                "created_at": datetime(2026, 2, 4),
            },
        })

        self.assertTrue(status["available"])
        self.assertIsNone(status["forecast"]["lower_bound"])
        self.assertIsNone(status["forecast"]["upper_bound"])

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
        self.assertIn(b"No retailer has an available forecast yet.", response.data)
        self.assertIn(b"Historical prices for Store A", response.data)
        self.assertIn(b"7-day forecast for Store A", response.data)
        self.assertIn(b"Forecast unavailable", response.data)
        self.assertIn(b"Collect at least 30 valid automatic observations", response.data)
        analyze.assert_called_once_with(7, 2)
        self.load_local_listings.assert_called_once_with(
            7, location="", customer_lat="", customer_lon="", sort_by="price",
            online_lowest_price=None,
        )
        cursor.close.assert_called_once_with()
        connection.close.assert_called_once_with()

    @patch("app.build_market_probability_outlook")
    @patch("app.analyze_price_history")
    @patch("app.get_db_connection")
    def test_market_probability_outlooks_render_separately_from_saved_forecasts(
        self, get_connection, analyze, build_outlook
    ):
        connection, _ = self._mock_product_database(
            {"product_id": 7, "product_name": "Example Phone", "brand": "Example",
             "category": "Phones", "image_url": None},
            [self._offer(2, "Store A", 100)],
        )
        get_connection.return_value = connection
        analyze.return_value = self._history(2, 100)
        build_outlook.return_value = {
            "available": True,
            "horizons": {
                7: {
                    "available": True,
                    "probabilities": {"decrease": 40, "increase": 35, "stable": 25},
                    "confidence": "medium",
                    "confidence_label": "Medium confidence",
                    "confidence_reason": "Two recent market observations support this outlook.",
                    "factors": ["Fresh retailer price movements are available."],
                    "last_updated": "2026-06-30 12:00",
                    "method": "Limited-evidence market-signal estimate",
                },
                30: {
                    "available": False,
                    "probabilities": None,
                    "confidence": "low",
                    "confidence_label": "Low confidence",
                    "reason": "No recent observed movement is available.",
                    "retailer_count": 1,
                },
            },
        }

        response = self.client.get("/products/7")
        page = response.get_data(as_text=True)

        self.assertEqual(response.status_code, 200)
        self.assertIn("Market-Aware Probability Prediction", page)
        self.assertIn("7-day outlook", page)
        self.assertIn("30-day outlook", page)
        self.assertIn("Price decrease probability", page)
        self.assertIn("40%", page)
        self.assertIn("Fresh retailer price movements are available.", page)
        self.assertIn("No recent observed movement is available.", page)
        self.assertIn("external market news are not used", page)
        args = build_outlook.call_args.args
        self.assertEqual(args[0], 7)
        self.assertEqual(args[1][0]["product_id"], 7)
        self.assertEqual(set(args[2]), {2})
        self.assertEqual(args[2][2]["store_id"], 2)

    @patch("app.analyze_price_history")
    @patch("app.get_db_connection")
    def test_product_page_compares_persisted_local_listing_with_online_lowest(
        self, get_connection, analyze
    ):
        connection, _ = self._mock_product_database(
            {"product_id": 7, "product_name": "Example Phone", "brand": "Example",
             "category": "Phones", "image_url": None},
            [self._offer(2, "Amazon", 100, product_url="https://amazon.in/dp/example")],
        )
        get_connection.return_value = connection
        analyze.return_value = self._history(2, 100, count=1)
        self.load_local_listings.return_value = [{
            "shop_id": 21,
            "shop_name": "Corner Electronics",
            "address_line": "1 Market Road",
            "area": "Central",
            "city": "Example City",
            "state": "Example State",
            "postal_code": "123456",
            "local_price": Decimal("90.00"),
            "online_lowest_price": Decimal("100.00"),
            "price_difference": Decimal("-10.00"),
            "stock_label": "Limited stock",
            "distance_km": Decimal("2.4"),
        }]

        response = self.client.get("/products/7")
        page = response.get_data(as_text=True)

        self.assertEqual(response.status_code, 200)
        self.assertIn("Local Quick Buy", page)
        self.assertIn("Corner Electronics", page)
        self.assertIn("Lowest recorded online: ₹100.00", page)
        self.assertIn("Local price is ₹10.00 lower", page)
        self.assertIn("Limited stock", page)
        self.assertIn("2.4 km", page)
        self.load_local_listings.assert_called_once_with(
            7, location="", customer_lat="", customer_lon="", sort_by="price",
            online_lowest_price=Decimal("100"),
        )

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
                    "prediction_date": date(2026, 2, 11),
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
        self.assertIn("Target date 2026-02-11", page)
        self.assertIn("not guaranteed future prices", page)
        self.assertIn("data-chart-kind=\"history\"", page)
        self.assertIn("data-horizon=\"7\"", page)
        self.assertIn("data-horizon=\"30\"", page)
        chart_payload = re.search(
            r'<script type="application/json" class="price-chart-data">(.*?)</script>',
            page,
            re.DOTALL,
        )
        self.assertIsNotNone(chart_payload)
        rendered_data = json.loads(chart_payload.group(1))
        self.assertEqual(len(rendered_data["observations"]), 2)
        self.assertEqual(rendered_data["observations"][0]["price"], "90")
        self.assertEqual(rendered_data["forecasts"]["7"]["date"], "2026-02-11")
        self.assertEqual(rendered_data["forecasts"]["7"]["price"], "95")
        self.assertFalse(rendered_data["forecasts"]["30"]["available"])
        self.assertIn("Forecast unavailable — Collect more automatic history.", page)
        self.assertIn(
            "A forecast is available for at least one retailer. See the retailer-specific estimates above.",
            page,
        )

    @patch("services.price_forecast_random_forest.predict_price")
    @patch("services.price_forecast_xgboost.predict_price")
    @patch("app.analyze_price_history")
    @patch("app.get_db_connection")
    def test_smart_shopping_recommendation_uses_saved_retailer_evidence_without_training(
        self, get_connection, analyze, _xgboost_predict, _random_forest_predict
    ):
        as_of = date.today()
        connection, _ = self._mock_product_database(
            {"product_id": 7, "product_name": "Example Phone", "brand": "Example",
             "category": "Phones", "image_url": None},
            [self._offer(2, "Store A", 100, last_updated=datetime.now())],
        )
        get_connection.return_value = connection
        analyze.return_value = self._recommendation_history(
            [100, 100, 100, 100, 100], as_of
        )

        def forecast_status(horizon, predicted, lower, upper):
            return {
                "available": True,
                "forecast": {
                    "horizon_days": horizon,
                    "forecast_origin_date": as_of,
                    "prediction_date": as_of + timedelta(days=horizon),
                    "predicted_price": Decimal(str(predicted)),
                    "lower_bound": Decimal(str(lower)),
                    "upper_bound": Decimal(str(upper)),
                    "prediction_interval_level": Decimal("80"),
                    "model_name": "simple_exponential_smoothing",
                    "training_observation_count": 35,
                    "created_at": datetime.now(),
                },
            }

        self.load_forecasts.side_effect = None
        self.load_forecasts.return_value = {
            2: {
                7: forecast_status(7, 110, 106, 115),
                30: forecast_status(30, 112, 107, 118),
            }
        }

        response = self.client.get("/products/7")
        page = response.get_data(as_text=True)

        self.assertEqual(response.status_code, 200)
        self.assertIn("Smart Shopping Recommendation", page)
        self.assertIn("BUY NOW", page)
        self.assertIn("Current price", page)
        self.assertIn("₹100.00", page)
        self.assertIn("Historical average", page)
        self.assertIn("Predicted in 7 days", page)
        self.assertIn("₹110.00", page)
        self.assertIn("Predicted in 30 days", page)
        self.assertIn("₹112.00", page)
        _xgboost_predict.assert_not_called()
        _random_forest_predict.assert_not_called()
        self.assertNotIn("No retailer has an available forecast yet.", page)

    @patch("app.analyze_price_history")
    @patch("app.get_db_connection")
    def test_real_forecast_loader_renders_saved_retailer_horizons_and_missing_status(
        self, get_connection, analyze
    ):
        origin = date(2026, 2, 4)
        product_connection, _ = self._mock_product_database(
            {"product_id": 7, "product_name": "Example Phone", "brand": None,
             "category": None, "image_url": None},
            [self._offer(2, "Store A", 100), self._offer(3, "Store B", 120)],
        )
        get_connection.return_value = product_connection
        analyze.side_effect = [self._history(2, 90), self._history(3, 110)]

        forecast_connection = MagicMock()
        forecast_cursor = forecast_connection.cursor.return_value
        forecast_cursor.fetchall.side_effect = [
            [
                self._saved_forecast(2, 7, "95.00", origin),
                self._saved_forecast(2, 30, "90.00", origin),
                self._saved_forecast(3, 7, "115.00", origin),
            ],
            self._automatic_forecast_observations(2, origin),
            self._automatic_forecast_observations(3, origin),
        ]
        self.load_forecasts.side_effect = lambda product_id, stores: (
            price_forecast_service.load_dashboard_forecasts(
                product_id,
                stores,
                as_of=origin,
                connection_factory=lambda: forecast_connection,
            )
        )

        response = self.client.get("/products/7")
        page = response.get_data(as_text=True)
        store_a_panel = page[
            page.index('<section class="forecast-panel border rounded-3 p-3 mb-3" aria-label="Price forecasts for Store A">'):
        ]
        store_a_panel = store_a_panel[:store_a_panel.index("</section>")]
        store_b_panel = page[
            page.index('<section class="forecast-panel border rounded-3 p-3 mb-3" aria-label="Price forecasts for Store B">'):
        ]
        store_b_panel = store_b_panel[:store_b_panel.index("</section>")]
        chart_payloads = [
            json.loads(payload)
            for payload in re.findall(
                r'<script type="application/json" class="price-chart-data">(.*?)</script>',
                page,
                re.DOTALL,
            )
        ]

        self.assertEqual(response.status_code, 200)
        self.assertIn("₹95.00", store_a_panel)
        self.assertIn("₹90.00", store_a_panel)
        self.assertIn("₹115.00", store_b_panel)
        self.assertIn("7-day estimate", store_a_panel)
        self.assertIn("30-day estimate", store_a_panel)
        self.assertIn("Forecast unavailable — Automatic history is eligible", store_b_panel)
        self.assertIn('stroke-dasharray="8 6"', page)
        self.assertIn('class="chart-confidence-band"', page)
        self.assertEqual(len(chart_payloads), 2)
        self.assertEqual(chart_payloads[0]["store_name"], "Store A")
        self.assertEqual(chart_payloads[0]["forecasts"]["7"]["price"], "95.00")
        self.assertEqual(chart_payloads[0]["forecasts"]["30"]["price"], "90.00")
        self.assertFalse(chart_payloads[1]["forecasts"]["30"]["available"])
        self.assertIn(
            "A forecast is available for at least one retailer. See the retailer-specific estimates above.",
            page,
        )
        self.assertNotIn("No retailer has an available forecast yet.", page)
        self.assertEqual(forecast_cursor.execute.call_count, 3)
        forecast_cursor.close.assert_called_once_with()
        forecast_connection.close.assert_called_once_with()

    @patch("app.analyze_price_history")
    @patch("app.get_db_connection")
    def test_forecast_query_failure_does_not_break_product_details_page(
        self, get_connection, analyze
    ):
        product_connection, _ = self._mock_product_database(
            {"product_id": 7, "product_name": "Example Phone", "brand": None,
             "category": None, "image_url": None},
            [self._offer(2, "Store A", 100)],
        )
        get_connection.return_value = product_connection
        analyze.return_value = self._history(2, 90)
        forecast_connection = MagicMock()
        forecast_cursor = forecast_connection.cursor.return_value
        forecast_cursor.execute.side_effect = RuntimeError("forecast query failed")
        self.load_forecasts.side_effect = lambda product_id, stores: (
            price_forecast_service.load_dashboard_forecasts(
                product_id,
                stores,
                as_of=date(2026, 2, 4),
                connection_factory=lambda: forecast_connection,
            )
        )

        with self.assertLogs(price_forecast_service.logger, level="ERROR"):
            response = self.client.get("/products/7")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"No retailer has an available forecast yet.", response.data)
        self.assertIn(b"Forecast storage is unavailable", response.data)
        forecast_cursor.close.assert_called_once_with()
        forecast_connection.close.assert_called_once_with()

    @patch("app.analyze_price_history")
    @patch("app.get_db_connection")
    def test_overall_status_is_available_when_only_one_of_multiple_retailers_has_forecast(
        self, get_connection, analyze
    ):
        connection, _ = self._mock_product_database(
            {"product_id": 7, "product_name": "Example Phone", "brand": None,
             "category": None, "image_url": None},
            [self._offer(2, "Store A", 100), self._offer(3, "Store B", 120)],
        )
        get_connection.return_value = connection
        analyze.side_effect = [self._history(2, 90), self._history(3, 110)]
        self.load_forecasts.side_effect = None
        self.load_forecasts.return_value = {
            2: {
                7: {"available": True, "forecast": {
                    "predicted_price": Decimal("95"), "lower_bound": Decimal("90"),
                    "upper_bound": Decimal("100"), "prediction_interval_level": Decimal("80"),
                    "prediction_date": date(2026, 2, 11),
                    "created_at": datetime(2026, 2, 4), "model_name": "ses",
                    "training_observation_count": 35,
                }},
                30: {"available": False, "reason": "Collect more automatic history."},
            },
            3: {
                7: {"available": False, "reason": "Collect at least 30 observations."},
                30: {"available": False, "reason": "Collect at least 90 observations."},
            },
        }

        response = self.client.get("/products/7")
        page = response.get_data(as_text=True)

        self.assertEqual(response.status_code, 200)
        self.assertIn(
            "A forecast is available for at least one retailer. See the retailer-specific estimates above.",
            page,
        )
        self.assertNotIn("No retailer has an available forecast yet.", page)
        self.assertIn("₹95.00", page)
        self.assertIn("Forecast unavailable — Collect at least 30 observations.", page)

    @patch("app.analyze_price_history")
    @patch("app.get_db_connection")
    def test_missing_or_malformed_forecast_data_renders_unavailable_without_error(
        self, get_connection, analyze
    ):
        malformed_panels = (
            None,
            [],
            {2: None},
            {2: {7: {"available": True, "forecast": None}}},
            {2: {7: {"available": True, "forecast": {"predicted_price": "not-a-price"}}}},
            {2: {7: {"available": "true", "forecast": {}}}},
        )
        connection, _ = self._mock_product_database(
            {"product_id": 7, "product_name": "Example Phone", "brand": None,
             "category": None, "image_url": None},
            [self._offer(2, "Store A", 100)],
        )
        get_connection.return_value = connection
        analyze.return_value = self._history(2, 90)
        self.load_forecasts.side_effect = None

        for panels in malformed_panels:
            with self.subTest(panels=panels):
                self.load_forecasts.return_value = panels
                response = self.client.get("/products/7")
                page = response.get_data(as_text=True)

                self.assertEqual(response.status_code, 200)
                self.assertIn("No retailer has an available forecast yet.", page)
                self.assertIn("Forecast unavailable", page)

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
        self.assertEqual(
            response.data.count(
                b'<section class="price-chart-panel h-100" data-chart-kind="history"'
            ),
            2,
        )
        self.assertEqual(self.load_forecasts.call_args.args[1], [2, 3])
        self.assertIn(b"Historical prices for Store A", response.data)
        self.assertIn(b"Historical prices for Store B", response.data)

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
    def test_empty_history_renders_clear_historical_and_forecast_chart_statuses(
        self, get_connection, analyze
    ):
        connection, _ = self._mock_product_database(
            {"product_id": 7, "product_name": "Example Phone", "brand": None,
             "category": None, "image_url": None},
            [self._offer(2, "Store A", 100)],
        )
        get_connection.return_value = connection
        analyze.return_value = {
            "store_id": 2,
            "observation_count": 0,
            "observations": [],
            "trend": "Insufficient data",
            "weekly_trends": [],
            "monthly_trends": [],
            "source_counts": {"legacy": 0, "manual": 0, "automatic": 0},
            "data_quality": {},
        }

        response = self.client.get("/products/7")
        page = response.get_data(as_text=True)
        chart_payload = re.search(
            r'<script type="application/json" class="price-chart-data">(.*?)</script>',
            page,
            re.DOTALL,
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn("No recorded price observations are available", page)
        self.assertIn("There are not enough recorded observations to draw a historical graph.", page)
        self.assertIn("Forecast graph unavailable", page)
        self.assertIsNotNone(chart_payload)
        self.assertEqual(json.loads(chart_payload.group(1))["observations"], [])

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

    @patch("app.analyze_price_history")
    @patch(
        "app.persist_live_listing_observations",
        return_value={"https://amazon.in/dp/iphone15": 7},
    )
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
    def test_persisted_live_search_result_opens_product_history(self, get_connection, _live_search,
                                                                 _persist, analyze):
        connection, cursor = self._mock_product_database(
            product={"product_id": 7, "product_name": "iPhone 15", "brand": "Apple",
                     "category": "Phone", "image_url": None},
            offers=[self._offer(1, "Amazon", 99, product_url="https://amazon.in/dp/iphone15")],
        )
        cursor.fetchall.side_effect = [[], [
            self._offer(1, "Amazon", 99, product_url="https://amazon.in/dp/iphone15")
        ]]
        get_connection.return_value = connection
        analyze.return_value = self._history(1, 99, count=1)

        response = self.client.post("/search", data={"query": "iPhone 15"})

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"iPhone 15", response.data)
        self.assertIn(b"/products/7", response.data)
        self.assertNotIn(b"/products/live/", response.data)
        _persist.assert_called_once()

        import re
        details_path = re.search(rb'href="([^"]*/products/7[^"]*)"', response.data).group(1).decode()
        details = self.client.get(details_path)
        self.assertEqual(details.status_code, 200)
        self.assertIn(b"iPhone 15", details.data)
        self.assertIn(b"Amazon", details.data)
        self.assertIn(b"99.00", details.data)
        self.assertIn(b"1 recorded observation(s)", details.data)
        self.assertIn(b"only one recorded observation", details.data)
        self.assertIn(b"Back to Search Results", details.data)
        self.assertNotIn(b"Persistent price tracking is not yet available", details.data)
        self.assertIn(b"Forecast unavailable", details.data)
        self.assertFalse(any("INSERT INTO products" in str(call) for call in cursor.execute.call_args_list))

    @patch("app.analyze_price_history")
    @patch("app.get_db_connection")
    def test_renders_historical_discount_analytics_and_chart_data(self, get_connection, analyze):
        connection, _ = self._mock_product_database(
            {"product_id": 7, "product_name": "Example Phone", "brand": "Example",
             "category": "Phones", "image_url": None},
            [self._offer(2, "Amazon", 750, original_price=1000)],
        )
        get_connection.return_value = connection
        history = self._history(2, 750)
        history["observations"][0]["original_price"] = Decimal("1000")
        history["observations"][0]["discount_percentage"] = Decimal("25.00")
        history["observations"][1]["original_price"] = Decimal("1000")
        history["observations"][1]["discount_percentage"] = Decimal("24.00")
        history["discount_summary"] = {
            "verified_discount_count": 2,
            "current_original_price": Decimal("1000"),
            "current_discount_percentage": Decimal("24.00"),
            "average_discount_percentage": Decimal("24.50"),
            "highest_discount_percentage": Decimal("25.00"),
            "lowest_discount_percentage": Decimal("24.00"),
            "discount_trend": "Decreasing",
            "discount_change_pp": Decimal("-1.00"),
            "comparison_to_average_pp": Decimal("-0.50"),
            "comparison_label": "In line with historical average",
            "is_unusually_high": False,
            "unusually_high_available": False,
            "unusually_high_reason": "At least 5 verified discount observations are required.",
        }
        analyze.return_value = history

        response = self.client.get("/products/7")
        page = response.get_data(as_text=True)

        self.assertEqual(response.status_code, 200)
        self.assertIn("Historical discount analytics", page)
        self.assertIn("24.50%", page)
        self.assertIn("25.00% / 24.00%", page)
        self.assertIn("Historical discounts (%)", page)
        self.assertIn("Market Trend Indicators", page)
        chart_payload = re.search(
            r'<script type="application/json" class="price-chart-data">(.*?)</script>',
            page,
            re.DOTALL,
        )
        self.assertIsNotNone(chart_payload)
        parsed = json.loads(chart_payload.group(1))
        self.assertEqual(len(parsed["discount_observations"]), 2)
        self.assertEqual(parsed["discount_observations"][0]["discount_percentage"], "25.00")


if __name__ == "__main__":
    unittest.main()
