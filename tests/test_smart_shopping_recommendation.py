import unittest
from datetime import date, datetime, timedelta
from decimal import Decimal

from services.smart_shopping_recommendation import build_recommendation


class SmartShoppingRecommendationTests(unittest.TestCase):
    as_of = date(2026, 12, 10)

    def _history(self, prices=(100, 100, 100, 100, 100)):
        offsets = (20, 15, 10, 5, 0)
        observations = [
            {
                "price": Decimal(str(price)),
                "recorded_at": datetime.combine(
                    self.as_of - timedelta(days=offset), datetime.min.time()
                ),
                "tracking_source": "automatic",
            }
            for price, offset in zip(prices, offsets)
        ]
        return {
            "observation_count": len(observations),
            "observations": observations,
            "average_price": sum(
                (item["price"] for item in observations), Decimal("0")
            ) / len(observations),
            "data_quality": {
                "invalid_observation_count": 0,
                "missing_timestamp_count": 0,
            },
        }

    def _forecast(self, horizon, predicted, lower, upper, *, origin=None):
        origin = origin or self.as_of
        return {
            "available": True,
            "forecast": {
                "horizon_days": horizon,
                "forecast_origin_date": origin,
                "prediction_date": origin + timedelta(days=horizon),
                "created_at": datetime.combine(origin, datetime.min.time()),
                "predicted_price": Decimal(str(predicted)),
                "lower_bound": Decimal(str(lower)),
                "upper_bound": Decimal(str(upper)),
            },
        }

    def _recommend(
        self, *, current=100, history=None, forecasts=None, updated=None,
        market_outlook=None,
    ):
        return build_recommendation(
            current,
            updated or datetime.combine(self.as_of, datetime.min.time()),
            history if history is not None else self._history(),
            forecasts or {},
            as_of=self.as_of,
            market_outlook=market_outlook,
        )

    def test_buy_now_uses_a_clear_forecast_increase(self):
        result = self._recommend(
            forecasts={7: self._forecast(7, 110, 106, 115)}
        )
        self.assertEqual(result["label"], "BUY NOW")
        self.assertEqual(result["difference_amount"], Decimal("10"))
        self.assertIn("may avoid a potential increase", result["reason"])

    def test_wait_shows_supported_savings_from_a_clear_decrease(self):
        result = self._recommend(
            forecasts={30: self._forecast(30, 90, 85, 94)}
        )
        self.assertEqual(result["label"], "WAIT")
        self.assertEqual(result["difference_amount"], Decimal("10"))
        self.assertEqual(result["predicted_30_day"], Decimal("90"))

    def test_good_deal_requires_a_reliable_historical_average(self):
        result = self._recommend(history=self._history((120, 120, 120, 120, 120)))
        self.assertEqual(result["label"], "GOOD DEAL")
        self.assertEqual(result["historical_average"], Decimal("120"))
        self.assertEqual(result["difference_amount"], Decimal("20"))

    def test_insufficient_data_is_used_when_evidence_is_inconclusive(self):
        result = self._recommend()
        self.assertEqual(result["label"], "INSUFFICIENT DATA")
        self.assertIsNone(result["difference_amount"])

    def test_missing_forecast_does_not_create_a_wait_or_buy_recommendation(self):
        result = self._recommend(history=self._history((105, 105, 105, 105, 105)))
        self.assertEqual(result["label"], "INSUFFICIENT DATA")
        self.assertIsNone(result["predicted_7_day"])
        self.assertIsNone(result["predicted_30_day"])

    def test_stale_forecast_is_ignored(self):
        stale_origin = self.as_of - timedelta(days=3)
        result = self._recommend(
            forecasts={7: self._forecast(7, 110, 106, 115, origin=stale_origin)}
        )
        self.assertEqual(result["label"], "INSUFFICIENT DATA")
        self.assertIsNone(result["predicted_7_day"])

    def test_missing_historical_data_cannot_support_good_deal(self):
        result = self._recommend(
            history={"observation_count": 0, "observations": [], "average_price": None},
            forecasts={7: self._forecast(7, 110, 106, 115)},
        )
        self.assertEqual(result["label"], "INSUFFICIENT DATA")
        self.assertIsNone(result["predicted_7_day"])

    def test_invalid_prices_and_stale_current_price_are_rejected(self):
        invalid = self._recommend(current="NaN")
        self.assertEqual(invalid["label"], "INSUFFICIENT DATA")
        invalid_history = self._history((120, 120, 120, 120, 120))
        invalid_history["observations"][0]["price"] = Decimal("NaN")
        self.assertEqual(
            self._recommend(history=invalid_history)["label"],
            "INSUFFICIENT DATA",
        )
        malformed_forecast = self._recommend(
            forecasts={7: self._forecast(7, -1, 106, 115)}
        )
        self.assertEqual(malformed_forecast["label"], "INSUFFICIENT DATA")
        stale_current = self._recommend(
            updated=datetime.combine(self.as_of - timedelta(days=3), datetime.min.time()),
            forecasts={7: self._forecast(7, 110, 106, 115)},
        )
        self.assertEqual(stale_current["label"], "INSUFFICIENT DATA")

    def test_conflicting_horizons_do_not_produce_a_recommendation(self):
        result = self._recommend(forecasts={
            7: self._forecast(7, 110, 106, 115),
            30: self._forecast(30, 90, 85, 94),
        })
        self.assertEqual(result["label"], "INSUFFICIENT DATA")
        self.assertIsNone(result["difference_amount"])
        self.assertIn("materially different directions", result["reason"])

    def test_weak_market_probability_does_not_change_saved_forecast_recommendation(self):
        result = self._recommend(
            forecasts={7: self._forecast(7, 110, 106, 115)},
            market_outlook={"horizons": {7: {
                "available": True,
                "confidence": "low",
                "probabilities": {"decrease": 80, "increase": 10, "stable": 10},
            }}},
        )
        self.assertEqual(result["label"], "BUY NOW")

    def test_strong_conflicting_market_probability_blocks_buy_or_wait(self):
        result = self._recommend(
            forecasts={7: self._forecast(7, 110, 106, 115)},
            market_outlook={"horizons": {7: {
                "available": True,
                "confidence": "high",
                "probabilities": {"decrease": 80, "increase": 10, "stable": 10},
            }}},
        )
        self.assertEqual(result["label"], "INSUFFICIENT DATA")
        self.assertIn("point in opposite directions", result["reason"])

    def test_market_probability_alone_does_not_create_a_buy_or_wait_recommendation(self):
        result = self._recommend(
            market_outlook={"horizons": {7: {
                "available": True,
                "confidence": "high",
                "probabilities": {"decrease": 10, "increase": 80, "stable": 10},
            }}},
        )
        self.assertEqual(result["label"], "INSUFFICIENT DATA")

    def test_neutral_valid_forecast_returns_monitor_price_with_evidence(self):
        result = self._recommend(
            forecasts={7: self._forecast(7, 102, 99, 104)}
        )
        self.assertEqual(result["label"], "MONITOR PRICE")
        self.assertEqual(result["tone"], "info")
        self.assertTrue(result["evidence"])
        self.assertIn("within 5%", result["reason"])

    def test_elevated_volatility_without_forecast_returns_monitor_price(self):
        history = self._history((100, 115, 90, 120, 95))
        history["price_volatility_percentage"] = Decimal("12.50")
        result = self._recommend(current=104, history=history)
        self.assertEqual(result["label"], "MONITOR PRICE")
        self.assertIn("volatility", result["reason"].lower())

    def test_unusually_high_verified_discount_supports_good_deal(self):
        history = self._history((105, 105, 105, 105, 105))
        history["discount_summary"] = {
            "verified_discount_count": 5,
            "current_discount_percentage": Decimal("35.00"),
            "average_discount_percentage": Decimal("12.00"),
            "is_unusually_high": True,
        }
        result = self._recommend(current=100, history=history)
        self.assertEqual(result["label"], "GOOD DEAL")
        self.assertIn("unusually high", result["reason"].lower())

    def test_unreliable_forecast_worse_than_baseline_is_ignored(self):
        unreliable = self._forecast(7, 115, 110, 120)
        unreliable["forecast"]["backtest_mae"] = Decimal("12.00")
        unreliable["forecast"]["baseline_mae"] = Decimal("8.00")
        result = self._recommend(forecasts={7: unreliable})
        self.assertEqual(result["label"], "INSUFFICIENT DATA")
        self.assertIsNone(result["predicted_7_day"])


if __name__ == "__main__":
    unittest.main()
