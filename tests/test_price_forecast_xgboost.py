"""Tests for the isolated retailer-series XGBoost predictor."""

import unittest
from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import patch

from services import price_forecast_xgboost as xgboost


def observations(count, *, price_fn=None):
    return [
        {
            "date": date(2026, 1, 1) + timedelta(days=index),
            "price": Decimal(str(price_fn(index) if price_fn else 100 + index)),
        }
        for index in range(count)
    ]


class XGBoostPredictionTests(unittest.TestCase):
    def test_insufficient_supervised_examples_are_explicitly_ineligible(self):
        with self.assertRaisesRegex(
            xgboost.XGBoostIneligibleError, "supervised examples"
        ):
            xgboost.predict_price(observations(35), 7)

    def test_direct_thirty_day_prediction_is_supported_and_persistable(self):
        prediction = xgboost.predict_price(observations(100), 30)

        self.assertIsInstance(prediction, Decimal)
        self.assertGreater(prediction, 0)
        self.assertLessEqual(prediction, Decimal("99999999.99"))
        self.assertEqual(prediction.quantize(Decimal("0.01")), prediction)

    def test_predictions_are_deterministic_for_fixed_input(self):
        rows = observations(
            80,
            price_fn=lambda index: 100 + index % 9 + index // 8,
        )

        first = xgboost.predict_price(rows, 7)
        second = xgboost.predict_price(rows, 7)

        self.assertEqual(first, second)

    def test_nonpersistable_predictions_are_rejected(self):
        rows = observations(80)
        for invalid in (
            Decimal("NaN"),
            Decimal("Infinity"),
            Decimal("0"),
            Decimal("-1"),
            Decimal("100000000"),
        ):
            with self.subTest(prediction=invalid):
                with patch.object(xgboost, "XGBRegressor") as estimator:
                    estimator.return_value.predict.return_value = [invalid]
                    with self.assertRaises(xgboost.XGBoostIneligibleError):
                        xgboost.predict_price(rows, 7)

    def test_unexpected_estimator_errors_are_not_hidden(self):
        with patch.object(xgboost, "XGBRegressor") as estimator:
            estimator.return_value.fit.side_effect = RuntimeError("fit failed")

            with self.assertRaisesRegex(RuntimeError, "fit failed"):
                xgboost.predict_price(observations(80), 7)


if __name__ == "__main__":
    unittest.main()
