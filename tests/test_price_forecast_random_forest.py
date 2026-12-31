"""Tests for the isolated retailer-series Random Forest predictor."""

import unittest
from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import patch

from services import price_forecast_random_forest as random_forest


def observations(count, *, start=date(2026, 1, 1), price_fn=None):
    return [
        {
            "date": start + timedelta(days=index),
            "price": Decimal(str(price_fn(index) if price_fn else 100 + index)),
        }
        for index in range(count)
    ]


class RandomForestFeatureTests(unittest.TestCase):
    def test_features_are_aligned_and_ignore_rows_after_the_requested_origin(self):
        rows = observations(25)
        features = random_forest.build_features(rows, 19)
        by_name = dict(zip(random_forest.FEATURE_NAMES, features))
        extended = rows + observations(3, start=rows[-1]["date"] + timedelta(days=1))

        self.assertEqual(
            features, random_forest.build_features(extended, 19)
        )
        self.assertEqual(by_name["price_lag_0"], 119.0)
        self.assertEqual(by_name["price_lag_1"], 118.0)
        self.assertEqual(by_name["price_lag_2"], 117.0)
        self.assertEqual(by_name["price_lag_14"], 105.0)
        self.assertEqual(by_name["price_change_1"], 1.0)
        self.assertAlmostEqual(by_name["relative_change_1"], 1 / 118)
        self.assertEqual(by_name["rolling_mean_3"], 118.0)

    def test_supervised_targets_are_directly_aligned_to_all_horizons(self):
        seven_day_rows = observations(60)
        seven_features, seven_targets = random_forest.build_supervised_examples(
            seven_day_rows, 7
        )
        fifteen_day_rows = observations(75)
        fifteen_features, fifteen_targets = random_forest.build_supervised_examples(
            fifteen_day_rows, 15
        )
        thirty_day_rows = observations(90)
        thirty_features, thirty_targets = random_forest.build_supervised_examples(
            thirty_day_rows, 30
        )

        first_seven_features = dict(zip(
            random_forest.FEATURE_NAMES, seven_features[0]
        ))
        first_fifteen_features = dict(zip(
            random_forest.FEATURE_NAMES, fifteen_features[0]
        ))
        first_thirty_features = dict(zip(
            random_forest.FEATURE_NAMES, thirty_features[0]
        ))
        self.assertEqual(first_seven_features["price_lag_0"], 114.0)
        self.assertEqual(first_seven_features["price_lag_1"], 113.0)
        self.assertEqual(first_seven_features["price_lag_14"], 100.0)
        self.assertEqual(seven_targets[0], Decimal("121"))
        self.assertEqual(first_fifteen_features["price_lag_0"], 114.0)
        self.assertEqual(first_fifteen_features["price_lag_1"], 113.0)
        self.assertEqual(first_fifteen_features["price_lag_14"], 100.0)
        self.assertEqual(fifteen_targets[0], Decimal("129"))
        self.assertEqual(first_thirty_features["price_lag_0"], 114.0)
        self.assertEqual(first_thirty_features["price_lag_1"], 113.0)
        self.assertEqual(thirty_targets[0], Decimal("144"))
        self.assertEqual(
            random_forest.minimum_training_observations(7), 42
        )
        self.assertEqual(
            random_forest.minimum_training_observations(15), 50
        )
        self.assertEqual(
            random_forest.minimum_training_observations(30), 65
        )

    def test_training_examples_never_label_beyond_the_supplied_history(self):
        rows = observations(80)
        cutoff = 52
        prefix = rows[:cutoff + 1]

        _, prefix_targets = random_forest.build_supervised_examples(
            prefix, 7
        )

        self.assertEqual(len(prefix_targets), 33)
        self.assertTrue(all(
            target <= Decimal(str(100 + cutoff))
            for target in prefix_targets
        ))

    def test_insufficient_supervised_examples_are_explicitly_ineligible(self):
        with self.assertRaisesRegex(
            random_forest.RandomForestIneligibleError,
            "supervised examples",
        ):
            random_forest.predict_price(observations(35), 7)

        with self.assertRaisesRegex(
            random_forest.RandomForestIneligibleError,
            "supervised examples",
        ):
            random_forest.predict_price(observations(60), 30)

    # 15-day horizon tests
    def test_fifteen_day_horizon_is_supported(self):
        result = random_forest.predict_price(observations(100), 15)
        self.assertIsInstance(result, Decimal)
        self.assertGreater(result, 0)
        self.assertLessEqual(result, Decimal("99999999.99"))
        self.assertEqual(result.quantize(Decimal("0.01")), result)

    def test_fifteen_day_requires_minimum_observations(self):
        # minimum_training_observations(15) = 15 + 15 + 20 = 50
        with self.assertRaisesRegex(
            random_forest.RandomForestIneligibleError,
            "supervised examples",
        ):
            random_forest.predict_price(observations(45), 15)

    def test_seven_day_horizon_remains_supported(self):
        result = random_forest.predict_price(observations(80), 7)
        self.assertIsInstance(result, Decimal)
        self.assertGreater(result, 0)
        self.assertEqual(result.quantize(Decimal("0.01")), result)

    def test_thirty_day_horizon_remains_supported(self):
        result = random_forest.predict_price(observations(100), 30)
        self.assertIsInstance(result, Decimal)
        self.assertGreater(result, 0)
        self.assertEqual(result.quantize(Decimal("0.01")), result)

    def test_unsupported_horizons_are_rejected(self):
        rows = observations(100)
        with self.assertRaises(ValueError):
            random_forest.predict_price(rows, 1)
        with self.assertRaises(ValueError):
            random_forest.predict_price(rows, 14)
        with self.assertRaises(ValueError):
            random_forest.predict_price(rows, 60)

    def test_handles_missing_or_invalid_data_safely(self):
        # NaN price
        rows = observations(50)
        rows[5]["price"] = Decimal("NaN")
        with self.assertRaises(random_forest.RandomForestIneligibleError):
            random_forest.predict_price(rows, 15)

        # Negative price
        rows = observations(50)
        rows[5]["price"] = Decimal("-10")
        with self.assertRaises(random_forest.RandomForestIneligibleError):
            random_forest.predict_price(rows, 15)

        # Duplicate dates
        rows = observations(50)
        rows[5]["date"] = rows[4]["date"]
        with self.assertRaises(random_forest.RandomForestIneligibleError):
            random_forest.predict_price(rows, 15)

        # Unsorted dates
        rows = observations(50)
        rows[5]["date"] = rows[4]["date"] - timedelta(days=1)
        with self.assertRaises(random_forest.RandomForestIneligibleError):
            random_forest.predict_price(rows, 15)

    def test_fifteen_day_forecast_output_structure(self):
        result = random_forest.predict_price(observations(100), 15)
        # Verify Decimal with 2 decimal places (quantized to cents)
        self.assertEqual(result.as_tuple().exponent, -2)
        self.assertTrue(result.is_finite())
        self.assertGreater(result, Decimal("0"))


