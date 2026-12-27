import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from services.price_history_fingerprint import (
    fingerprint_automatic_history,
)


def observation(**changes):
    row = {
        "history_id": 11,
        "product_id": 4,
        "store_id": 8,
        "price": Decimal("125.50"),
        "recorded_at": datetime(2026, 12, 1, 12, 30),
        "tracking_source": "automatic",
        "collection_run_id": 21,
    }
    row.update(changes)
    return row


def collection_run(**changes):
    run = {
        "collection_run_id": 21,
        "status": "completed",
        "completed_at": datetime(2026, 12, 1, 13, 0),
    }
    run.update(changes)
    return run


class PriceHistoryFingerprintTests(unittest.TestCase):
    def fingerprint(self, observations, runs=None, **kwargs):
        return fingerprint_automatic_history(observations, runs, **kwargs)

    def test_identical_input_produces_identical_fingerprints(self):
        rows = [observation()]
        runs = [collection_run()]
        self.assertEqual(self.fingerprint(rows, runs), self.fingerprint(rows, runs))

    def test_input_order_does_not_change_fingerprint(self):
        rows = [
            observation(history_id=11, price=Decimal("125.50")),
            observation(history_id=12, price=Decimal("126.00")),
        ]
        self.assertEqual(
            self.fingerprint(rows, [collection_run()]),
            self.fingerprint(list(reversed(rows)), [collection_run()]),
        )

    def test_inserting_automatic_observation_changes_fingerprint(self):
        one = [observation()]
        two = [*one, observation(history_id=12, price=Decimal("126.00"))]
        self.assertNotEqual(
            self.fingerprint(one, [collection_run()]),
            self.fingerprint(two, [collection_run()]),
        )

    def test_updating_price_changes_fingerprint(self):
        original = [observation(price=Decimal("125.50"))]
        updated = [observation(price=Decimal("125.51"))]
        runs = [collection_run()]
        self.assertNotEqual(
            self.fingerprint(original, runs),
            self.fingerprint(updated, runs),
        )

    def test_deleting_observation_changes_fingerprint(self):
        rows = [observation(), observation(history_id=12, price=Decimal("126.00"))]
        runs = [collection_run()]
        self.assertNotEqual(
            self.fingerprint(rows, runs),
            self.fingerprint(rows[:1], runs),
        )

    def test_same_day_duplicates_are_represented_independently(self):
        first = observation(history_id=11)
        duplicate = observation(history_id=12, price=Decimal("125.75"))
        runs = [collection_run()]
        digest = self.fingerprint([first, duplicate], runs)
        self.assertNotEqual(digest, self.fingerprint([first], runs))
        self.assertEqual(
            digest,
            self.fingerprint([duplicate, first], runs),
        )

    def test_invalid_automatic_rows_are_not_discarded(self):
        runs = [collection_run()]
        invalid_rows = [
            observation(price=Decimal("0")),
            observation(price=Decimal("-1")),
            observation(price=Decimal("NaN")),
            observation(price=Decimal("Infinity")),
            observation(price=Decimal("100000000.00")),
            observation(recorded_at="not-a-timestamp"),
            observation(collection_run_id=None),
            observation(price="unusable"),
            observation(collection_run_id=99),
        ]
        for row in invalid_rows:
            with self.subTest(row=row):
                self.assertNotEqual(
                    self.fingerprint([], runs),
                    self.fingerprint([row], runs),
                )

    def test_missing_required_observation_fields_raise_value_error(self):
        required_fields = (
            "history_id",
            "product_id",
            "store_id",
            "price",
            "recorded_at",
            "tracking_source",
            "collection_run_id",
        )
        for field in required_fields:
            row = observation()
            del row[field]
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, field):
                self.fingerprint([row])

    def test_missing_and_explicit_null_observation_values_are_distinct(self):
        missing_price = observation()
        del missing_price["price"]
        with self.assertRaisesRegex(ValueError, "price"):
            self.fingerprint([missing_price])

        explicit_null_price = observation(price=None)
        self.assertNotEqual(
            self.fingerprint([observation()]),
            self.fingerprint([explicit_null_price]),
        )

    def test_missing_or_null_tracking_source_is_not_silently_excluded(self):
        missing_source = observation()
        del missing_source["tracking_source"]
        with self.assertRaisesRegex(ValueError, "tracking_source"):
            self.fingerprint([missing_source])
        with self.assertRaisesRegex(ValueError, "tracking_source"):
            self.fingerprint([observation(tracking_source=None)])

    def test_malformed_collection_run_records_raise(self):
        with self.assertRaisesRegex(TypeError, "collection_runs"):
            self.fingerprint([observation()], {})
        malformed_runs = [
            ({}, ValueError),
            ({"collection_run_id": 21, "status": "completed"}, ValueError),
            (
                {
                    "collection_run_id": None,
                    "status": "completed",
                    "completed_at": None,
                },
                ValueError,
            ),
            (["not", "a", "mapping"], TypeError),
        ]
        for run, error_type in malformed_runs:
            with self.subTest(run=run), self.assertRaises(error_type):
                self.fingerprint([observation()], [run])

        with self.assertRaisesRegex(TypeError, "observations"):
            self.fingerprint({})

        with self.assertRaisesRegex(ValueError, "unique"):
            self.fingerprint(
                [observation()],
                [collection_run(), collection_run(collection_run_id="021")],
            )
        with self.assertRaisesRegex(TypeError, "Unsupported collection status"):
            self.fingerprint([], [collection_run(status=object())])

    def test_missing_run_metadata_is_distinct_from_valid_metadata(self):
        row = observation()
        self.assertNotEqual(
            self.fingerprint([row]),
            self.fingerprint([row], [collection_run()]),
        )
        self.assertNotEqual(
            self.fingerprint([row], [collection_run(collection_run_id=99)]),
            self.fingerprint([row], [collection_run()]),
        )

    def test_explicit_null_run_values_differ_from_missing_run_metadata(self):
        row = observation()
        null_run = collection_run(status=None, completed_at=None)
        self.assertNotEqual(
            self.fingerprint([row]),
            self.fingerprint([row], [null_run]),
        )

    def test_collection_run_id_changes_with_matching_metadata(self):
        first = observation(collection_run_id=21)
        second = observation(collection_run_id=22)
        runs = [collection_run(), collection_run(collection_run_id=22)]
        self.assertNotEqual(
            self.fingerprint([first], runs),
            self.fingerprint([second], runs),
        )

    def test_collection_run_status_changes_fingerprint(self):
        rows = [observation()]
        self.assertNotEqual(
            self.fingerprint(rows, [collection_run(status="partial")]),
            self.fingerprint(rows, [collection_run(status="completed")]),
        )

    def test_collection_run_completion_time_changes_fingerprint(self):
        rows = [observation()]
        self.assertNotEqual(
            self.fingerprint(
                rows, [collection_run(completed_at=datetime(2026, 12, 1, 13, 0))]
            ),
            self.fingerprint(
                rows, [collection_run(completed_at=datetime(2026, 12, 1, 13, 1))]
            ),
        )

    def test_manual_and_legacy_observations_do_not_affect_fingerprint(self):
        automatic = observation()
        baseline = self.fingerprint([automatic], [collection_run()])
        digest = self.fingerprint(
            [
                automatic,
                observation(history_id=12, tracking_source="manual"),
                observation(history_id=13, tracking_source="legacy"),
            ],
            [collection_run()],
        )
        self.assertEqual(digest, baseline)

    def test_null_values_are_explicit_and_deterministic(self):
        row = observation(
            history_id=None,
            product_id=None,
            store_id=None,
            price=None,
            recorded_at=None,
            collection_run_id=None,
        )
        first = self.fingerprint([row])
        self.assertEqual(first, self.fingerprint([row]))
        self.assertNotEqual(first, self.fingerprint([observation()]))

    def test_decimal_formatting_differences_are_canonicalized(self):
        runs = [collection_run()]
        self.assertEqual(
            self.fingerprint([observation(price=Decimal("12.30"))], runs),
            self.fingerprint([observation(price="12.3000")], runs),
        )
        self.assertEqual(
            self.fingerprint([observation(price=Decimal("-0.00"))], runs),
            self.fingerprint([observation(price=Decimal("0"))], runs),
        )

    def test_exact_decimal_values_are_preserved(self):
        first = Decimal("12345678901234567890.123456789")
        same_value = "12345678901234567890.1234567890"
        nearby_value = Decimal("12345678901234567890.123456788")
        self.assertEqual(
            self.fingerprint([observation(price=first)]),
            self.fingerprint([observation(price=same_value)]),
        )
        self.assertNotEqual(
            self.fingerprint([observation(price=first)]),
            self.fingerprint([observation(price=nearby_value)]),
        )

    def test_float_prices_are_rejected(self):
        with self.assertRaisesRegex(TypeError, "Float prices are unsupported"):
            self.fingerprint([observation(price=0.1)])

    def test_unsupported_value_types_raise_type_error(self):
        with self.assertRaisesRegex(TypeError, "Unsupported price"):
            self.fingerprint([observation(price=object())])
        with self.assertRaisesRegex(TypeError, "Unsupported timestamp"):
            self.fingerprint([observation(recorded_at=object())])
        with self.assertRaisesRegex(TypeError, "Unsupported collection status"):
            self.fingerprint(
                [observation()],
                [collection_run(status=object())],
            )
        with self.assertRaisesRegex(TypeError, "Float identifiers"):
            self.fingerprint([observation(history_id=11.0)])
        with self.assertRaisesRegex(TypeError, "Each observation must be a mapping"):
            self.fingerprint([object()])

    def test_equivalent_timezone_timestamps_are_normalized(self):
        utc_time = datetime(2026, 12, 1, 12, 30, tzinfo=timezone.utc)
        offset_time = utc_time.astimezone(timezone(timedelta(hours=5, minutes=30)))
        first = observation(recorded_at=utc_time)
        second = observation(recorded_at=offset_time)
        self.assertEqual(self.fingerprint([first]), self.fingerprint([second]))

    def test_naive_datetime_and_iso_timestamp_are_normalized_consistently(self):
        timestamp = datetime(2026, 12, 1, 12, 30)
        self.assertEqual(
            self.fingerprint([observation(recorded_at=timestamp)]),
            self.fingerprint([observation(recorded_at=timestamp.isoformat())]),
        )

    def test_different_fingerprint_versions_produce_different_digests(self):
        rows = [observation()]
        runs = [collection_run()]
        self.assertNotEqual(
            self.fingerprint(rows, runs, format_version=1),
            self.fingerprint(rows, runs, format_version=2),
        )

    def test_empty_automatic_history_has_stable_fingerprint(self):
        self.assertEqual(self.fingerprint([]), self.fingerprint([]))
        self.assertEqual(self.fingerprint([]), self.fingerprint([], []))

    def test_each_observation_field_is_fingerprinted(self):
        base = observation()
        runs = [collection_run()]
        base_digest = self.fingerprint([base], runs)
        changes = (
            {"history_id": 12},
            {"product_id": 5},
            {"store_id": 9},
            {"recorded_at": datetime(2026, 12, 1, 12, 31)},
            {"collection_run_id": 22},
            {"tracking_source": "manual"},
        )
        for change in changes:
            with self.subTest(change=change):
                self.assertNotEqual(
                    base_digest,
                    self.fingerprint([{**base, **change}], runs),
                )

    def test_invalid_timestamp_changes_fingerprint(self):
        self.assertNotEqual(
            self.fingerprint([observation(recorded_at="bad-time")]),
            self.fingerprint([observation(recorded_at="different-bad-time")]),
        )


if __name__ == "__main__":
    unittest.main()
