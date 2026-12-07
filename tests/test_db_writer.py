"""tests/test_db_writer.py

Unit tests for services/db_writer.py

All tests use mocked database connections – no real MySQL credentials are
required.  Tests cover:

  1.  Valid data is prepared and committed correctly.
  2.  Dry-run mode prints output but does NOT open a DB connection.
  3.  An unknown store triggers LookupError and rollback.
  4.  A database error (e.g. connection failure) triggers rollback and
      re-raises the exception.
  5.  Duplicate product records reuse the existing product_id.
  6.  Duplicate price records trigger an UPDATE rather than a second INSERT.
  7.  Missing required fields in the input are rejected by the mapper (not
      the writer) – tested end-to-end through map_normalized_result.
  8.  Invalid prices are rejected by the mapper before the writer is called.
"""

import sys
import os
import unittest
from decimal import Decimal
from unittest.mock import MagicMock, patch, call

# ---------------------------------------------------------------------------
# Ensure the project root is on sys.path so imports work from any directory.
# ---------------------------------------------------------------------------
PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from services.db_mapper import MappedProduct, map_normalized_result
from services.db_writer import (
    write_product_price,
    _get_or_create_product,
    _get_store_id,
    _upsert_product_price,
    _insert_price_history,
    _dry_run_log,
)


# ---------------------------------------------------------------------------
# Shared helper – build a valid MappedProduct without hitting the mapper
# ---------------------------------------------------------------------------

def make_mapped_product(**overrides) -> MappedProduct:
    """Return a MappedProduct with sensible defaults, allowing field overrides."""
    defaults = dict(
        store_name="Amazon",
        product_name="Test Smartphone",
        brand="TestBrand",
        price=Decimal("12999.00"),
        product_url="https://www.amazon.in/dp/TESTB01",
        image_url="https://via.placeholder.com/150",
    )
    defaults.update(overrides)
    return MappedProduct(**defaults)


# ---------------------------------------------------------------------------
# Test: dry_run mode
# ---------------------------------------------------------------------------

class TestDryRunMode(unittest.TestCase):
    """write_product_price(dry_run=True) must NOT open a DB connection."""

    @patch("services.db_writer.get_db_connection")
    def test_dry_run_does_not_open_connection(self, mock_get_conn):
        mapped = make_mapped_product()
        result = write_product_price(mapped, dry_run=True)

        # get_db_connection must NEVER be called.
        mock_get_conn.assert_not_called()
        # Return value should be None in dry-run mode.
        self.assertIsNone(result)

    @patch("services.db_writer.get_db_connection")
    def test_dry_run_returns_none(self, mock_get_conn):
        mapped = make_mapped_product()
        self.assertIsNone(write_product_price(mapped, dry_run=True))

    def test_dry_run_log_prints_output(self):
        """_dry_run_log prints a plan without raising any exception."""
        mapped = make_mapped_product()
        # Should not raise – just print.
        try:
            _dry_run_log(mapped)
        except Exception as exc:
            self.fail(f"_dry_run_log raised an unexpected exception: {exc}")


# ---------------------------------------------------------------------------
# Test: successful write (new product, known store)
# ---------------------------------------------------------------------------

class TestSuccessfulWrite(unittest.TestCase):
    """Happy-path: new product, known store, no duplicate price row."""

    def _make_mock_connection(self, store_id=1, existing_price_row=None, existing_product_row=None):
        """Build a fully-mocked mysql connector connection."""
        mock_conn = MagicMock()
        mock_cursor = MagicMock()
        mock_conn.cursor.return_value = mock_cursor

        # cursor.fetchone() return values in call order:
        # 1st call → product lookup (None = new product)
        # 2nd call → store lookup
        # 3rd call → price row lookup
        mock_cursor.fetchone.side_effect = [
            existing_product_row,              # _get_or_create_product SELECT
            {"store_id": store_id},            # _get_store_id SELECT
            existing_price_row,                # _upsert_product_price SELECT
        ]
        # lastrowid for the new product INSERT
        mock_cursor.lastrowid = 42

        return mock_conn, mock_cursor

    @patch("services.db_writer.get_db_connection")
    def test_new_product_inserts_and_commits(self, mock_get_conn):
        mock_conn, mock_cursor = self._make_mock_connection()
        mock_get_conn.return_value = mock_conn

        mapped = make_mapped_product()
        product_id = write_product_price(mapped)

        # Should commit once.
        mock_conn.commit.assert_called_once()
        mock_conn.rollback.assert_not_called()

        # Returned product_id comes from cursor.lastrowid.
        self.assertEqual(product_id, 42)

    @patch("services.db_writer.get_db_connection")
    def test_connection_closed_on_success(self, mock_get_conn):
        mock_conn, mock_cursor = self._make_mock_connection()
        mock_get_conn.return_value = mock_conn

        write_product_price(make_mapped_product())

        mock_conn.close.assert_called_once()
        mock_cursor.close.assert_called_once()


