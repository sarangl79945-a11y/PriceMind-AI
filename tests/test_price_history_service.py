"""Unit tests for the read-only historical price analysis service."""

import unittest
from datetime import datetime
from decimal import Decimal
from unittest.mock import MagicMock, patch

from services import price_history_service as history


class PriceHistoryServiceTests(unittest.TestCase):
    def setUp(self):
        self.connection = MagicMock()
        self.cursor = self.connection.cursor.return_value
        self.connection.cursor.return_value = self.cursor

    def _row(self, price, recorded_at, *, history_id=None, store_id=2,
             tracking_source="legacy", collection_run_id=None,
             collection_completed_at=None, original_price=None):
        # history_id determines which stored row wins a duplicate timestamp.
        return {
            "product_id": 7,
            "store_id": store_id,
            "product_name": "Example Phone",
            "store_name": "Example Store",
            "price": Decimal(str(price)),
            "original_price": Decimal(str(original_price)) if original_price is not None else None,
            "recorded_at": recorded_at,
            "history_id": history_id,
            "tracking_source": tracking_source,
            "collection_run_id": collection_run_id,
            "collection_completed_at": collection_completed_at,
        }

    def _analyze(self, rows, *, store_id=None):
        self.cursor.fetchall.return_value = rows
        with patch.object(history, "get_db_connection", return_value=self.connection) as mock_connection:
            result = history.analyze_price_history(7, store_id=store_id)
        return result, mock_connection

    def test_valid_product_multiple_prices_calculates_known_values(self):
        t1, t2, t3 = [datetime(2026, 1, day) for day in (1, 2, 3)]
        result, _ = self._analyze([
            self._row("100.00", t1),
            self._row("120.00", t2),
            self._row("110.00", t3),
        ])
        self.assertEqual(result["observation_count"], 3)
        self.assertEqual(result["current_price"], Decimal("110.00"))
        self.assertEqual(result["previous_price"], Decimal("120.00"))
        self.assertEqual(result["highest_price"], Decimal("120.00"))
        self.assertEqual(result["lowest_price"], Decimal("100.00"))
        self.assertEqual(result["average_price"], Decimal("110.00"))
        self.assertEqual(result["price_change"], Decimal("-10.00"))
        self.assertEqual(result["price_change_percentage"], Decimal("-8.333333333333333333333333333"))
        self.assertEqual(result["trend"], "Decreasing")
        self.assertEqual([o["recorded_at"] for o in result["observations"]], [t1, t2, t3])

    def test_increasing_price_trend(self):
        t1, t2 = datetime(2026, 1, 1), datetime(2026, 1, 2)
        result, _ = self._analyze([self._row(80, t1), self._row(100, t2)])
        self.assertEqual(result["trend"], "Increasing")
        self.assertEqual(result["price_change_percentage"], Decimal("25"))

    def test_decreasing_price_trend(self):
        t1, t2 = datetime(2026, 1, 1), datetime(2026, 1, 2)
        result, _ = self._analyze([self._row(100, t1), self._row(80, t2)])
        self.assertEqual(result["trend"], "Decreasing")
        self.assertEqual(result["price_change"], Decimal("-20"))

    def test_stable_price_trend(self):
        t1, t2 = datetime(2026, 1, 1), datetime(2026, 1, 2)
        result, _ = self._analyze([self._row(100, t1), self._row(100, t2)])
        self.assertEqual(result["trend"], "Stable")
        self.assertEqual(result["price_change"], Decimal("0"))

    def test_empty_history_returns_defaults(self):
        result, _ = self._analyze([])
        self.assertEqual(result["observation_count"], 0)
        self.assertIsNone(result["current_price"])
        self.assertEqual(result["trend"], "Insufficient data")

    def test_one_observation_is_insufficient_data(self):
        result, _ = self._analyze([self._row(99, datetime(2026, 1, 1))])
        self.assertEqual(result["observation_count"], 1)
        self.assertEqual(result["current_price"], Decimal("99"))
        self.assertIsNone(result["previous_price"])
        self.assertEqual(result["trend"], "Insufficient data")

    def test_multiple_identical_prices_are_stable(self):
        t1, t2, t3 = [datetime(2026, 1, day) for day in (1, 2, 3)]
        result, _ = self._analyze([self._row(42, t1), self._row(42, t2), self._row(42, t3)])
        self.assertEqual(result["observation_count"], 3)
        self.assertEqual(result["trend"], "Stable")
        self.assertEqual(result["price_change_percentage"], Decimal("0"))

    def test_duplicate_timestamps_keep_latest_stored_row_and_are_counted(self):
        timestamp = datetime(2026, 1, 1)
        result, _ = self._analyze([
            self._row(50, timestamp, history_id=1),
            self._row(60, timestamp, history_id=2),
        ])
        self.assertEqual(result["observation_count"], 1)
        self.assertEqual([o["price"] for o in result["observations"]], [Decimal(60)])
        self.assertEqual(result["trend"], "Insufficient data")
        self.assertEqual(result["data_quality"]["duplicate_timestamp_count"], 1)

    def test_optional_store_id_is_bound_into_query(self):
        _, _ = self._analyze([], store_id=4)
        self.assertEqual(self.cursor.execute.call_args.args[1], (7, 4, 4))
        self.assertIn("ph.store_id = %s", self.cursor.execute.call_args.args[0])

    def test_invalid_product_id_raises_value_error_without_connection(self):
        with patch.object(history, "get_db_connection") as connect:
            with self.assertRaises(ValueError):
                history.analyze_price_history(0)
            connect.assert_not_called()

    def test_invalid_store_id_raises_value_error_without_connection(self):
        with patch.object(history, "get_db_connection") as connect:
            with self.assertRaises(ValueError):
                history.analyze_price_history(7, store_id=-1)
            connect.assert_not_called()

    def test_zero_price_is_invalid_and_not_used_for_trend(self):
        t1, t2 = datetime(2026, 1, 1), datetime(2026, 1, 2)
        result, _ = self._analyze([self._row(0, t1), self._row(10, t2)])
        self.assertEqual(result["observation_count"], 1)
        self.assertEqual(result["current_price"], Decimal("10"))
        self.assertIsNone(result["price_change"])
        self.assertIsNone(result["price_change_percentage"])
        self.assertEqual(result["trend"], "Insufficient data")
        self.assertEqual(result["data_quality"]["invalid_observation_count"], 1)

    def test_nan_negative_and_missing_timestamps_are_skipped_and_counted(self):
        t1, t2, t3 = [datetime(2026, 1, day) for day in (1, 2, 3)]
        result, _ = self._analyze([
            self._row("NaN", t1),
            self._row(-1, t2),
            self._row(50, None, history_id=3),
            self._row(100, t3, history_id=4),
        ])
        self.assertEqual(result["observation_count"], 1)
        self.assertEqual(result["current_price"], Decimal("100"))
        self.assertEqual(result["data_quality"]["invalid_observation_count"], 3)
        self.assertEqual(result["data_quality"]["missing_timestamp_count"], 1)

    def test_legacy_manual_and_automatic_sources_and_latest_collection_time(self):
        t1, t2, t3 = [datetime(2026, 1, day) for day in (1, 2, 3)]
        completed_at = datetime(2026, 1, 3, 1, 15)
        result, _ = self._analyze([
            self._row(100, t1, history_id=1),
            self._row(90, t2, history_id=2, tracking_source="manual"),
            self._row(95, t3, history_id=3, tracking_source="automatic",
                      collection_run_id=11, collection_completed_at=completed_at),
        ])
        self.assertEqual(result["source_counts"], {"legacy": 1, "manual": 1, "automatic": 1})
        self.assertEqual(result["latest_tracking_source"], "automatic")
        self.assertEqual(result["last_automatic_observation_at"], t3)
        self.assertEqual(result["last_collection_at"], completed_at)
        self.assertEqual(result["observations"][-1]["collection_run_id"], 11)

    def test_weekly_and_monthly_summaries_use_observed_periods_only(self):
        dates = [
            datetime(2026, 1, 5), datetime(2026, 1, 7),
            datetime(2026, 1, 12), datetime(2026, 2, 2),
        ]
        result, _ = self._analyze([
            self._row(price, recorded_at, history_id=index)
            for index, (price, recorded_at) in enumerate(zip((100, 110, 105, 120), dates), 1)
        ])
        self.assertEqual(len(result["weekly_trends"]), 3)
        self.assertTrue(result["weekly_trend_available"])
        self.assertEqual([item["period"] for item in result["monthly_trends"]], ["2026-01", "2026-02"])
        self.assertTrue(result["monthly_trend_available"])
        self.assertEqual(result["weekly_trends"][0]["observation_count"], 2)

    def test_database_connection_failure_returns_error_result(self):
        with patch.object(history, "get_db_connection", side_effect=RuntimeError("offline")):
            result = history.analyze_price_history(7)
        self.assertEqual(result["observation_count"], 0)
        self.assertIn("error", result)
        self.assertEqual(result["trend"], "Insufficient data")

    def test_cursor_and_connection_are_closed_after_success(self):
        self._analyze([])
        self.cursor.close.assert_called_once_with()
        self.connection.close.assert_called_once_with()

    def test_connection_is_closed_when_cursor_creation_fails(self):
        self.connection.cursor.side_effect = RuntimeError("cursor unavailable")
        with patch.object(history, "get_db_connection", return_value=self.connection):
            result = history.analyze_price_history(7)
        self.assertIn("error", result)
        self.connection.close.assert_called_once_with()

    def test_calculate_discount_percentage_validates_inputs(self):
        self.assertEqual(
            history.calculate_discount_percentage(Decimal("750"), Decimal("1000")),
            Decimal("25.00"),
        )
        for selling, original in (
            (1000, 1000),
            (1100, 1000),
            (0, 1000),
            (-10, 1000),
            (500, None),
            (500, "NaN"),
            (True, 1000),
        ):
            with self.subTest(selling=selling, original=original):
                self.assertIsNone(history.calculate_discount_percentage(selling, original))

    def test_discount_summary_calculates_stats_trend_and_rejects_invalid_mrp(self):
        rows = [
            self._row(900, datetime(2026, 1, 1), history_id=1, original_price=1000),   # 10.00%
            self._row(800, datetime(2026, 1, 2), history_id=2, original_price=1000),   # 20.00%
            self._row(850, datetime(2026, 1, 3), history_id=3, original_price=800),    # invalid MRP <= price
            self._row(700, datetime(2026, 1, 4), history_id=4, original_price=1000),   # 30.00%
        ]
        result, _ = self._analyze(rows)
        summary = result["discount_summary"]
        self.assertEqual(summary["verified_discount_count"], 3)
        self.assertEqual(result["data_quality"]["invalid_original_price_count"], 1)
        self.assertEqual(summary["current_discount_percentage"], Decimal("30.00"))
        self.assertEqual(summary["average_discount_percentage"], Decimal("20.00"))
        self.assertEqual(summary["highest_discount_percentage"], Decimal("30.00"))
        self.assertEqual(summary["lowest_discount_percentage"], Decimal("10.00"))
        self.assertEqual(summary["discount_trend"], "Increasing")
        self.assertEqual(summary["discount_change_pp"], Decimal("10.00"))
        self.assertEqual(summary["comparison_to_average_pp"], Decimal("10.00"))
        self.assertEqual(summary["comparison_label"], "Above historical average")
        self.assertFalse(summary["unusually_high_available"])
        self.assertFalse(summary["is_unusually_high"])

    def test_unusually_high_discount_requires_sufficient_history(self):
        rows = [
            self._row(900, datetime(2026, 1, 1), history_id=1, original_price=1000),  # 10%
            self._row(890, datetime(2026, 1, 2), history_id=2, original_price=1000),  # 11%
            self._row(900, datetime(2026, 1, 3), history_id=3, original_price=1000),  # 10%
            self._row(880, datetime(2026, 1, 4), history_id=4, original_price=1000),  # 12%
            self._row(650, datetime(2026, 1, 5), history_id=5, original_price=1000),  # 35%
        ]
        result, _ = self._analyze(rows)
        summary = result["discount_summary"]
        self.assertTrue(summary["unusually_high_available"])
        self.assertTrue(summary["is_unusually_high"])
        self.assertIn("exceeds", summary["unusually_high_reason"])


if __name__ == "__main__":
    unittest.main()
