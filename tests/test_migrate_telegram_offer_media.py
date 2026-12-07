import unittest
import re

from migrate_telegram_offer_media import REQUIRED_COLUMNS, apply_migration


class FakeMigrationDatabase:
    def __init__(self):
        self.tables = {}
        self.connections = []

    def connect(self):
        connection = FakeMigrationConnection(self)
        self.connections.append(connection)
        return connection


class FakeMigrationConnection:
    def __init__(self, database):
        self.database = database
        self.commits = 0
        self.rollbacks = 0
        self.closed = False
        self.test_cursor = FakeMigrationCursor(database)

    def cursor(self):
        return self.test_cursor

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        self.closed = True


class FakeMigrationCursor:
    def __init__(self, database):
        self.database = database
        self.result = None
        self.closed = False

    def execute(self, statement, parameters=None):
        sql = statement.strip()
        if sql.startswith("CREATE TABLE IF NOT EXISTS"):
            table_name = sql.split()[5]
            known_columns = REQUIRED_COLUMNS[table_name]
            found_columns = {
                column for column in known_columns
                if re.search(rf"^\s*{re.escape(column)}\s", sql, re.MULTILINE)
            }
            self.database.tables.setdefault(table_name, found_columns)
        elif sql.startswith("SHOW TABLES LIKE"):
            name = parameters[0]
            self.result = (name,) if name in self.database.tables else None
        elif sql.startswith("SHOW COLUMNS FROM"):
            table_name = sql.split("`")[1]
            self.result = [(name,) for name in sorted(self.database.tables.get(table_name, set()))]
        else:
            raise AssertionError(f"Unexpected migration query: {sql}")

    def fetchone(self):
        return self.result

    def fetchall(self):
        return self.result or []

    def close(self):
        self.closed = True


class TelegramOfferMediaMigrationTests(unittest.TestCase):
    def test_repeated_execution_is_safe_and_does_not_recreate_tables(self):
        database = FakeMigrationDatabase()
        apply_migration(database.connect)
        apply_migration(database.connect)
        self.assertEqual(set(database.tables), set(REQUIRED_COLUMNS))
        self.assertEqual(len(database.connections), 2)
        self.assertTrue(all(connection.commits == 1 for connection in database.connections))
        self.assertTrue(all(connection.rollbacks == 0 and connection.closed for connection in database.connections))


if __name__ == "__main__":
    unittest.main()