class RandomForestPredictionTests(unittest.TestCase):
    def test_predictions_are_deterministic_for_fixed_input_and_seed(self):
        rows = observations(
            80,
            price_fn=lambda index: 100 + index % 9 + index // 8,
        )

        first = random_forest.predict_price(rows, 7)
        second = random_forest.predict_price(rows, 7)

        self.assertEqual(first, second)
        self.assertIsInstance(first, Decimal)
        self.assertGreater(first, 0)
        self.assertEqual(first.quantize(Decimal("0.01")), first)

    def test_direct_thirty_day_prediction_is_supported(self):
        result = random_forest.predict_price(observations(100), 30)

        self.assertIsInstance(result, Decimal)
        self.assertGreater(result, 0)
        self.assertLessEqual(result, Decimal("99999999.99"))

    def test_direct_fifteen_day_prediction_is_supported(self):
        result = random_forest.predict_price(observations(100), 15)

        self.assertIsInstance(result, Decimal)
        self.assertGreater(result, 0)
        self.assertLessEqual(result, Decimal("99999999.99"))

    def test_nonpersistable_predictions_are_rejected(self):
        rows = observations(80)
        invalid_predictions = (
            Decimal("NaN"),
            Decimal("Infinity"),
            Decimal("0"),
            Decimal("-1"),
            Decimal("100000000"),
        )

        for invalid in invalid_predictions:
            with self.subTest(prediction=invalid):
                with patch.object(
                    random_forest, "RandomForestRegressor"
                ) as estimator:
                    estimator.return_value.predict.return_value = [invalid]
                    with self.assertRaises(
                        random_forest.RandomForestIneligibleError
                    ):
                        random_forest.predict_price(rows, 7)

    def test_unexpected_estimator_errors_are_not_hidden(self):
        with patch.object(
            random_forest, "RandomForestRegressor"
        ) as estimator:
            estimator.return_value.fit.side_effect = RuntimeError("fit failed")

            with self.assertRaisesRegex(RuntimeError, "fit failed"):
                random_forest.predict_price(observations(80), 7)


if __name__ == "__main__":
    unittest.main()
