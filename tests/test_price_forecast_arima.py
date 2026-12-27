import unittest
from datetime import date, timedelta
from decimal import Decimal

from services import price_forecast_arima as arima


def _series(prices, start=date(2026, 1, 1)):
    return [
        {"date": start + timedelta(days=idx), "price": Decimal(str(price))}
        for idx, price in enumerate(prices)
    ]


class ARIMAForecastTests(unittest.TestCase):
    def test_requires_minimum_observations_and_rejects_flat_series(self):
        with self.assertRaises(arima.ARIMAIneligibleError):
            arima.predict_price(_series([100 + i for i in range(10)]), 7)

        with self.assertRaises(arima.ARIMAIneligibleError):
            arima.predict_price(_series([100] * 30), 7)

    def test_forecasts_stationary_trending_series_without_non_finite_values(self):
        # Damped AR(1) first-differenced downward price series (stationary |phi| < 0.95)
        prices = [1000.0]
        diff = -4.0
        for idx in range(34):
            diff = -1.5 + 0.4 * diff + ((idx % 5) - 2) * 0.6
            prices.append(round(prices[-1] + diff, 2))
        prediction = arima.predict_price(_series(prices), 7)
        self.assertIsInstance(prediction, Decimal)
        self.assertGreater(prediction, Decimal("0"))
        self.assertLess(prediction, Decimal("1000"))

    def test_rejects_perfect_alternating_non_stationary_series(self):
        prices = [1000 - i * 2 + (3 if i % 2 == 0 else -3) for i in range(35)]
        with self.assertRaises(arima.ARIMAIneligibleError):
            arima.predict_price(_series(prices), 7)

    def test_rejects_invalid_horizon_and_unsorted_dates(self):
        rows = _series([100 + i for i in range(30)])
        with self.assertRaises(ValueError):
            arima.predict_price(rows, 14)

        unsorted = list(reversed(rows))
        with self.assertRaises(arima.ARIMAIneligibleError):
            arima.predict_price(unsorted, 7)

    # 15-day horizon tests
    def test_15_day_horizon_is_supported(self):
        # Valid stationary series with sufficient observations for 15-day (35 minimum)
        prices = [1000.0]
        diff = -4.0
        for idx in range(39):  # 40 observations >= 35 minimum
            diff = -1.5 + 0.4 * diff + ((idx % 5) - 2) * 0.6
            prices.append(round(prices[-1] + diff, 2))
        prediction = arima.predict_price(_series(prices), 15)
        self.assertIsInstance(prediction, Decimal)
        self.assertGreater(prediction, Decimal("0"))
        self.assertTrue(prediction.is_finite())

    def test_15_day_requires_minimum_observations(self):
        # 34 observations is below the 35 minimum for 15-day
        prices = [1000.0]
        diff = -4.0
        for idx in range(33):  # 34 observations < 35 minimum
            diff = -1.5 + 0.4 * diff + ((idx % 5) - 2) * 0.6
            prices.append(round(prices[-1] + diff, 2))
        with self.assertRaises(arima.ARIMAIneligibleError):
            arima.predict_price(_series(prices), 15)

    def test_30_day_horizon_remains_supported(self):
        # Valid stationary series with sufficient observations for 30-day (45 minimum)
        prices = [1000.0]
        diff = -4.0
        for idx in range(49):  # 50 observations >= 45 minimum
            diff = -1.5 + 0.4 * diff + ((idx % 5) - 2) * 0.6
            prices.append(round(prices[-1] + diff, 2))
        prediction = arima.predict_price(_series(prices), 30)
        self.assertIsInstance(prediction, Decimal)
        self.assertGreater(prediction, Decimal("0"))
        self.assertTrue(prediction.is_finite())

    def test_7_day_horizon_remains_supported(self):
        # Valid stationary series with sufficient observations for 7-day (25 minimum)
        prices = [1000.0]
        diff = -4.0
        for idx in range(29):  # 30 observations >= 25 minimum
            diff = -1.5 + 0.4 * diff + ((idx % 5) - 2) * 0.6
            prices.append(round(prices[-1] + diff, 2))
        prediction = arima.predict_price(_series(prices), 7)
        self.assertIsInstance(prediction, Decimal)
        self.assertGreater(prediction, Decimal("0"))
        self.assertTrue(prediction.is_finite())

    def test_unsupported_horizons_are_rejected(self):
        rows = _series([100 + i for i in range(50)])
        with self.assertRaises(ValueError):
            arima.predict_price(rows, 1)
        with self.assertRaises(ValueError):
            arima.predict_price(rows, 14)
        with self.assertRaises(ValueError):
            arima.predict_price(rows, 60)

    def test_handles_missing_or_invalid_data_safely(self):
        # NaN price
        rows = _series([100 + i for i in range(35)])
        rows[5]["price"] = Decimal("NaN")
        with self.assertRaises(arima.ARIMAIneligibleError):
            arima.predict_price(rows, 15)

        # Negative price
        rows = _series([100 + i for i in range(35)])
        rows[5]["price"] = Decimal("-10")
        with self.assertRaises(arima.ARIMAIneligibleError):
            arima.predict_price(rows, 15)

        # Duplicate dates
        rows = _series([100 + i for i in range(35)])
        rows[5]["date"] = rows[4]["date"]
        with self.assertRaises(arima.ARIMAIneligibleError):
            arima.predict_price(rows, 15)

        # Unsorted dates
        rows = _series([100 + i for i in range(35)])
        rows[5]["date"] = rows[4]["date"] - timedelta(days=1)
        with self.assertRaises(arima.ARIMAIneligibleError):
            arima.predict_price(rows, 15)

    def test_15_day_forecast_output_structure(self):
        prices = [1000.0]
        diff = -4.0
        for idx in range(39):
            diff = -1.5 + 0.4 * diff + ((idx % 5) - 2) * 0.6
            prices.append(round(prices[-1] + diff, 2))
        prediction = arima.predict_price(_series(prices), 15)
        # Verify Decimal with 2 decimal places (quantized to cents)
        self.assertEqual(prediction.as_tuple().exponent, -2)
        self.assertTrue(prediction.is_finite())
        self.assertGreater(prediction, Decimal("0"))


if __name__ == "__main__":
    unittest.main()
