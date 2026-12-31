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


def candidate_evaluation(
    *,
    random_forest_mae=Decimal("1.2"),
    xgboost_mae=Decimal("3.5"),
    smoothing_mae=Decimal("3"),
    baseline_maes=(Decimal("8"), Decimal("7")),
    signed_errors=(Decimal("-2"), Decimal("-1"), Decimal("0"), Decimal("1"), Decimal("2")),
    xgboost_signed_errors=(Decimal("-2"), Decimal("-1"), Decimal("0"), Decimal("1"), Decimal("2")),
):
    def predictions_for(errors):
        predictions = []
        for index, error in enumerate(errors):
            actual = Decimal("100") + index
            predictions.append({
                "origin_date": date(2026, 1, 1) + timedelta(days=index),
                "target_date": date(2026, 1, 8) + timedelta(days=index),
                "actual_price": actual,
                "predicted_price": actual - error,
            })
        return predictions

    predictions = predictions_for(signed_errors)
    xgboost_predictions = predictions_for(xgboost_signed_errors)
    return {
        "origins": [{"origin_date": item["origin_date"]} for item in predictions],
        "models": {
            "random_forest": {
                "predictions": predictions,
                "metrics": {"mae": random_forest_mae},
            },
            "xgboost": {
                "predictions": xgboost_predictions,
                "metrics": {"mae": xgboost_mae},
            },
            "simple_exponential_smoothing": {
                "predictions": [],
                "metrics": {"mae": smoothing_mae},
            },
            "last_observed_price": {
                "predictions": [],
                "metrics": {"mae": baseline_maes[0]},
            },
            "moving_average_7_observations": {
                "predictions": [],
                "metrics": {"mae": baseline_maes[1]},
            },
        },
    }