# ---------------------------------------------------------------------------
# Test: duplicate product (product already exists in DB)
# ---------------------------------------------------------------------------

class TestDuplicateProduct(unittest.TestCase):
    """When the product already exists, its product_id is reused (no INSERT)."""

    @patch("services.db_writer.get_db_connection")
    def test_existing_product_reuses_product_id(self, mock_get_conn):
        mock_conn = MagicMock()
        mock_cursor = MagicMock()
        mock_conn.cursor.return_value = mock_cursor

        # Simulate: product already exists with product_id=7
        mock_cursor.fetchone.side_effect = [
            {"product_id": 7},          # product lookup → found
            {"store_id": 1},            # store lookup
            None,                       # price row lookup → new price
        ]

        mock_get_conn.return_value = mock_conn
        mapped = make_mapped_product()
        result = write_product_price(mapped)

        # The writer must NOT call INSERT on products.
        executed_sqls = [str(c[0][0]) for c in mock_cursor.execute.call_args_list]
        inserted_products = [s for s in executed_sqls if "INSERT INTO products" in s]
        self.assertEqual(len(inserted_products), 0,
                         "Should not INSERT a new product row when one already exists")

        # Return value must be the existing product_id.
        self.assertEqual(result, 7)


# ---------------------------------------------------------------------------
# Test: duplicate price row (price already exists → UPDATE not INSERT)
# ---------------------------------------------------------------------------

class TestDuplicatePriceRow(unittest.TestCase):
    """When a product_prices row already exists, it should be UPDATEd."""

    @patch("services.db_writer.get_db_connection")
    def test_existing_price_triggers_update(self, mock_get_conn):
        mock_conn = MagicMock()
        mock_cursor = MagicMock()
        mock_conn.cursor.return_value = mock_cursor

        mock_cursor.fetchone.side_effect = [
            None,                        # product lookup → new product
            {"store_id": 2},             # store lookup
            {"price_id": 55},            # price row → already exists
        ]
        mock_cursor.lastrowid = 10

        mock_get_conn.return_value = mock_conn
        mapped = make_mapped_product(store_name="Flipkart")
        write_product_price(mapped)

        # Check that UPDATE was called on product_prices (not INSERT).
        executed_sqls = [str(c[0][0]) for c in mock_cursor.execute.call_args_list]
        updates = [s for s in executed_sqls if "UPDATE product_prices" in s]
        inserts = [s for s in executed_sqls if "INSERT INTO product_prices" in s]
        self.assertGreater(len(updates), 0, "Expected UPDATE product_prices")
        self.assertEqual(len(inserts), 0, "Expected no INSERT into product_prices on duplicate")


# ---------------------------------------------------------------------------
# Test: unknown store triggers LookupError and rollback
# ---------------------------------------------------------------------------

class TestUnknownStore(unittest.TestCase):
    """An unrecognised store name should raise LookupError and rollback."""

    @patch("services.db_writer.get_db_connection")
    def test_unknown_store_raises_lookup_error(self, mock_get_conn):
        mock_conn = MagicMock()
        mock_cursor = MagicMock()
        mock_conn.cursor.return_value = mock_cursor

        mock_cursor.fetchone.side_effect = [
            None,   # product lookup → new product
            None,   # store lookup → NOT found
        ]
        mock_cursor.lastrowid = 1
        mock_get_conn.return_value = mock_conn

        # We bypass the mapper's retailer check by constructing MappedProduct
        # directly (the writer must also handle this gracefully).
        # However, the mapper would already reject unknown retailers.
        # Here we test the writer's _get_store_id independently.
        mapped = make_mapped_product()

        with self.assertRaises(LookupError) as ctx:
            write_product_price(mapped)

        self.assertIn("not found in the stores table", str(ctx.exception))

    @patch("services.db_writer.get_db_connection")
    def test_unknown_store_triggers_rollback(self, mock_get_conn):
        mock_conn = MagicMock()
        mock_cursor = MagicMock()
        mock_conn.cursor.return_value = mock_cursor

        mock_cursor.fetchone.side_effect = [
            None,   # product → new
            None,   # store → not found → LookupError
        ]
        mock_cursor.lastrowid = 1
        mock_get_conn.return_value = mock_conn

        with self.assertRaises(LookupError):
            write_product_price(make_mapped_product())

        mock_conn.rollback.assert_called_once()
        mock_conn.commit.assert_not_called()


# ---------------------------------------------------------------------------
# Test: database error triggers rollback
# ---------------------------------------------------------------------------

