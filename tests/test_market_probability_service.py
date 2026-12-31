import unittest
from datetime import datetime, timedelta
from decimal import Decimal

from services.market_probability_service import build_market_probability_outlook


class MarketProbabilityServiceTests(unittest.TestCase):
    as_of = datetime(2026, 6, 30, 12)

    def _offer(self, store_id, price, *, product_id=7, updated=None):
        return {
            "product_id": product_id,
            "store_id": store_id,
            "store_name": f"Store {store_id}",
            "price": Decimal(str(price)),
            "last_updated": updated or self.as_of,
        }

    def _history(self, store_id, points, *, product_id=7):
        observations = [
            {
                "product_id": product_id,
                "store_id": store_id,
                "price": Decimal(str(price)),
                "recorded_at": self.as_of + timedelta(days=offset),
                "tracking_source": "automatic",
            }
            for offset, price in points
        ]
        return {
            "product_id": product_id,
            "store_id": store_id,
            "observations": observations,
        }

    def _outlook(self, offers, histories, *, product_id=7):
        return build_market_probability_outlook(
            product_id, offers, histories, as_of=self.as_of
        )

    def _two_point_history(
        self, store_id, direction, *, offsets=(-3, -1), current=100, product_id=7
    ):
        start = {"decrease": 110, "increase": 90, "stable": 100}[direction]
        return self._history(
            store_id,
            [(offsets[0], start), (offsets[1], current)],
            product_id=product_id,
        )

    def test_probabilities_are_integer_percentages_totaling_100_for_both_horizons(self):
        result = self._outlook(
            [self._offer(2, 100)],
            {2: self._two_point_history(2, "decrease")},
        )

        for horizon in (7, 30):
            outlook = result["horizons"][horizon]
            self.assertTrue(outlook["available"])
            self.assertEqual(sum(outlook["probabilities"].values()), 100)
            self.assertTrue(
                all(isinstance(value, int) for value in outlook["probabilities"].values())
            )
            self.assertIn("not guaranteed", result["disclaimer"].lower())
            self.assertIn("explanation", outlook)
            self.assertGreater(outlook["sample_size"], 0)
            self.assertIsNotNone(outlook["freshness_days"])
        self.assertEqual(result["data_summary"]["total_observation_count"], 2)
        self.assertTrue(result["data_summary"]["is_fresh"])

    def test_increasing_decreasing_and_stable_movements_change_the_directional_outlook(self):
        for direction in ("decrease", "increase", "stable"):
            with self.subTest(direction=direction):
                result = self._outlook(
                    [self._offer(2, 100)],
                    {2: self._two_point_history(2, direction)},
                )
                for horizon in (7, 30):
                    probabilities = result["horizons"][horizon]["probabilities"]
                    self.assertGreater(
                        probabilities[direction],
                        max(
                            value for category, value in probabilities.items()
                            if category != direction
                        ),
                    )

    def test_conflicting_retailer_movements_are_not_merged_and_reduce_confidence(self):
        result = self._outlook(
            [self._offer(2, 100), self._offer(3, 100)],
            {
                2: self._two_point_history(2, "decrease"),
                3: self._two_point_history(3, "increase"),
            },
        )

        for horizon in (7, 30):
            outlook = result["horizons"][horizon]
            self.assertEqual(outlook["retailer_movement_count"], 2)
            self.assertLess(outlook["agreement"], 0.55)
            self.assertEqual(outlook["confidence"], "low")
            self.assertLessEqual(
                abs(
                    outlook["probabilities"]["decrease"]
                    - outlook["probabilities"]["increase"]
                ),
                2,
            )

    def test_current_prices_without_movement_do_not_create_probabilities(self):
        result = self._outlook(
            [self._offer(2, 100), self._offer(3, 120)],
            {},
        )
        self.assertFalse(result["available"])
        for outlook in result["horizons"].values():
            self.assertFalse(outlook["available"])
            self.assertIsNone(outlook["probabilities"])
            self.assertIn("Current prices alone", outlook["reason"])

    def test_recent_history_without_a_current_listing_is_low_confidence(self):
        result = self._outlook(
            [],
            {2: self._two_point_history(2, "decrease")},
        )

        self.assertTrue(result["horizons"][7]["available"])
        self.assertEqual(result["horizons"][7]["confidence"], "low")
        self.assertEqual(result["horizons"][7]["retailer_count"], 0)

    def test_stale_current_prices_and_stale_observations_are_excluded(self):
        history = self._history(
            2,
            [(-33, 110), (-31, 100)],
        )
        result = self._outlook(
            [self._offer(2, 100, updated=self.as_of - timedelta(days=3))],
            {2: history},
        )

        self.assertFalse(result["available"])
        for outlook in result["horizons"].values():
            self.assertIsNone(outlook["probabilities"])

    def test_different_product_ids_are_not_treated_as_the_same_variant(self):
        result = self._outlook(
            [self._offer(2, 100, product_id=8)],
            {2: self._two_point_history(
                2, "decrease", current=100, product_id=8
            )},
        )
        self.assertFalse(result["available"])
        self.assertIsNone(result["horizons"][7]["probabilities"])

    def test_7_day_and_30_day_outlooks_use_their_own_time_windows(self):
        history = self._history(
            2,
            [(-30, 100), (-10, 120), (-3, 115), (-1, 100)],
        )
        result = self._outlook([self._offer(2, 100)], {2: history})

        self.assertGreater(
            result["horizons"][7]["probabilities"]["decrease"],
            result["horizons"][7]["probabilities"]["stable"],
        )
        self.assertGreater(
            result["horizons"][30]["probabilities"]["stable"],
            result["horizons"][30]["probabilities"]["decrease"],
        )

    def test_confidence_uses_retailer_sample_agreement_and_freshness(self):
        medium_offers = [self._offer(2, 100), self._offer(3, 102)]
        medium_histories = {
            2: self._two_point_history(2, "decrease"),
            3: self._two_point_history(3, "decrease"),
        }
        medium = self._outlook(medium_offers, medium_histories)

        high_offers = [self._offer(store_id, 100 + store_id) for store_id in range(2, 7)]
        high_histories = {
            store_id: self._two_point_history(
                store_id, "decrease", current=100 + store_id
            )
            for store_id in range(2, 7)
        }
        high = self._outlook(high_offers, high_histories)
        low = self._outlook(
            [self._offer(2, 100)],
            {2: self._two_point_history(2, "decrease")},
        )

        self.assertEqual(low["horizons"][7]["confidence"], "low")
        self.assertEqual(medium["horizons"][7]["confidence"], "medium")
        self.assertEqual(high["horizons"][7]["confidence"], "high")

    def test_chronological_backtest_calibrates_with_enough_real_labels(self):
        history_points = [
            (index - 999, 100)
            for index in range(1000)
        ]
        history = self._history(2, history_points)
        result = self._outlook(
            [self._offer(2, 100)],
            {2: history},
        )

        calibration = result["horizons"][30]["calibration"]
        self.assertGreaterEqual(calibration["sample_count"], 20)
        self.assertTrue(calibration["applied"])
        self.assertLess(
            calibration["backtest_brier_score"],
            calibration["uniform_brier_score"],
        )
        self.assertEqual(
            result["horizons"][30]["method"],
            "Chronologically backtested market-signal estimate",
        )

    def test_missing_prices_and_history_never_produce_a_fabricated_estimate(self):
        result = self._outlook(
            [{"product_id": 7, "store_id": 2, "price": None, "last_updated": self.as_of}],
            {2: {"product_id": 7, "store_id": 2, "observations": []}},
        )
        self.assertFalse(result["available"])
        self.assertEqual(result["horizons"][7]["retailer_movement_count"], 0)
        self.assertIsNone(result["horizons"][7]["probabilities"])

    def test_positive_negative_and_zero_momentum_are_calculated_from_observed_prices(self):
        for direction, start, latest, expected in (
            ("increase", 90, 110, 22.22),
            ("decrease", 110, 90, -18.18),
            ("stable", 100, 100, 0.0),
        ):
            with self.subTest(direction=direction):
                history = self._history(
                    2,
                    [(-8, start), (-1, latest)],
                )
                result = self._outlook([self._offer(2, latest)], {2: history})
                momentum = result["indicators"]["momentum"]["7_day"]["retailers"][2]
                self.assertTrue(momentum["available"])
                self.assertEqual(momentum["percentage"], expected)
                self.assertIsNotNone(momentum["from_timestamp"])
                self.assertIsNotNone(momentum["to_timestamp"])

    def test_momentum_returns_unavailable_for_each_missing_window_coverage(self):
        history = self._history(2, [(-20, 100), (-10, 110), (-1, 105)])
        result = self._outlook([self._offer(2, 105)], {2: history})
        for window in ("7_day", "14_day", "30_day"):
            momentum = result["indicators"]["momentum"][window]
            self.assertFalse(momentum["available"])
            for retailer in momentum["retailers"].values():
                if not retailer["available"]:
                    self.assertIsNone(retailer["percentage"])
                    self.assertIsNotNone(retailer["reason"])

    def test_missing_dates_and_irregular_observations_do_not_create_momentum(self):
        history = self._history(2, [(-25, 100), (-24, 101), (-3, 104)])
        history["observations"][1].pop("recorded_at")
        result = self._outlook([self._offer(2, 104)], {2: history})
        for window in ("7_day", "14_day", "30_day"):
            indicator = result["indicators"]["momentum"][window]["retailers"][2]
            self.assertFalse(indicator["available"])
            self.assertIsNone(indicator["percentage"])

    def test_low_and_high_volatility_are_descriptive_only_with_sufficient_history(self):
        low_history = self._history(
            2,
            [(-29, 100), (-24, 101), (-17, 99), (-10, 100), (-5, 101), (-1, 100)],
        )
        low = self._outlook([self._offer(2, 100)], {2: low_history})
        low_volatility = low["indicators"]["volatility"]["retailers"][2]
        self.assertTrue(low_volatility["available"])
        self.assertEqual(low_volatility["label"], "Low")
        self.assertGreaterEqual(low_volatility["observation_count"], 5)

        high_history = self._history(
            2,
            [(-29, 100), (-24, 130), (-17, 70), (-10, 120), (-5, 80), (-1, 150)],
        )
        high = self._outlook([self._offer(2, 150)], {2: high_history})
        high_volatility = high["indicators"]["volatility"]["retailers"][2]
        self.assertTrue(high_volatility["available"])
        self.assertEqual(high_volatility["label"], "High")

    def test_insufficient_history_has_no_volatility_label(self):
        history = self._history(2, [(-20, 100), (-10, 110), (-1, 90)])
        result = self._outlook([self._offer(2, 90)], {2: history})
        volatility = result["indicators"]["volatility"]["retailers"][2]
        self.assertFalse(volatility["available"])
        self.assertIsNone(volatility["absolute"])
        self.assertIsNone(volatility["relative_percentage"])
        self.assertIsNone(volatility["label"])

    def test_sudden_increase_and_decrease_are_detected_with_observed_metadata(self):
        increase_history = self._history(
            2,
            [(-30, 100), (-25, 100), (-20, 100), (-15, 100), (-10, 100), (-1, 150)],
        )
        increase = self._outlook([self._offer(2, 150)], {2: increase_history})
        increase_result = increase["indicators"]["sudden_movements"]["retailers"][2]
        self.assertTrue(increase_result["detected"])
        self.assertEqual(increase_result["direction"], "increase")
        self.assertEqual(increase_result["percentage"], 50.0)
        self.assertIsNotNone(increase_result["timestamp"])

        decrease_history = self._history(
            2,
            [(-30, 100), (-25, 100), (-20, 100), (-15, 100), (-10, 100), (-1, 50)],
        )
        decrease = self._outlook([self._offer(2, 50)], {2: decrease_history})
        decrease_result = decrease["indicators"]["sudden_movements"]["retailers"][2]
        self.assertTrue(decrease_result["detected"])
        self.assertEqual(decrease_result["direction"], "decrease")
        self.assertEqual(decrease_result["percentage"], -50.0)
        self.assertIsNotNone(decrease_result["timestamp"])

    def test_no_false_sudden_movement_with_insufficient_history(self):
        history = self._history(
            2,
            [(-5, 100), (-4, 100), (-3, 100), (-2, 100), (-1, 150)],
        )
        result = self._outlook([self._offer(2, 150)], {2: history})
        movement = result["indicators"]["sudden_movements"]["retailers"][2]
        self.assertFalse(movement["available"])
        self.assertFalse(movement["detected"])
        self.assertIsNone(movement["percentage"])

    def test_retailer_agreement_counts_only_available_retailer_directions(self):
        result = self._outlook(
            [self._offer(2, 100), self._offer(3, 100), self._offer(4, 100)],
            {
                2: self._two_point_history(2, "decrease"),
                3: self._two_point_history(3, "decrease"),
                4: self._two_point_history(4, "increase"),
            },
        )
        agreement = result["horizons"][7]["retailer_agreement"]
        self.assertTrue(agreement["available"])
        self.assertEqual(agreement["available_retailer_count"], 3)
        self.assertEqual(agreement["agreeing_retailers"], 2)
        self.assertEqual(agreement["disagreeing_retailers"], 1)
        self.assertEqual(agreement["dominant_direction"], "decrease")
        self.assertEqual(agreement["directions"][2], "decrease")

    def test_retailer_disagreement_is_explicit_and_missing_retailers_are_not_counted(self):
        result = self._outlook(
            [self._offer(2, 100), self._offer(3, 100), self._offer(4, 100)],
            {
                2: self._two_point_history(2, "decrease"),
                3: self._two_point_history(3, "increase"),
            },
        )
        agreement = result["horizons"][7]["retailer_agreement"]
        self.assertTrue(agreement["available"])
        self.assertEqual(agreement["available_retailer_count"], 2)
        self.assertEqual(agreement["agreeing_retailers"], 1)
        self.assertEqual(agreement["disagreeing_retailers"], 1)
        self.assertEqual(agreement["missing_retailer_count"], 1)

    def test_missing_retailer_observations_do_not_create_agreement(self):
        result = self._outlook(
            [self._offer(2, 100)],
            {},
        )
        agreement = result["horizons"][7]["retailer_agreement"]
        self.assertFalse(agreement["available"])
        self.assertEqual(agreement["available_retailer_count"], 0)
        self.assertEqual(agreement["missing_retailer_count"], 1)

    def test_backward_compatible_response_adds_indicators_without_removing_existing_keys(self):
        result = self._outlook(
            [self._offer(2, 100)],
            {2: self._two_point_history(2, "decrease")},
        )
        self.assertEqual(set(("product_id", "horizons", "available", "indicators")) & set(result), {
            "product_id", "horizons", "available", "indicators",
        })
        for horizon in (7, 30):
            outlook = result["horizons"][horizon]
            for key in (
                "available",
                "probabilities",
                "confidence",
                "confidence_label",
                "confidence_reason",
                "factors",
                "last_updated",
                "method",
                "retailer_movement_count",
                "retailer_count",
                "agreement",
                "price_dispersion_pct",
                "calibration",
                "reason",
            ):
                self.assertIn(key, outlook)
            self.assertIn("retailer_agreement", outlook)


if __name__ == "__main__":
    unittest.main()