class ForecastAlgorithmTests(unittest.TestCase):
    def test_baselines_calculate_last_and_trailing_average(self):
        prices = [Decimal("10"), Decimal("20"), Decimal("30")]
        self.assertEqual(forecast.last_observed_baseline(prices), Decimal("30"))
        self.assertEqual(forecast.moving_average_baseline(prices, window=2), Decimal("25"))

    def test_simple_exponential_smoothing_is_explainable_and_deterministic(self):
        result = forecast.simple_exponential_smoothing([100, 200], alpha=Decimal("0.5"))
        self.assertEqual(result, Decimal("150.0"))

    def test_error_metrics_calculate_mae_rmse_and_percentage_mape(self):
        metrics = forecast._calculate_error_metrics(
            [Decimal("100"), Decimal("200")],
            [Decimal("110"), Decimal("180")],
        )

        self.assertEqual(metrics["mae"], Decimal("15"))
        self.assertEqual(metrics["rmse"], Decimal("250").sqrt())
        self.assertEqual(metrics["mape_pct"], Decimal("10"))
        self.assertEqual(metrics["sample_count"], 2)
        self.assertEqual(metrics["excluded_actual_count"], 0)

    def test_error_metrics_exclude_invalid_actuals_and_handle_empty_samples(self):
        metrics = forecast._calculate_error_metrics(
            [Decimal("0"), Decimal("NaN"), None, Decimal("-1"), Decimal("100")],
            [Decimal("10"), Decimal("20"), Decimal("30"), Decimal("40"), Decimal("110")],
        )

        self.assertEqual(metrics["mae"], Decimal("10"))
        self.assertEqual(metrics["rmse"], Decimal("10"))
        self.assertEqual(metrics["mape_pct"], Decimal("10"))
        self.assertEqual(metrics["sample_count"], 1)
        self.assertEqual(metrics["excluded_actual_count"], 4)

        empty = forecast._calculate_error_metrics(
            [Decimal("0"), None], [Decimal("1"), Decimal("2")]
        )
        self.assertEqual(empty["mae"], None)
        self.assertEqual(empty["rmse"], None)
        self.assertEqual(empty["mape_pct"], None)
        self.assertEqual(empty["sample_count"], 0)
        self.assertEqual(empty["excluded_actual_count"], 2)

    def test_error_metrics_reject_mismatched_values_and_invalid_predictions(self):
        with self.assertRaisesRegex(ValueError, "equal lengths"):
            forecast._calculate_error_metrics([Decimal("100")], [])

        for invalid_prediction in (None, Decimal("0"), Decimal("-1"), Decimal("NaN")):
            with self.subTest(prediction=invalid_prediction):
                with self.assertRaisesRegex(ValueError, "finite positive"):
                    forecast._calculate_error_metrics(
                        [Decimal("100")], [invalid_prediction]
                    )

    def test_chronological_origins_keep_current_tolerance_and_last_twelve(self):
        start = date(2026, 1, 1)
        rows = daily_rows(70)
        observations, _ = forecast._clean_automatic_observations(rows)

        origins = forecast._build_chronological_origins(
            observations, 7, min_training_observations=14
        )

        self.assertEqual(len(origins), 12)
        self.assertEqual(
            origins[0]["origin_date"], observations[-18]["date"]
        )
        self.assertEqual(origins[-1]["origin_date"], observations[-7]["date"])
        self.assertTrue(all(
            len(origin["training_observations"]) >= 14
            and origin["training_observations"][-1]["date"] == origin["origin_date"]
            and origin["target_date"] == origin["origin_date"] + timedelta(days=7)
            and abs((origin["actual_date"] - origin["target_date"]).days) <= 1
            and (origin["actual_date"] - origin["origin_date"]).days >= 6
            for origin in origins
        ))

        near_target_rows = daily_rows(11, start=start)
        near_target_rows.extend(daily_rows(1, start=start + timedelta(days=18)))
        near_target, _ = forecast._clean_automatic_observations(near_target_rows)
        accepted = forecast._build_chronological_origins(
            near_target, 7, min_training_observations=11
        )
        self.assertEqual(len(accepted), 1)
        self.assertEqual(accepted[0]["actual_date"], start + timedelta(days=18))

        outside_tolerance_rows = daily_rows(11, start=start)
        outside_tolerance_rows.extend(daily_rows(1, start=start + timedelta(days=19)))
        outside_tolerance, _ = forecast._clean_automatic_observations(
            outside_tolerance_rows
        )
        rejected = forecast._build_chronological_origins(
            outside_tolerance, 7, min_training_observations=11
        )
        self.assertEqual(rejected, [])

    def test_chronological_model_evaluation_shares_origins_without_future_rows(self):
        observations, _ = forecast._clean_automatic_observations(daily_rows(70))
        observed_training_ends = {"last": [], "average": []}

        def last_price(training_observations, horizon_days):
            observed_training_ends["last"].append(training_observations[-1]["date"])
            return forecast.last_observed_baseline(
                [item["price"] for item in training_observations]
            )

        def average_price(training_observations, horizon_days):
            observed_training_ends["average"].append(training_observations[-1]["date"])
            return forecast.moving_average_baseline(
                [item["price"] for item in training_observations]
            )

        evaluation = forecast._evaluate_chronological_models(
            observations,
            7,
            {"last": last_price, "average": average_price},
            min_training_observations=14,
        )

        origin_dates = [origin["origin_date"] for origin in evaluation["origins"]]
        self.assertEqual(len(origin_dates), 12)
        for name in ("last", "average"):
            model = evaluation["models"][name]
            self.assertEqual(
                [prediction["origin_date"] for prediction in model["predictions"]],
                origin_dates,
            )
            self.assertEqual(observed_training_ends[name], origin_dates)
            self.assertEqual(model["metrics"]["sample_count"], 12)
            self.assertEqual(model["metrics"]["excluded_actual_count"], 0)

        thirty_day_observations, _ = forecast._clean_automatic_observations(
            daily_rows(160)
        )
        thirty_day = forecast._build_chronological_origins(
            thirty_day_observations, 30, min_training_observations=30
        )
        self.assertTrue(all(
            (right["origin_date"] - left["origin_date"]).days == 7
            for left, right in zip(thirty_day, thirty_day[1:])
        ))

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
        self.assertEqual(result["forecast"]["backtest_mae"], Decimal("2.00"))
        self.assertEqual(result["forecast"]["baseline_mae"], Decimal("4.00"))
        self.assertEqual(result["forecast"]["baseline_model_name"], "moving_average_7_observations")
        self.assertEqual(result["forecast"]["backtest_origin_count"], 5)

    def test_upper_bound_at_decimal_maximum_remains_eligible_and_unchanged(self):
        maximum = forecast._MAX_DECIMAL_10_2
        rows = daily_rows(35, price_fn=lambda _index: maximum)
        calibration = {
            "errors": [Decimal("-0.02"), Decimal("-0.01"), Decimal("0"), Decimal("0"), Decimal("0")],
            "model_mae": Decimal("0.01"),
            "baseline_mae": {"last_observed_price": Decimal("1.00")},
        }

        with patch.object(forecast, "_backtest", return_value=calibration):
            result = forecast.forecast_series(rows, 7, as_of=date(2026, 2, 4))

        self.assertTrue(result["eligible"])
        self.assertEqual(result["forecast"]["predicted_price"], maximum)
        self.assertEqual(result["forecast"]["upper_bound"], maximum)
        self.assertLessEqual(result["forecast"]["lower_bound"], result["forecast"]["upper_bound"])

    def test_upper_bound_over_decimal_maximum_is_rejected(self):
        rows = daily_rows(35, price_fn=lambda _index: forecast._MAX_DECIMAL_10_2)
        calibration = {
            "errors": [Decimal("0"), Decimal("0"), Decimal("0"), Decimal("1"), Decimal("1")],
            "model_mae": Decimal("0.01"),
            "baseline_mae": {"last_observed_price": Decimal("1.00")},
        }

        with patch.object(forecast, "_backtest", return_value=calibration):
            result = forecast.forecast_series(rows, 7, as_of=date(2026, 2, 4))

        self.assertFalse(result["eligible"])
        self.assertIsNone(result["forecast"])
        self.assertEqual(result["reason"], forecast._FORECAST_VALUE_REJECTION_REASON)

    def test_nonpositive_calculated_lower_bound_is_rejected(self):
        calibration = {
            "errors": [Decimal("-200"), Decimal("-100"), Decimal("-50"), Decimal("0"), Decimal("0")],
            "model_mae": Decimal("1"),
            "baseline_mae": {"last_observed_price": Decimal("10")},
        }

        with patch.object(forecast, "_backtest", return_value=calibration):
            result = forecast.forecast_series(
                daily_rows(35), 7, as_of=date(2026, 2, 4)
            )

        self.assertFalse(result["eligible"])
        self.assertEqual(result["reason"], forecast._FORECAST_VALUE_REJECTION_REASON)

    def test_nonfinite_or_out_of_range_backtest_values_are_rejected(self):
        base_errors = [Decimal("-1"), Decimal("-0.5"), Decimal("0"), Decimal("0.5"), Decimal("1")]
        invalid_calibrations = []
        for invalid in (Decimal("NaN"), Decimal("Infinity"), Decimal("-Infinity")):
            invalid_calibrations.append({
                "errors": [*base_errors[:-1], invalid],
                "model_mae": Decimal("1"),
                "baseline_mae": {"last_observed_price": Decimal("2")},
            })
            invalid_calibrations.append({
                "errors": base_errors,
                "model_mae": invalid,
                "baseline_mae": {"last_observed_price": Decimal("2")},
            })
            invalid_calibrations.append({
                "errors": base_errors,
                "model_mae": Decimal("1"),
                "baseline_mae": {"last_observed_price": invalid},
            })
        invalid_calibrations.extend((
            {
                "errors": base_errors,
                "model_mae": forecast._MAX_DECIMAL_10_2 + Decimal("0.01"),
                "baseline_mae": {"last_observed_price": Decimal("2")},
            },
            {
                "errors": base_errors,
                "model_mae": Decimal("1"),
                "baseline_mae": {
                    "last_observed_price": forecast._MAX_DECIMAL_10_2 + Decimal("0.01")
                },
            },
        ))

        for calibration in invalid_calibrations:
            with self.subTest(calibration=calibration):
                with patch.object(forecast, "_backtest", return_value=calibration):
                    result = forecast.forecast_series(
                        daily_rows(35), 7, as_of=date(2026, 2, 4)
                    )
                self.assertFalse(result["eligible"])
                self.assertIsNone(result["forecast"])
                self.assertEqual(result["reason"], forecast._FORECAST_VALUE_REJECTION_REASON)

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

    def test_backtest_preserves_signed_errors_and_mae_while_adding_metrics(self):
        observations, _ = forecast._clean_automatic_observations(
            daily_rows(70, price_fn=lambda index: 100 + index)
        )
        origins = forecast._build_chronological_origins(
            observations,
            7,
            min_training_observations=forecast.MIN_TRAINING[7],
        )
        expected_errors = [
            origin["actual_price"] - forecast.simple_exponential_smoothing(
                [item["price"] for item in origin["training_observations"]],
                forecast.MODEL_ALPHA,
            )
            for origin in origins
        ]

        result = forecast._backtest(observations, 7)

        self.assertEqual(result["errors"], expected_errors)
        self.assertEqual(result["model_mae"], result["model_metrics"]["mae"])
        self.assertEqual(
            result["baseline_mae"]["last_observed_price"],
            result["baseline_metrics"]["last_observed_price"]["mae"],
        )
        self.assertEqual(
            result["baseline_mae"]["moving_average_7_observations"],
            result["baseline_metrics"]["moving_average_7_observations"]["mae"],
        )
        self.assertEqual(result["model_metrics"]["sample_count"], len(expected_errors))

    def test_tree_candidates_and_references_share_history_only_origins(self):
        for horizon, count in ((7, 90), (30, 160)):
            with self.subTest(horizon=horizon):
                observations, _ = forecast._clean_automatic_observations(
                    daily_rows(count)
                )
                observed_training_ends = {"random_forest": [], "xgboost": []}

                def fixed_prediction(model_name):
                    def predict(training, _horizon):
                        observed_training_ends[model_name].append(
                            training[-1]["date"]
                        )
                        return Decimal("100")
                    return predict

                with (
                    patch.object(
                        forecast.random_forest,
                        "predict_price",
                        side_effect=fixed_prediction("random_forest"),
                    ),
                    patch.object(
                        forecast.xgboost,
                        "predict_price",
                        side_effect=fixed_prediction("xgboost"),
                    ),
                ):
                    evaluation = forecast._evaluate_candidate_models(
                        observations, horizon
                    )

                self.assertIsNotNone(evaluation)
                origin_dates = [
                    item["origin_date"] for item in evaluation["origins"]
                ]
                for model_name in ("random_forest", "xgboost"):
                    self.assertEqual(
                        observed_training_ends[model_name], origin_dates
                    )
                self.assertEqual(set(evaluation["models"]), {
                    "simple_exponential_smoothing",
                    "last_observed_price",
                    "moving_average_7_observations",
                    "random_forest",
                    "xgboost",
                })
                for model in evaluation["models"].values():
                    self.assertEqual(
                        [item["origin_date"] for item in model["predictions"]],
                        origin_dates,
                    )
                    self.assertEqual(
                        model["metrics"]["sample_count"], len(origin_dates)
                    )

    def test_random_forest_must_beat_both_references_by_five_percent(self):
        qualifies = candidate_evaluation(
            random_forest_mae=Decimal("2.85"),
            smoothing_mae=Decimal("3"),
            baseline_maes=(Decimal("8"), Decimal("3")),
        )
        misses_smoothing = candidate_evaluation(
            random_forest_mae=Decimal("2.86"),
            smoothing_mae=Decimal("3"),
            baseline_maes=(Decimal("8"), Decimal("3")),
        )
        misses_baseline = candidate_evaluation(
            random_forest_mae=Decimal("2.71"),
            smoothing_mae=Decimal("3"),
            baseline_maes=(Decimal("8"), Decimal("2.85")),
        )

        self.assertTrue(forecast._random_forest_beats_references(qualifies))
        self.assertFalse(forecast._random_forest_beats_references(misses_smoothing))
        self.assertFalse(forecast._random_forest_beats_references(misses_baseline))

    def test_xgboost_must_beat_every_existing_model_by_five_percent(self):
        qualifies = candidate_evaluation(
            random_forest_mae=Decimal("3"),
            xgboost_mae=Decimal("2.85"),
            smoothing_mae=Decimal("4"),
            baseline_maes=(Decimal("8"), Decimal("7")),
        )
        misses_random_forest = candidate_evaluation(
            random_forest_mae=Decimal("3"),
            xgboost_mae=Decimal("2.86"),
            smoothing_mae=Decimal("4"),
            baseline_maes=(Decimal("8"), Decimal("7")),
        )
        misses_smoothing = candidate_evaluation(
            random_forest_mae=Decimal("4"),
            xgboost_mae=Decimal("2.86"),
            smoothing_mae=Decimal("3"),
            baseline_maes=(Decimal("8"), Decimal("7")),
        )
        misses_best_baseline = candidate_evaluation(
            random_forest_mae=Decimal("4"),
            xgboost_mae=Decimal("2.86"),
            smoothing_mae=Decimal("5"),
            baseline_maes=(Decimal("8"), Decimal("3")),
        )

        self.assertTrue(forecast._xgboost_beats_references(qualifies))
        self.assertFalse(
            forecast._xgboost_beats_references(misses_random_forest)
        )
        self.assertFalse(forecast._xgboost_beats_references(misses_smoothing))
        self.assertFalse(
            forecast._xgboost_beats_references(misses_best_baseline)
        )

    def test_random_forest_uses_its_own_signed_errors_for_forecast_interval(self):
        rows = daily_rows(35)
        candidate = candidate_evaluation()
        backtest = {
            "errors": [Decimal("5")] * 5,
            "model_mae": Decimal("3"),
            "baseline_mae": {
                "last_observed_price": Decimal("8"),
                "moving_average_7_observations": Decimal("7"),
            },
        }
        with (
            patch.object(forecast, "_backtest", return_value=backtest),
            patch.object(
                forecast, "_evaluate_candidate_models", return_value=candidate
            ),
            patch.object(
                forecast.random_forest, "predict_price", return_value=Decimal("150")
            ) as predict_price,
        ):
            result = forecast._forecast_series_for_generation(
                rows, 7, as_of=date(2026, 2, 4)
            )

        self.assertTrue(result["eligible"])
        self.assertEqual(
            result["forecast"]["model_name"], "random_forest_direct_7d"
        )
        self.assertEqual(result["forecast"]["predicted_price"], Decimal("150"))
        self.assertEqual(result["forecast"]["lower_bound"], Decimal("148.40"))
        self.assertEqual(result["forecast"]["upper_bound"], Decimal("151.60"))
        self.assertEqual(result["forecast"]["backtest_origin_count"], 5)
        self.assertEqual(
            result["forecast"]["baseline_model_name"],
            "moving_average_7_observations",
        )
        predict_price.assert_called_once()

    def test_random_forest_falls_back_when_it_misses_either_five_percent_gate(self):
        rows = daily_rows(35)
        candidate = candidate_evaluation(
            random_forest_mae=Decimal("2.86"),
            smoothing_mae=Decimal("3"),
            baseline_maes=(Decimal("8"), Decimal("7")),
        )
        backtest = {
            "errors": [Decimal("1")] * 5,
            "model_mae": Decimal("3"),
            "baseline_mae": {
                "last_observed_price": Decimal("8"),
                "moving_average_7_observations": Decimal("7"),
            },
        }
        with (
            patch.object(forecast, "_backtest", return_value=backtest),
            patch.object(
                forecast, "_evaluate_candidate_models", return_value=candidate
            ),
            patch.object(forecast.random_forest, "predict_price") as predict_price,
        ):
            result = forecast._forecast_series_for_generation(
                rows, 7, as_of=date(2026, 2, 4)
            )

        self.assertTrue(result["eligible"])
        self.assertTrue(
            result["forecast"]["model_name"].startswith(
                "simple_exponential_smoothing"
            )
        )
        predict_price.assert_not_called()

    def test_random_forest_can_win_when_ses_fails_its_baseline_gate(self):
        rows = daily_rows(35)
        candidate = candidate_evaluation(
            random_forest_mae=Decimal("1"),
            smoothing_mae=Decimal("8"),
            baseline_maes=(Decimal("10"), Decimal("7")),
        )
        backtest = {
            "errors": [Decimal("1")] * 5,
            "model_mae": Decimal("7.8"),
            "baseline_mae": {
                "last_observed_price": Decimal("10"),
                "moving_average_7_observations": Decimal("8"),
            },
        }
        with (
            patch.object(forecast, "_backtest", return_value=backtest),
            patch.object(
                forecast, "_evaluate_candidate_models", return_value=candidate
            ),
            patch.object(
                forecast.random_forest, "predict_price", return_value=Decimal("150")
            ),
        ):
            result = forecast._forecast_series_for_generation(
                rows, 7, as_of=date(2026, 2, 4)
            )

        self.assertTrue(result["eligible"])
        self.assertEqual(
            result["forecast"]["model_name"], "random_forest_direct_7d"
        )

    def test_xgboost_wins_only_after_beating_all_models_and_uses_its_errors(self):
        rows = daily_rows(35)
        candidate = candidate_evaluation(
            random_forest_mae=Decimal("1.2"),
            xgboost_mae=Decimal("0.8"),
            smoothing_mae=Decimal("3"),
            baseline_maes=(Decimal("8"), Decimal("7")),
            xgboost_signed_errors=(
                Decimal("-1"), Decimal("-1"), Decimal("0"),
                Decimal("1"), Decimal("1"),
            ),
        )
        backtest = {
            "errors": [Decimal("5")] * 5,
            "model_mae": Decimal("3"),
            "baseline_mae": {
                "last_observed_price": Decimal("8"),
                "moving_average_7_observations": Decimal("7"),
            },
        }
        with (
            patch.object(forecast, "_backtest", return_value=backtest),
            patch.object(
                forecast, "_evaluate_candidate_models", return_value=candidate
            ),
            patch.object(
                forecast.xgboost, "predict_price", return_value=Decimal("150")
            ) as predict_xgboost,
            patch.object(
                forecast.random_forest, "predict_price"
            ) as predict_random_forest,
        ):
            result = forecast._forecast_series_for_generation(
                rows, 7, as_of=date(2026, 2, 4)
            )

        self.assertTrue(result["eligible"])
        self.assertEqual(
            result["forecast"]["model_name"], "xgboost_direct_7d"
        )
        self.assertEqual(result["forecast"]["predicted_price"], Decimal("150"))
        self.assertEqual(result["forecast"]["lower_bound"], Decimal("149.00"))
        self.assertEqual(result["forecast"]["upper_bound"], Decimal("151.00"))
        self.assertEqual(result["forecast"]["backtest_origin_count"], 5)
        predict_xgboost.assert_called_once()
        predict_random_forest.assert_not_called()

    def test_xgboost_ineligibility_falls_back_to_eligible_random_forest(self):
        rows = daily_rows(35)
        candidate = candidate_evaluation(
            random_forest_mae=Decimal("1.2"),
            xgboost_mae=Decimal("0.8"),
            smoothing_mae=Decimal("3"),
            baseline_maes=(Decimal("8"), Decimal("7")),
        )
        backtest = {
            "errors": [Decimal("1")] * 5,
            "model_mae": Decimal("3"),
            "baseline_mae": {
                "last_observed_price": Decimal("8"),
                "moving_average_7_observations": Decimal("7"),
            },
        }
        with (
            patch.object(forecast, "_backtest", return_value=backtest),
            patch.object(
                forecast, "_evaluate_candidate_models", return_value=candidate
            ),
            patch.object(
                forecast.xgboost,
                "predict_price",
                side_effect=forecast.xgboost.XGBoostIneligibleError("insufficient"),
            ),
            patch.object(
                forecast.random_forest, "predict_price", return_value=Decimal("155")
            ) as predict_random_forest,
        ):
            result = forecast._forecast_series_for_generation(
                rows, 7, as_of=date(2026, 2, 4)
            )

        self.assertTrue(result["eligible"])
        self.assertEqual(
            result["forecast"]["model_name"], "random_forest_direct_7d"
        )
        predict_random_forest.assert_called_once()

    def test_xgboost_that_misses_the_gate_keeps_eligible_random_forest(self):
        rows = daily_rows(35)
        candidate = candidate_evaluation(
            random_forest_mae=Decimal("1.2"),
            xgboost_mae=Decimal("1.3"),
            smoothing_mae=Decimal("3"),
            baseline_maes=(Decimal("8"), Decimal("7")),
        )
        backtest = {
            "errors": [Decimal("1")] * 5,
            "model_mae": Decimal("3"),
            "baseline_mae": {
                "last_observed_price": Decimal("8"),
                "moving_average_7_observations": Decimal("7"),
            },
        }
        with (
            patch.object(forecast, "_backtest", return_value=backtest),
            patch.object(
                forecast, "_evaluate_candidate_models", return_value=candidate
            ),
            patch.object(forecast.xgboost, "predict_price") as predict_xgboost,
            patch.object(
                forecast.random_forest, "predict_price", return_value=Decimal("155")
            ) as predict_random_forest,
        ):
            result = forecast._forecast_series_for_generation(
                rows, 7, as_of=date(2026, 2, 4)
            )

        self.assertTrue(result["eligible"])
        self.assertEqual(
            result["forecast"]["model_name"], "random_forest_direct_7d"
        )
        predict_xgboost.assert_not_called()
        predict_random_forest.assert_called_once()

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

    @patch.object(forecast, "_forecast_series_for_generation")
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
        self.assertEqual(summary["generated"], 3)
        inserts = [call.args[0] for call in self.cursor.execute.call_args_list if "INSERT INTO price_predictions" in call.args[0]]
        self.assertEqual(len(inserts), 3)
        self.assertTrue(all("ON DUPLICATE KEY UPDATE prediction_id = prediction_id" in sql for sql in inserts))
        self.connection.commit.assert_called_once_with()

    @patch.object(forecast, "_forecast_series_for_generation")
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
        self.assertEqual(first["generated"], 3)
        self.assertEqual(second["generated"], 0)
        self.assertEqual(second["existing"], 3)
        inserts = [call.args[0] for call in self.cursor.execute.call_args_list if "INSERT INTO price_predictions" in call.args[0]]
        self.assertEqual(len(inserts), 6)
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

    @patch.object(forecast, "_forecast_series_for_generation")
    def test_forecast_failure_isolated_to_horizon_and_other_pairs_commit(self, make_forecast):
        first_pair = {"product_id": 4, "store_id": 8}
        second_pair = {"product_id": 5, "store_id": 9}
        first_observations = [{"product_id": 4, "store_id": 8}]
        second_observations = [{"product_id": 5, "store_id": 9}]
        self.cursor.fetchall.side_effect = [
            [first_pair, second_pair],
            first_observations,
            second_observations,
        ]

        def forecast_for_pair(observations, horizon, as_of):
            if observations is first_observations and horizon == 7:
                raise RuntimeError("sensitive internal details")
            return {
                "eligible": True,
                "forecast": {
                    "origin_date": as_of,
                    "prediction_date": as_of + timedelta(days=horizon),
                    "predicted_price": Decimal("100"),
                    "lower_bound": Decimal("90"),
                    "upper_bound": Decimal("110"),
                    "model_name": "ses",
                    "training_observation_count": 35,
                    "backtest_mae": Decimal("2"),
                    "baseline_model_name": "last",
                    "baseline_mae": Decimal("3"),
                    "backtest_origin_count": 5,
                },
            }

        make_forecast.side_effect = forecast_for_pair
        self.cursor.rowcount = 1
        service = forecast.PriceForecastService(
            connection_factory=MagicMock(return_value=self.connection)
        )

        with self.assertLogs(forecast.logger, level="ERROR") as logged:
            summary = service.generate(as_of=date(2026, 2, 4))

        # 2 pairs * 3 horizons = 6 total, minus 1 failure for (pair 1, horizon 7) = 5 generated
        self.assertEqual(summary["generated"], 5)
        self.assertEqual(summary["errors"], 1)
        self.assertEqual(
            summary["failures"],
            [{
                "product_id": 4,
                "store_id": 8,
                "horizon_days": 7,
                "error_type": "RuntimeError",
            }],
        )
        self.assertIn("product_id=4", logged.output[0])
        self.assertIn("store_id=8", logged.output[0])
        self.assertIn("horizon_days=7", logged.output[0])
        self.assertNotIn("sensitive internal details", logged.output[0])
        sql = [call.args[0] for call in self.cursor.execute.call_args_list]
        self.assertIn("ROLLBACK TO SAVEPOINT forecast_horizon_0_7", sql)
        self.connection.commit.assert_called_once_with()
        self.connection.rollback.assert_not_called()

    @patch.object(forecast, "_forecast_series_for_generation")
    def test_history_load_failure_isolated_to_its_product_retailer_pair(self, make_forecast):
        first_pair = {"product_id": 4, "store_id": 8}
        second_pair = {"product_id": 5, "store_id": 9}
        second_observations = [{"product_id": 5, "store_id": 9}]
        self.cursor.fetchall.side_effect = [
            [first_pair, second_pair],
            RuntimeError("history query failed"),
            second_observations,
        ]
        make_forecast.return_value = {
            "eligible": True,
            "forecast": {
                "origin_date": date(2026, 2, 4),
                "prediction_date": date(2026, 2, 11),
                "predicted_price": Decimal("100"),
                "lower_bound": Decimal("90"),
                "upper_bound": Decimal("110"),
                "model_name": "ses",
                "training_observation_count": 35,
                "backtest_mae": Decimal("2"),
                "baseline_model_name": "last",
                "baseline_mae": Decimal("3"),
                "backtest_origin_count": 5,
            },
        }
        self.cursor.rowcount = 1
        service = forecast.PriceForecastService(
            connection_factory=MagicMock(return_value=self.connection)
        )

        with self.assertLogs(forecast.logger, level="ERROR"):
            summary = service.generate(as_of=date(2026, 2, 4))

        # 2 pairs * 3 horizons = 6 total, minus 3 failures for first pair (load failure affects all horizons) = 3
        # Wait - load failure for first pair means ALL 3 horizons for that pair fail, second pair has 3 horizons
        self.assertEqual(summary["generated"], 3)
        self.assertEqual(summary["errors"], 1)
        self.assertEqual(
            summary["failures"][0],
            {
                "product_id": 4,
                "store_id": 8,
                "horizon_days": None,
                "error_type": "RuntimeError",
            },
        )
        # make_forecast should only be called for second pair (3 horizons)
        self.assertEqual(make_forecast.call_count, 3)
        sql = [call.args[0] for call in self.cursor.execute.call_args_list]
        self.assertIn("ROLLBACK TO SAVEPOINT forecast_pair_0", sql)
        self.connection.commit.assert_called_once_with()
        self.connection.rollback.assert_not_called()

    @patch.object(forecast, "_forecast_series_for_generation")
    def test_failed_forecast_insert_rolls_back_only_its_horizon(self, make_forecast):
        pair = {"product_id": 4, "store_id": 8}
        self.cursor.fetchall.side_effect = [[pair], []]
        make_forecast.return_value = {
            "eligible": True,
            "forecast": {
                "origin_date": date(2026, 2, 4),
                "prediction_date": date(2026, 2, 11),
                "predicted_price": Decimal("100"),
                "lower_bound": Decimal("90"),
                "upper_bound": Decimal("110"),
                "model_name": "ses",
                "training_observation_count": 35,
                "backtest_mae": Decimal("2"),
                "baseline_model_name": "last",
                "baseline_mae": Decimal("3"),
                "backtest_origin_count": 5,
            },
        }
        insert_failed = False

        def execute(sql, parameters=None):
            nonlocal insert_failed
            if "INSERT INTO price_predictions" in sql and not insert_failed:
                insert_failed = True
                raise RuntimeError("write rejected")

        self.cursor.execute.side_effect = execute
        self.cursor.rowcount = 1
        service = forecast.PriceForecastService(
            connection_factory=MagicMock(return_value=self.connection)
        )

        with self.assertLogs(forecast.logger, level="ERROR"):
            summary = service.generate(as_of=date(2026, 2, 4))

        # 3 horizons total, 1 fails on insert = 2 generated
        self.assertEqual(summary["generated"], 2)
        self.assertEqual(summary["errors"], 1)
        self.assertEqual(summary["failures"][0]["horizon_days"], 7)
        self.assertTrue(insert_failed)
        self.connection.commit.assert_called_once_with()
        self.connection.rollback.assert_not_called()

    @patch.object(forecast, "_forecast_series_for_generation")
    def test_savepoint_rollback_failure_remains_a_fatal_transaction_error(self, make_forecast):
        pair = {"product_id": 4, "store_id": 8}
        self.cursor.fetchall.side_effect = [[pair], []]
        make_forecast.side_effect = RuntimeError("model failed")

        def execute(sql, parameters=None):
            if sql.startswith("ROLLBACK TO SAVEPOINT"):
                raise RuntimeError("savepoint rollback failed")

        self.cursor.execute.side_effect = execute
        service = forecast.PriceForecastService(
            connection_factory=MagicMock(return_value=self.connection)
        )

        with self.assertRaisesRegex(RuntimeError, "savepoint rollback failed"):
            service.generate(as_of=date(2026, 2, 4))

        self.connection.rollback.assert_called_once_with()
        self.connection.commit.assert_not_called()

    def test_save_rejects_invalid_decimal_values_before_executing_insert(self):
        maximum = forecast._MAX_DECIMAL_10_2
        valid_forecast = {
            "origin_date": date(2026, 2, 4),
            "prediction_date": date(2026, 2, 11),
            "predicted_price": Decimal("100.00"),
            "lower_bound": Decimal("90.00"),
            "upper_bound": Decimal("110.00"),
            "backtest_mae": Decimal("2.00"),
            "baseline_mae": Decimal("3.00"),
            "model_name": "ses",
            "training_observation_count": 35,
            "baseline_model_name": "last",
            "backtest_origin_count": 5,
        }
        invalid_values = (
            {"predicted_price": maximum + Decimal("0.01")},
            {"predicted_price": Decimal("NaN")},
            {"lower_bound": Decimal("0")},
            {"lower_bound": Decimal("-0.01")},
            {"lower_bound": Decimal("111.00")},
            {"upper_bound": maximum + Decimal("0.01")},
            {"upper_bound": Decimal("Infinity")},
            {"backtest_mae": maximum + Decimal("0.01")},
            {"backtest_mae": Decimal("NaN")},
            {"baseline_mae": maximum + Decimal("0.01")},
            {"baseline_mae": Decimal("Infinity")},
        )

        for changes in invalid_values:
            with self.subTest(changes=changes):
                cursor = MagicMock()
                forecast_values = {**valid_forecast, **changes}
                with self.assertRaisesRegex(
                    ValueError, "cannot be represented safely"
                ):
                    forecast.PriceForecastService._save_forecast(
                        cursor, 4, 8, 7, {"forecast": forecast_values}
                    )
                cursor.execute.assert_not_called()

    @patch.object(forecast, "_forecast_series_for_generation")
    def test_generator_never_inserts_an_unrepresentable_forecast(self, make_forecast):
        pair = {"product_id": 4, "store_id": 8}
        self.cursor.fetchall.side_effect = [[pair], []]
        make_forecast.return_value = {
            "eligible": True,
            "forecast": {
                "origin_date": date(2026, 2, 4),
                "prediction_date": date(2026, 2, 11),
                "predicted_price": Decimal("100"),
                "lower_bound": Decimal("90"),
                "upper_bound": forecast._MAX_DECIMAL_10_2 + Decimal("0.01"),
                "model_name": "ses",
                "training_observation_count": 35,
                "backtest_mae": Decimal("2"),
                "baseline_model_name": "last",
                "baseline_mae": Decimal("3"),
                "backtest_origin_count": 5,
            },
        }
        service = forecast.PriceForecastService(
            connection_factory=MagicMock(return_value=self.connection)
        )

        with self.assertLogs(forecast.logger, level="ERROR"):
            summary = service.generate(as_of=date(2026, 2, 4))

        self.assertFalse(any(
            "INSERT INTO price_predictions" in call.args[0]
            for call in self.cursor.execute.call_args_list
        ))
        # All 3 horizons (7, 15, 30) fail validation
        self.assertEqual(summary["errors"], 3)
        self.assertEqual(
            [failure["horizon_days"] for failure in summary["failures"]],
            [7, 15, 30],
        )
        self.connection.commit.assert_called_once_with()
        self.connection.rollback.assert_not_called()


