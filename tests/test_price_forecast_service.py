"""Tests for conservative retailer-specific forecasting and persistence."""

import unittest
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from unittest.mock import MagicMock, patch

from services import price_forecast_service as forecast


def daily_rows(count, *, start=date(2026, 1, 1), product_id=4, store_id=8, price_fn=None):
    rows = []
    for index in range(count):
        observed = start + timedelta(days=index)
        timestamp = datetime.combine(observed, time(12))
        rows.append({
            "history_id": index + 1,
            "product_id": product_id,
            "store_id": store_id,
            "price": Decimal(str(price_fn(index) if price_fn else 100 + (index % 3))),
            "recorded_at": timestamp,
            "tracking_source": "automatic",
            "collection_run_id": index + 1,
            "collection_completed_at": timestamp + timedelta(hours=1),
            "collection_status": "completed",
        })
    return rows


class ForecastAlgorithmTests(unittest.TestCase):
    def test_baselines_calculate_last_and_trailing_average(self):
        prices = [Decimal("10"), Decimal("20"), Decimal("30")]
        self.assertEqual(forecast.last_observed_baseline(prices), Decimal("30"))
        self.assertEqual(forecast.moving_average_baseline(prices, window=2), Decimal("25"))

    def test_simple_exponential_smoothing_is_explainable_and_deterministic(self):
        result = forecast.simple_exponential_smoothing([100, 200], alpha=Decimal("0.5"))
        self.assertEqual(result, Decimal("150.0"))

    def test_baselines_reject_invalid_values(self):
        for function in (forecast.last_observed_baseline, forecast.moving_average_baseline,
                         forecast.simple_exponential_smoothing):
            with self.subTest(function=function.__name__), self.assertRaises(ValueError):
                function([0, -1])

    def test_7_day_threshold_and_backtest_produce_calibrated_forecast(self):
        rows = daily_rows(35)
        calibration = {
            "errors": [Decimal("-4"), Decimal("-2"), Decimal("0"), Decimal("2"), Decimal("4")],
            "model_mae": Decimal("2"),
            "baseline_mae": {"last_observed_price": Decimal("5"), "moving_average_7_observations": Decimal("4")},
        }
        with patch.object(forecast, "_backtest", return_value=calibration):
            result = forecast.forecast_series(rows, 7, as_of=date(2026, 2, 4))
        self.assertTrue(result["eligible"])
        self.assertEqual(
            result["forecast"]["predicted_price"],
            forecast.simple_exponential_smoothing([row["price"] for row in rows]).quantize(Decimal("0.01")),
        )
        self.assertEqual(result["forecast"]["lower_bound"], result["forecast"]["predicted_price"] - Decimal("3.2"))
        self.assertEqual(result["forecast"]["upper_bound"], result["forecast"]["predicted_price"] + Decimal("3.2"))
        self.assertEqual(result["forecast"]["baseline_model_name"], "moving_average_7_observations")
        self.assertEqual(result["forecast"]["backtest_origin_count"], 5)

    def test_below_each_observation_threshold_is_ineligible(self):
        with patch.object(forecast, "_backtest") as backtest:
            seven = forecast.forecast_series(daily_rows(29), 7, as_of=date(2026, 1, 29))
            thirty = forecast.forecast_series(daily_rows(89), 30, as_of=date(2026, 3, 30))
        self.assertFalse(seven["eligible"])
        self.assertIn("at least 30", seven["reason"])
        self.assertFalse(thirty["eligible"])
        self.assertIn("at least 90", thirty["reason"])
        backtest.assert_not_called()

    def test_exact_initial_thresholds_pass_data_gate_when_coverage_and_backtests_pass(self):
        seven_rows = daily_rows(35)
        for index in reversed([3, 9, 15, 21, 27]):
            seven_rows.pop(index)
        thirty_rows = daily_rows(105)
        del thirty_rows[2::7]
        calibration = {
            "errors": [Decimal("-4"), Decimal("-2"), Decimal("0"), Decimal("2"), Decimal("4")],
            "model_mae": Decimal("2"),
            "baseline_mae": {"last_observed_price": Decimal("5"), "moving_average_7_observations": Decimal("4")},
        }
        with patch.object(forecast, "_backtest", return_value=calibration):
            seven = forecast.forecast_series(seven_rows, 7, as_of=date(2026, 2, 4))
            thirty = forecast.forecast_series(thirty_rows, 30, as_of=date(2026, 4, 15))
        self.assertEqual(seven["observation_count"], 30)
        self.assertTrue(seven["eligible"])
        self.assertEqual(thirty["observation_count"], 90)
        self.assertTrue(thirty["eligible"])

    def test_30_day_threshold_is_separate_and_backtest_evidence_required(self):
        rows = daily_rows(105)
        with patch.object(forecast, "_backtest", return_value={
            "errors": [Decimal("1"), Decimal("-1"), Decimal("2"), Decimal("-2")],
            "model_mae": Decimal("1"),
            "baseline_mae": {"last_observed_price": Decimal("5"), "moving_average_7_observations": Decimal("4")},
        }):
            result = forecast.forecast_series(rows, 30, as_of=date(2026, 4, 15))
        self.assertFalse(result["eligible"])
        self.assertIn("backtesting results", result["reason"])

    def test_automatic_observations_only_and_collection_metadata_required(self):
        rows = daily_rows(35)
        for row in rows:
            row["tracking_source"] = "manual"
        result = forecast.forecast_series(rows, 7, as_of=date(2026, 2, 4))
        self.assertFalse(result["eligible"])
        self.assertEqual(result["observation_count"], 0)

        rows = daily_rows(35)
        rows[0]["collection_run_id"] = None
        rows[1]["collection_status"] = "running"
        rows[2]["collection_completed_at"] = None
        result = forecast.forecast_series(rows, 7, as_of=date(2026, 2, 4))
        self.assertFalse(result["eligible"])
        self.assertEqual(result["rejected_count"], 3)

    def test_stale_future_and_long_gap_histories_are_rejected(self):
        stale = forecast.forecast_series(daily_rows(35), 7, as_of=date(2026, 2, 10))
        future = forecast.forecast_series(daily_rows(35, start=date(2026, 2, 1)), 7,
                                          as_of=date(2026, 2, 4))
        rows = daily_rows(35)
        rows[17:20] = []
        gap = forecast.forecast_series(rows, 7, as_of=date(2026, 2, 4))
        self.assertIn("stale", stale["reason"])
        self.assertIn("future", future["reason"])
        self.assertIn("gap", gap["reason"])

    def test_duplicate_dates_keep_latest_record_and_invalid_rows_are_rejected(self):
        rows = daily_rows(35)
        duplicate = dict(rows[-1])
        duplicate["history_id"] = 999
        duplicate["recorded_at"] += timedelta(hours=2)
        duplicate["collection_completed_at"] += timedelta(hours=2)
        duplicate["price"] = Decimal("222")
        invalid = dict(rows[-2], history_id=1000, price=Decimal("NaN"))
        missing_time = dict(rows[-3], history_id=1001, recorded_at=None)
        cleaned, rejected = forecast._clean_automatic_observations(rows + [duplicate, invalid, missing_time])
        self.assertEqual(len(cleaned), 35)
        self.assertEqual(cleaned[-1]["price"], Decimal("222"))
        self.assertEqual(rejected, 3)

    def test_multiple_products_or_retailers_are_never_combined(self):
        rows = daily_rows(35)
        other_pair = daily_rows(2, start=date(2026, 2, 3), product_id=5, store_id=9)
        rows.extend(other_pair)
        result = forecast.forecast_series(rows, 7, as_of=date(2026, 2, 4))
        self.assertFalse(result["eligible"])
        self.assertIn("more than one product or retailer", result["reason"])

    def test_backtesting_uses_only_observations_before_each_origin(self):
        rows = daily_rows(70, price_fn=lambda index: 100 + index)
        cleaned, _ = forecast._clean_automatic_observations(rows)
        seen_training = []
        real_smoothing = forecast.simple_exponential_smoothing

        def record_training(prices, alpha=forecast.MODEL_ALPHA):
            seen_training.append(max(prices))
            return real_smoothing(prices, alpha)

        with patch.object(forecast, "simple_exponential_smoothing", side_effect=record_training):
            result = forecast._backtest(cleaned, 7)
        self.assertGreaterEqual(len(result["errors"]), forecast.MIN_BACKTEST_ORIGINS)
        self.assertLess(max(seen_training), max(row["price"] for row in rows))

    def test_forecast_is_withheld_when_smoothing_does_not_beat_baseline(self):
        rows = daily_rows(35)
        with patch.object(forecast, "_backtest", return_value={
            "errors": [Decimal("5")] * 5,
            "model_mae": Decimal("5"),
            "baseline_mae": {"last_observed_price": Decimal("4"), "moving_average_7_observations": Decimal("4.5")},
        }):
            result = forecast.forecast_series(rows, 7, as_of=date(2026, 2, 4))
        self.assertFalse(result["eligible"])
        self.assertIn("did not outperform", result["reason"])