class TestDatabaseError(unittest.TestCase):
    """Any MySQL error during a write must trigger rollback and be re-raised."""

    @patch("services.db_writer.get_db_connection")
    def test_db_error_triggers_rollback_and_reraises(self, mock_get_conn):
        import mysql.connector

        mock_conn = MagicMock()
        mock_cursor = MagicMock()
        mock_conn.cursor.return_value = mock_cursor

        # Simulate a MySQL error when executing the product lookup.
        mock_cursor.execute.side_effect = mysql.connector.Error("Simulated DB error")
        mock_get_conn.return_value = mock_conn

        with self.assertRaises(Exception):
            write_product_price(make_mapped_product())

        mock_conn.rollback.assert_called_once()
        mock_conn.commit.assert_not_called()

    @patch("services.db_writer.get_db_connection")
    def test_connection_closed_even_on_error(self, mock_get_conn):
        import mysql.connector

        mock_conn = MagicMock()
        mock_cursor = MagicMock()
        mock_conn.cursor.return_value = mock_cursor
        mock_cursor.execute.side_effect = mysql.connector.Error("Error")
        mock_get_conn.return_value = mock_conn

        with self.assertRaises(Exception):
            write_product_price(make_mapped_product())

        mock_conn.close.assert_called_once()


# ---------------------------------------------------------------------------
# Test: mapper rejects invalid inputs before the writer is called
# ---------------------------------------------------------------------------

class TestMapperValidationBeforeWriter(unittest.TestCase):
    """
    These tests confirm that map_normalized_result() rejects bad data so it
    never reaches the writer.  They complement the mapper's own test suite.
    """

    def test_invalid_price_string_rejected_by_mapper(self):
        raw = {
            "product_name": "Test Phone",
            "brand": "TestBrand",
            "store_name": "Amazon",
            "price": "not-a-number",
            "product_url": None,
            "image_url": None,
        }
        with self.assertRaises(ValueError) as ctx:
            map_normalized_result(raw)
        self.assertIn("not a valid number", str(ctx.exception))

    def test_negative_price_rejected_by_mapper(self):
        raw = {
            "product_name": "Test Phone",
            "brand": "TestBrand",
            "store_name": "Flipkart",
            "price": -100,
        }
        with self.assertRaises(ValueError):
            map_normalized_result(raw)

    def test_missing_product_name_rejected_by_mapper(self):
        raw = {
            "product_name": "",
            "brand": "TestBrand",
            "store_name": "Croma",
            "price": 500.0,
        }
        with self.assertRaises(ValueError):
            map_normalized_result(raw)

    def test_missing_price_field_rejected_by_mapper(self):
        raw = {
            "product_name": "Test Phone",
            "brand": "TestBrand",
            "store_name": "Amazon",
            # 'price' key intentionally omitted
        }
        with self.assertRaises(ValueError):
            map_normalized_result(raw)

    def test_provider_name_rejected_by_mapper(self):
        raw = {
            "product_name": "Test Phone",
            "brand": "TestBrand",
            "store_name": "DataBlue",   # provider, not a retailer
            "price": 999.0,
        }
        with self.assertRaises(ValueError) as ctx:
            map_normalized_result(raw)
        self.assertIn("not a recognised retailer", str(ctx.exception))


# ---------------------------------------------------------------------------
# Test: internal helper _get_store_id
# ---------------------------------------------------------------------------

class TestGetStoreId(unittest.TestCase):
    def test_known_store_returns_id(self):
        mock_cursor = MagicMock()
        mock_cursor.fetchone.return_value = {"store_id": 3}
        result = _get_store_id(mock_cursor, "Croma")
        self.assertEqual(result, 3)

    def test_unknown_store_raises(self):
        mock_cursor = MagicMock()
        mock_cursor.fetchone.return_value = None
        with self.assertRaises(LookupError):
            _get_store_id(mock_cursor, "UnknownStore")


# ---------------------------------------------------------------------------
# Test: price_history is always appended
# ---------------------------------------------------------------------------

class TestPriceHistoryAlwaysInserted(unittest.TestCase):
    @patch("services.db_writer.get_db_connection")
    def test_price_history_insert_called(self, mock_get_conn):
        mock_conn = MagicMock()
        mock_cursor = MagicMock()
        mock_conn.cursor.return_value = mock_cursor

        mock_cursor.fetchone.side_effect = [
            None,               # product → new
            {"store_id": 1},    # store found
            None,               # price row → new
        ]
        mock_cursor.lastrowid = 20
        mock_get_conn.return_value = mock_conn

        write_product_price(make_mapped_product())

        # Check that price_history INSERT was executed.
        executed_sqls = [str(c[0][0]) for c in mock_cursor.execute.call_args_list]
        history_inserts = [s for s in executed_sqls if "INSERT INTO price_history" in s]
        self.assertGreater(len(history_inserts), 0,
                           "price_history INSERT should always be called")


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    unittest.main(verbosity=2)