class DashboardForecastLoaderTests(unittest.TestCase):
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
            "backtest_mae": Decimal("2.00"),
            "baseline_model_name": "last_observed_price",
            "baseline_mae": Decimal("3.00"),
            "backtest_origin_count": 5,
            "created_at": datetime.combine(origin, time(14)),
        }

    def test_loads_saved_forecasts_separately_by_product_retailer_and_horizon(self):
        origin = date(2026, 2, 4)
        connection = MagicMock()
        cursor = connection.cursor.return_value
        history_start = origin - timedelta(days=104)
        cursor.fetchall.side_effect = [
            [
                self._saved_forecast(8, 7, "101.25", origin),
                self._saved_forecast(8, 15, "95.25", origin),
                self._saved_forecast(8, 30, "91.25", origin),
                self._saved_forecast(9, 7, "201.25", origin),
                self._saved_forecast(9, 15, "195.25", origin),
                self._saved_forecast(9, 30, "191.25", origin),
            ],
            daily_rows(105, start=history_start, product_id=4, store_id=8),
            daily_rows(105, start=history_start, product_id=4, store_id=9),
        ]
        with (
            patch.object(forecast, "_backtest") as backtest,
            patch.object(forecast.random_forest, "predict_price") as predict_price,
        ):
            panels = forecast.load_dashboard_forecasts(
                4, [8, 9], as_of=origin, connection_factory=lambda: connection
            )

        self.assertEqual(
            {store_id: {horizon: status["forecast"]["predicted_price"]
                        for horizon, status in retailer.items()}
             for store_id, retailer in panels.items()},
            {
                8: {7: Decimal("101.25"), 15: Decimal("95.25"), 30: Decimal("91.25")},
                9: {7: Decimal("201.25"), 15: Decimal("195.25"), 30: Decimal("191.25")},
            },
        )
        self.assertTrue(all(
            status["available"]
            for retailer in panels.values()
            for status in retailer.values()
        ))
        backtest.assert_not_called()
        predict_price.assert_not_called()
        query, parameters = cursor.execute.call_args_list[0].args
        self.assertIn("WHERE product_id = %s AND store_id IN", query)
        self.assertEqual(parameters, (4, 8, 9, 7, 15, 30))
        self.assertEqual(cursor.execute.call_count, 3)
        self.assertTrue(all(
            call.args[0].lstrip().startswith("SELECT")
            for call in cursor.execute.call_args_list
        ))
        cursor.close.assert_called_once_with()
        connection.close.assert_called_once_with()

    def test_missing_saved_forecast_only_marks_its_retailer_horizon_unavailable(self):
        origin = date(2026, 2, 4)
        connection = MagicMock()
        cursor = connection.cursor.return_value
        history_start = origin - timedelta(days=104)
        cursor.fetchall.side_effect = [
            [self._saved_forecast(8, 7, "101.25", origin)],
            daily_rows(105, start=history_start, product_id=4, store_id=8),
            daily_rows(105, start=history_start, product_id=4, store_id=9),
        ]
        panels = forecast.load_dashboard_forecasts(
            4, [8, 9], as_of=origin, connection_factory=lambda: connection
        )

        self.assertTrue(panels[8][7]["available"])
        self.assertEqual(panels[8][7]["forecast"]["predicted_price"], Decimal("101.25"))
        for store_id, horizon in ((8, 30), (9, 7), (9, 30)):
            self.assertFalse(panels[store_id][horizon]["available"])
            self.assertIn("waiting for the scheduled", panels[store_id][horizon]["reason"])

    def test_saved_random_forest_is_visible_when_ses_fails_without_dashboard_fitting(self):
        origin = date(2026, 2, 4)
        rows = daily_rows(
            35,
            start=origin - timedelta(days=34),
            price_fn=lambda _index: 100,
        )
        ses_status = forecast.forecast_series(rows, 7, as_of=origin)
        self.assertFalse(ses_status["eligible"])

        saved = self._saved_forecast(8, 7, "100.00", origin)
        saved["model_name"] = "random_forest_direct_7d"
        connection = MagicMock()
        cursor = connection.cursor.return_value
        cursor.fetchall.side_effect = [[saved], rows]

        with (
            patch.object(forecast, "_backtest") as backtest,
            patch.object(forecast.random_forest, "predict_price") as predict_price,
        ):
            panels = forecast.load_dashboard_forecasts(
                4, [8], as_of=origin, connection_factory=lambda: connection
            )

        self.assertTrue(panels[8][7]["available"])
        self.assertEqual(
            panels[8][7]["forecast"]["model_name"], "random_forest_direct_7d"
        )
        backtest.assert_not_called()
        predict_price.assert_not_called()

    def test_query_failure_returns_unavailable_statuses_and_closes_resources(self):
        connection = MagicMock()
        cursor = connection.cursor.return_value
        cursor.execute.side_effect = RuntimeError("query failed")

        with self.assertLogs(forecast.logger, level="ERROR"):
            panels = forecast.load_dashboard_forecasts(
                4, [8, 9], as_of=date(2026, 2, 4),
                connection_factory=lambda: connection,
            )

        for store_id in (8, 9):
            for horizon in (7, 30):
                self.assertFalse(panels[store_id][horizon]["available"])
                self.assertIn("Forecast storage is unavailable", panels[store_id][horizon]["reason"])
        cursor.close.assert_called_once_with()
        connection.close.assert_called_once_with()