class ForecastPersistenceTests(unittest.TestCase):
    def setUp(self):
        self.connection = MagicMock()
        self.cursor = self.connection.cursor.return_value

    @patch.object(forecast, "forecast_series")
    def test_command_persists_only_eligible_forecasts_and_duplicate_retry_is_safe(self, make_forecast):
        pair = {"product_id": 4, "store_id": 8}
        self.cursor.fetchall.side_effect = [[pair], []]
        make_forecast.return_value = {
            "eligible": True,
            "forecast": {
                "origin_date": date(2026, 2, 4), "prediction_date": date(2026, 2, 11),
                "predicted_price": Decimal("100"), "lower_bound": Decimal("90"),
                "upper_bound": Decimal("110"), "model_name": "ses", "training_observation_count": 35,
                "backtest_mae": Decimal("2"), "baseline_model_name": "last",
                "baseline_mae": Decimal("3"), "backtest_origin_count": 5,
            },
        }
        self.cursor.rowcount = 1
        service = forecast.PriceForecastService(connection_factory=MagicMock(return_value=self.connection))
        summary = service.generate(as_of=date(2026, 2, 4))
        self.assertEqual(summary["generated"], 2)
        inserts = [call.args[0] for call in self.cursor.execute.call_args_list if "INSERT INTO price_predictions" in call.args[0]]
        self.assertEqual(len(inserts), 2)
        self.assertTrue(all("ON DUPLICATE KEY UPDATE prediction_id = prediction_id" in sql for sql in inserts))
        self.connection.commit.assert_called_once_with()

    @patch.object(forecast, "forecast_series")
    def test_repeated_generation_counts_existing_rows_without_overwriting(self, make_forecast):
        pair = {"product_id": 4, "store_id": 8}
        self.cursor.fetchall.side_effect = [[pair], [], [pair], []]
        make_forecast.return_value = {
            "eligible": True,
            "forecast": {
                "origin_date": date(2026, 2, 4), "prediction_date": date(2026, 2, 11),
                "predicted_price": Decimal("100"), "lower_bound": Decimal("90"),
                "upper_bound": Decimal("110"), "model_name": "ses", "training_observation_count": 35,
                "backtest_mae": Decimal("2"), "baseline_model_name": "last",
                "baseline_mae": Decimal("3"), "backtest_origin_count": 5,
            },
        }
        self.cursor.rowcount = 1
        service = forecast.PriceForecastService(connection_factory=MagicMock(return_value=self.connection))
        first = service.generate(as_of=date(2026, 2, 4))
        self.cursor.rowcount = 0
        second = service.generate(as_of=date(2026, 2, 4))
        self.assertEqual(first["generated"], 2)
        self.assertEqual(second["generated"], 0)
        self.assertEqual(second["existing"], 2)
        inserts = [call.args[0] for call in self.cursor.execute.call_args_list if "INSERT INTO price_predictions" in call.args[0]]
        self.assertEqual(len(inserts), 4)
        self.assertTrue(all("ON DUPLICATE KEY UPDATE prediction_id = prediction_id" in sql for sql in inserts))
        self.assertEqual(self.connection.commit.call_count, 2)

    def test_database_failure_rolls_back_and_closes_connection(self):
        self.cursor.execute.side_effect = RuntimeError("offline")
        service = forecast.PriceForecastService(connection_factory=MagicMock(return_value=self.connection))
        with self.assertRaises(RuntimeError):
            service.generate(as_of=date(2026, 2, 4))
        self.connection.rollback.assert_called_once_with()
        self.cursor.close.assert_called_once_with()
        self.connection.close.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
