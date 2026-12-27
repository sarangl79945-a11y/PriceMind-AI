import contextlib
import io
import re
import unittest
from pathlib import Path
from unittest.mock import patch

import database
from migrate_store_metadata import apply_migration
from services.price_history_collector import _ELIGIBLE_SQL


PROJECT_ROOT = Path(__file__).resolve().parents[1]
MIGRATION_SQL_PATH = PROJECT_ROOT / "migrations" / "006_add_store_metadata.sql"
FORECAST_MIGRATION_SQL_PATH = PROJECT_ROOT / "migrations" / "005_extend_price_predictions.sql"


class _FakeStoreDatabase:
    def __init__(self, columns=None):
        self.columns = columns or {}
        self.store_rows = [
            {"store_id": 7, "store_name": "Amazon", "website_url": "https://amazon.in"}
        ]
        self.executed_statements = []
        self.commits = 0
        self.rollbacks = 0
        self.closed = False

    def connect(self):
        return _FakeStoreConnection(self)


class _FakeStoreConnection:
    def __init__(self, database):
        self.database = database
        self.cursor_instance = _FakeStoreCursor(database)

    def cursor(self, dictionary=False):
        return self.cursor_instance

    def commit(self):
        self.database.commits += 1

    def rollback(self):
        self.database.rollbacks += 1

    def close(self):
        self.database.closed = True


class _FakeStoreCursor:
    def __init__(self, database):
        self.database = database
        self.rows = []
        self.closed = False

    def execute(self, statement, parameters=None):
        sql = " ".join(statement.split())
        self.database.executed_statements.append((sql, parameters))

        if "information_schema.TABLES" in sql:
            self.rows = [{"TABLE_NAME": "stores"}]
        elif "information_schema.COLUMNS" in sql:
            self.rows = [
                {
                    "COLUMN_NAME": name,
                    "COLUMN_TYPE": column["column_type"],
                    "IS_NULLABLE": column["is_nullable"],
                    "COLUMN_DEFAULT": column["default"],
                }
                for name, column in self.database.columns.items()
            ]
        elif sql.startswith("ALTER TABLE `stores` "):
            names = re.findall(r"ADD COLUMN `([^`]+)`", sql)
            for name in names:
                if name in self.database.columns:
                    raise AssertionError(f"Attempted to add existing column {name}")
                spec = database.STORE_METADATA_COLUMNS[name]
                self.database.columns[name] = {
                    "column_type": spec["column_type"],
                    "is_nullable": spec["is_nullable"],
                    "default": spec["default"],
                }
                for row in self.database.store_rows:
                    row[name] = spec["default"]
        else:
            raise AssertionError(f"Unexpected SQL in migration test: {sql}")

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return list(self.rows)

    def close(self):
        self.closed = True


class _FakeCreateCursor:
    def __init__(self):
        self.statements = []
        self.closed = False

    def execute(self, statement):
        self.statements.append(statement)

    def close(self):
        self.closed = True


class _FakeCreateConnection:
    def __init__(self):
        self.test_cursor = _FakeCreateCursor()
        self.committed = False
        self.closed = False

    def cursor(self):
        return self.test_cursor

    def commit(self):
        self.committed = True

    def rollback(self):
        raise AssertionError("Unexpected rollback while creating the base schema")

    def close(self):
        self.closed = True


def _expected_existing_column(name):
    spec = database.STORE_METADATA_COLUMNS[name]
    return {
        "column_type": spec["column_type"],
        "is_nullable": spec["is_nullable"],
        "default": spec["default"],
    }