class ARIMACandidateIntegrationTests(unittest.TestCase):
    def test_arima_wins_when_it_beats_all_models_and_baselines(self):
        rows = daily_rows(45)
        candidate = candidate_evaluation(
            random_forest_mae=Decimal("2.0"),
            xgboost_mae=Decimal("2.2"),
            smoothing_mae=Decimal("3.0"),
            baseline_maes=(Decimal("8.0"), Decimal("7.0")),
        )
        arima_eval = {
            "origins": candidate["origins"],
            "models": {
                "arima": {
                    "predictions": candidate["models"]["random_forest"]["predictions"],
                    "metrics": {
                        "mae": Decimal("1.1"),
                        "rmse": Decimal("1.4"),
                        "mape_pct": Decimal("1.05"),
                    },
                },
                "simple_exponential_smoothing": candidate["models"]["simple_exponential_smoothing"],
                "last_observed_price": candidate["models"]["last_observed_price"],
                "moving_average_7_observations": candidate["models"]["moving_average_7_observations"],
            },
        }
        backtest = {
            "errors": [Decimal("2")] * 5,
            "model_mae": Decimal("3.0"),
            "baseline_mae": {
                "last_observed_price": Decimal("8.0"),
                "moving_average_7_observations": Decimal("7.0"),
            },
        }
        with (
            patch.object(forecast, "_backtest", return_value=backtest),
            patch.object(forecast, "_evaluate_candidate_models", return_value=candidate),
            patch.object(forecast, "_evaluate_arima_candidate", return_value=arima_eval),
            patch.object(forecast.arima, "predict_price", return_value=Decimal("98.50")) as predict_arima,
        ):
            result = forecast._forecast_series_for_generation(
                rows, 7, as_of=date(2026, 2, 14)
            )

        self.assertTrue(result["eligible"])
        self.assertEqual(result["forecast"]["model_name"], "arima_direct_7d")
        self.assertEqual(result["forecast"]["predicted_price"], Decimal("98.50"))
        self.assertEqual(result["forecast"]["backtest_rmse"], Decimal("1.40"))
        self.assertEqual(result["forecast"]["backtest_mape_pct"], Decimal("1.05"))
        predict_arima.assert_called_once()


if __name__ == "__main__":
    unittest.main()
