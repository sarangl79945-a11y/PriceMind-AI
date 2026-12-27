import unittest
from decimal import Decimal
from unittest.mock import Mock

from services.price_history_collector import (
    PriceHistoryCollector,
    _matches_product,
    _select_candidate,
    _valid_original_price,
)


class _FakeCursor:
    def __init__(self, associations, already_recorded=False):
        self.associations = associations
        self.already_recorded = already_recorded
        self.current = None
        self.rowcount = 0
        self.statements = []

    def execute(self, sql, params=None):
        self.statements.append((sql, params))
        self.rowcount = 0
        if "SELECT collection_run_id" in sql:
            self.current = {"collection_run_id": 42}
        elif "FROM products AS p" in sql:
            self.current = self.associations
        elif "SELECT history_id FROM price_history" in sql:
            self.current = {"history_id": 1} if self.already_recorded else None
        elif "INSERT INTO price_history" in sql:
            self.rowcount = 1
        else:
            self.current = None

    def fetchone(self):
        return self.current

    def fetchall(self):
        return self.current

    def close(self):
        pass


class _FakeConnection:
    def __init__(self, cursor):
        self.fake_cursor = cursor
        self.autocommit = None
        self.committed = False
        self.rolled_back = False
        self.closed = False

    def cursor(self, dictionary=False):
        return self.fake_cursor

    def commit(self):
        self.committed = True

    def rollback(self):
        self.rolled_back = True

    def close(self):
        self.closed = True


def _association(store_name="Amazon"):
    return {
        "product_id": 3,
        "product_name": "iPhone 15",
        "brand": "Apple",
        "category": "Smartphone",
        "store_id": 1,
        "store_name": store_name,
        "store_type": None,
        "price_data_source": "DataBlue",
        "product_url": None,
    }


def _candidate(
    title="Apple iPhone 15",
    price=699.50,
    store="Amazon",
    currency="INR",
    original_price=None,
):
    return {
        "product_name": title,
        "price": price,
        "store_name": store,
        "currency": currency,
        "original_price": original_price,
    }


class PriceHistoryCollectorTests(unittest.TestCase):
    def _collector(self, associations, results, already_recorded=False, search_error=None):
        cursor = _FakeCursor(associations, already_recorded)
        connection = _FakeConnection(cursor)
        provider = Mock()
        if search_error:
            provider.search_amazon.side_effect = search_error
        else:
            provider.search_amazon.return_value = results
        collector = PriceHistoryCollector(provider, lambda: connection)
        return collector, provider, connection, cursor

    def test_saves_valid_automatic_observation_and_completes_run(self):
        collector, provider, connection, cursor = self._collector(
            [_association()], [_candidate()]
        )
        result = collector.collect("2026-12-07")
        self.assertEqual(result, {"eligible": 1, "collected": 1, "skipped": 0, "errors": 0})
        provider.search_amazon.assert_called_once_with(
            "Apple iPhone 15", limit=10, raise_on_error=True
        )
        insert = next(sql for sql, _ in cursor.statements if "INSERT INTO price_history" in sql)
        self.assertIn("'automatic'", insert)
        self.assertTrue(connection.committed)
        self.assertTrue(connection.closed)

    def test_saves_valid_original_price_in_automatic_observation(self):
        collector, _, connection, cursor = self._collector(
            [_association()],
            [_candidate(original_price=79999.50)],
        )
        result = collector.collect("2026-12-07")
        insert = next(
            sql
            for sql, params in cursor.statements
            if "INSERT INTO price_history" in sql
        )
        insert_params = next(
            params
            for sql, params in cursor.statements
            if "INSERT INTO price_history" in sql
        )
        self.assertEqual(result["collected"], 1)
        self.assertIn("original_price", insert)
        self.assertEqual(insert_params[3], Decimal("79999.50"))
        self.assertTrue(connection.committed)

    def test_repeated_run_skips_existing_observation(self):
        collector, provider, _, cursor = self._collector(
            [_association()], [_candidate()], already_recorded=True
        )
        result = collector.collect("2026-12-07")
        self.assertEqual(result["collected"], 0)
        self.assertEqual(result["skipped"], 1)
        provider.search_amazon.assert_not_called()
        self.assertFalse(any("INSERT INTO price_history" in sql for sql, _ in cursor.statements))

    def test_unsupported_existing_retailer_is_skipped_without_provider_search(self):
        collector, provider, _, _ = self._collector(
            [_association("Croma")], [_candidate()]
        )
        result = collector.collect("daily")
        self.assertEqual(result["skipped"], 1)
        provider.search_amazon.assert_not_called()

    def test_provider_failure_is_logged_as_error_and_run_commits_partial_state(self):
        collector, _, connection, _ = self._collector(
            [_association()], [], search_error=RuntimeError("provider offline")
        )
        result = collector.collect("daily")
        self.assertEqual(result["errors"], 1)
        self.assertEqual(result["collected"], 0)
        self.assertTrue(connection.committed)

    def test_invalid_price_and_identity_are_rejected(self):
        candidate, reason = _select_candidate(
            [_candidate(price=0)], "iPhone 15", "Apple", "Amazon"
        )
        self.assertIsNone(candidate)
        self.assertEqual(reason, "no reliable matching provider result")
        candidate, _ = _select_candidate(
            [_candidate(currency="USD")], "iPhone 15", "Apple", "Amazon"
        )
        self.assertIsNone(candidate)
        candidate, _ = _select_candidate(
            [_candidate(title="Apple iPhone 15 Pro 128GB")],
            "iPhone 15", "Apple", "Amazon",
        )
        self.assertIsNone(candidate)

    def test_ambiguous_variants_are_rejected(self):
        candidate, reason = _select_candidate(
            [_candidate(), _candidate(title="Apple iPhone 15")],
            "iPhone 15", "Apple", "Amazon",
        )
        self.assertIsNone(candidate)
        self.assertEqual(reason, "multiple matching variants were returned")

    def test_variant_tokens_and_unrecorded_numbers_do_not_match(self):
        self.assertTrue(_matches_product("Apple MacBook Air M2", "MacBook Air M2", "Apple"))
        self.assertFalse(_matches_product("Apple MacBook Pro M2", "MacBook Air M2", "Apple"))
        self.assertFalse(_matches_product("Apple iPhone 15 128GB", "iPhone 15", "Apple"))

    def test_storage_unit_spacing_matches_without_merging_variants(self):
        self.assertTrue(
            _matches_product("Apple iPhone 15 128 GB", "iPhone 15 128GB", "Apple")
        )
        self.assertTrue(
            _matches_product("Apple iPhone 15 256GB", "iPhone 15 256 GB", "Apple")
        )
        self.assertFalse(
            _matches_product("Apple iPhone 15 256 GB", "iPhone 15 128GB", "Apple")
        )

    def test_bad_run_key_is_rejected_before_database_access(self):
        connection_factory = Mock()
        collector = PriceHistoryCollector(Mock(), connection_factory)
        with self.assertRaises(ValueError):
            collector.collect(" ")
        connection_factory.assert_not_called()

    def test_original_price_must_be_positive_and_strictly_higher(self):
        self.assertEqual(
            _valid_original_price(Decimal("69999.50"), "79999.50"),
            Decimal("79999.50"),
        )
        for invalid in (None, "NaN", "Infinity", 0, -1, 69999.50, 60000):
            with self.subTest(invalid=invalid):
                self.assertIsNone(
                    _valid_original_price(Decimal("69999.50"), invalid)
                )


if __name__ == "__main__":
    unittest.main()