class StoreMetadataSchemaTests(unittest.TestCase):
    def test_fresh_base_schema_includes_all_metadata_columns(self):
        connection = _FakeCreateConnection()
        with patch.object(database, "get_db_connection", return_value=connection):
            with contextlib.redirect_stdout(io.StringIO()):
                database.create_tables()

        stores_sql = next(
            sql for sql in connection.test_cursor.statements
            if "CREATE TABLE IF NOT EXISTS stores" in sql
        )
        for name, spec in database.STORE_METADATA_COLUMNS.items():
            self.assertIn(f"{name} {spec['definition']}", stores_sql)
        self.assertTrue(connection.committed)
        self.assertTrue(connection.closed)

    def test_numbered_migration_matches_base_schema_without_extra_indexes(self):
        sql = MIGRATION_SQL_PATH.read_text(encoding="utf-8")
        for name, spec in database.STORE_METADATA_COLUMNS.items():
            self.assertIn(f"ADD COLUMN {name} {spec['definition']}", sql)
        self.assertNotRegex(sql, r"\b(?:ADD\s+)?(?:UNIQUE\s+)?KEY\b")

    def test_all_matching_existing_columns_are_left_unchanged(self):
        initial = {
            name: _expected_existing_column(name)
            for name in database.STORE_METADATA_COLUMNS
        }
        store = _FakeStoreDatabase(initial)
        store.store_rows[0].update(
            store_type="Marketplace",
            supported_categories="Electronics",
            price_data_source="DataBlue",
            last_price_update="2026-12-08 10:00:00",
            store_status="Active",
            data_availability="Available",
        )
        original_row = dict(store.store_rows[0])

        added = apply_migration(store.connect)

        self.assertEqual(added, ())
        self.assertFalse(any(sql.startswith("ALTER TABLE") for sql, _ in store.executed_statements))
        self.assertEqual(store.store_rows[0], original_row)
        self.assertEqual(store.commits, 0)
        self.assertTrue(store.closed)

    def test_partial_schema_adds_only_missing_columns_and_preserves_existing_values(self):
        initial = {
            "store_type": _expected_existing_column("store_type"),
            "price_data_source": _expected_existing_column("price_data_source"),
        }
        store = _FakeStoreDatabase(initial)
        store.store_rows[0].update(store_type="Retailer", price_data_source="DataBlue")
        original_id = store.store_rows[0]["store_id"]
        original_name = store.store_rows[0]["store_name"]
        expected_missing = tuple(
            name for name in database.STORE_METADATA_COLUMNS
            if name not in initial
        )

        added = apply_migration(store.connect)

        self.assertEqual(added, expected_missing)
        alter_statements = [
            sql for sql, _ in store.executed_statements
            if sql.startswith("ALTER TABLE")
        ]
        self.assertEqual(len(alter_statements), 1)
        self.assertNotIn("ADD COLUMN `store_type`", alter_statements[0])
        self.assertNotIn("ADD COLUMN `price_data_source`", alter_statements[0])
        self.assertEqual(store.store_rows[0]["store_type"], "Retailer")
        self.assertEqual(store.store_rows[0]["price_data_source"], "DataBlue")
        self.assertEqual(store.store_rows[0]["store_id"], original_id)
        self.assertEqual(store.store_rows[0]["store_name"], original_name)
        self.assertEqual(store.store_rows[0]["store_status"], "Planned")
        self.assertEqual(store.store_rows[0]["data_availability"], "Unavailable")
        self.assertEqual(store.commits, 1)

    def test_fresh_existing_table_gets_all_columns_and_preserves_store_record(self):
        store = _FakeStoreDatabase()
        original_row = dict(store.store_rows[0])

        added = apply_migration(store.connect)

        self.assertEqual(added, tuple(database.STORE_METADATA_COLUMNS))
        self.assertEqual(set(store.columns), set(database.STORE_METADATA_COLUMNS))
        self.assertEqual(
            {key: value for key, value in store.store_rows[0].items() if key in original_row},
            original_row,
        )
        self.assertTrue(all(store.store_rows[0][name] is None for name in (
            "store_type", "supported_categories", "price_data_source", "last_price_update"
        )))
        self.assertEqual(store.store_rows[0]["store_status"], "Planned")
        self.assertEqual(store.store_rows[0]["data_availability"], "Unavailable")

    def test_conflicting_definition_fails_before_any_schema_or_record_change(self):
        store = _FakeStoreDatabase({
            "store_type": {
                "column_type": "varchar(40)",
                "is_nullable": "YES",
                "default": None,
            }
        })
        original_columns = dict(store.columns)
        original_rows = [dict(row) for row in store.store_rows]

        with self.assertRaisesRegex(RuntimeError, "definitions conflict"):
            apply_migration(store.connect)

        self.assertFalse(any(sql.startswith("ALTER TABLE") for sql, _ in store.executed_statements))
        self.assertEqual(store.columns, original_columns)
        self.assertEqual(store.store_rows, original_rows)
        self.assertEqual(store.commits, 0)
        self.assertEqual(store.rollbacks, 1)

    def test_collector_query_projects_both_required_store_metadata_fields(self):
        query = " ".join(_ELIGIBLE_SQL.split())
        self.assertIn("s.store_type", query)
        self.assertIn("s.price_data_source", query)

    def test_migration_005_matches_forecast_service_schema_expectations(self):
        sql = " ".join(FORECAST_MIGRATION_SQL_PATH.read_text(encoding="utf-8").split())
        expected_columns = (
            "store_id INT NULL",
            "horizon_days SMALLINT UNSIGNED NULL",
            "forecast_origin_date DATE NULL",
            "lower_bound DECIMAL(10, 2) NULL",
            "upper_bound DECIMAL(10, 2) NULL",
            "prediction_interval_level DECIMAL(5, 2) NULL",
            "training_observation_count INT UNSIGNED NULL",
            "backtest_mae DECIMAL(10, 2) NULL",
            "baseline_model_name VARCHAR(100) NULL",
            "baseline_mae DECIMAL(10, 2) NULL",
            "backtest_origin_count SMALLINT UNSIGNED NULL",
        )
        for column in expected_columns:
            self.assertIn(column, sql)
        self.assertIn("idx_price_predictions_product_store_date", sql)
        self.assertIn("uq_price_predictions_product_store_horizon_origin", sql)
        self.assertIn(
            "FOREIGN KEY (store_id) REFERENCES stores (store_id)",
            sql,
        )
        self.assertIn("CHECK (horizon_days IS NULL OR horizon_days IN (7, 30))", sql)
        self.assertIn(
            "CHECK (prediction_interval_level IS NULL OR (prediction_interval_level > 0 AND prediction_interval_level < 100))",
            sql,
        )
        self.assertIn("CHECK (lower_bound IS NULL OR upper_bound IS NULL OR lower_bound <= upper_bound)", sql)


if __name__ == "__main__":
    unittest.main()
