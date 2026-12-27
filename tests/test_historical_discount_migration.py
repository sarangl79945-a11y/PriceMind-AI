import unittest
from pathlib import Path
from unittest.mock import patch

import database


PROJECT_ROOT = Path(__file__).resolve().parents[1]
MIGRATION_SQL_PATH = (
    PROJECT_ROOT / "migrations" / "009_add_historical_discount_tracking.sql"
)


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


class HistoricalDiscountMigrationTests(unittest.TestCase):
    def test_fresh_schema_includes_nullable_historical_original_price(self):
        connection = _FakeCreateConnection()
        with patch.object(database, "get_db_connection", return_value=connection):
            database.create_tables()

        history_sql = next(
            sql
            for sql in connection.test_cursor.statements
            if "CREATE TABLE IF NOT EXISTS price_history" in sql
        )
        self.assertIn("original_price DECIMAL(10, 2) NULL", history_sql)
        self.assertNotIn("discount_percentage", history_sql)
        self.assertNotIn("tracking_source", history_sql)
        self.assertTrue(connection.committed)
        self.assertTrue(connection.closed)

    def test_numbered_migration_only_adds_original_price(self):
        sql = " ".join(MIGRATION_SQL_PATH.read_text(encoding="utf-8").split())
        self.assertIn(
            "ALTER TABLE price_history",
            sql,
        )
        self.assertIn(
            "ADD COLUMN original_price DECIMAL(10, 2) NULL",
            sql,
        )
        self.assertNotIn("discount_percentage", sql)
        self.assertNotIn("UPDATE price_history", sql)
        self.assertNotIn("INSERT INTO price_history", sql)
        self.assertNotIn("DELETE FROM price_history", sql)
        self.assertNotRegex(sql, r"\b(?:ADD\s+)?(?:UNIQUE\s+)?KEY\b")
        self.assertNotRegex(sql, r"\bFOREIGN\s+KEY\b")

    def test_migration_does_not_change_historical_source_or_collection_fields(self):
        sql = MIGRATION_SQL_PATH.read_text(encoding="utf-8")
        self.assertNotIn("tracking_source", sql)
        self.assertNotIn("collection_run_id", sql)


if __name__ == "__main__":
    unittest.main()
