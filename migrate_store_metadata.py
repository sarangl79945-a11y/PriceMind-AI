"""Safely apply the store metadata schema to fresh or existing databases."""

import re
import sys

from database import STORE_METADATA_COLUMNS, get_db_connection


_TABLE_EXISTS_SQL = """
    SELECT TABLE_NAME
    FROM information_schema.TABLES
    WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s
"""
_COLUMNS_SQL = """
    SELECT COLUMN_NAME, COLUMN_TYPE, IS_NULLABLE, COLUMN_DEFAULT
    FROM information_schema.COLUMNS
    WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s
"""


def _column_metadata(row):
    if isinstance(row, dict):
        return (
            row["COLUMN_NAME"],
            row["COLUMN_TYPE"],
            row["IS_NULLABLE"],
            row["COLUMN_DEFAULT"],
        )
    return tuple(row)


def _normalized_type(column_type):
    return re.sub(r"\s+", "", str(column_type))


def _read_columns(cursor):
    cursor.execute(_COLUMNS_SQL, ("stores",))
    return {
        name: {
            "column_type": column_type,
            "is_nullable": is_nullable,
            "default": default,
        }
        for name, column_type, is_nullable, default in (
            _column_metadata(row) for row in cursor.fetchall()
        )
    }


def _definition_mismatch(actual, expected):
    return (
        _normalized_type(actual["column_type"])
        != _normalized_type(expected["column_type"])
        or actual["is_nullable"] != expected["is_nullable"]
        or actual["default"] != expected["default"]
    )


def apply_migration(connection_factory=None):
    """Add missing metadata columns; reject conflicting existing definitions."""
    connection = (connection_factory or get_db_connection)()
    cursor = None
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(_TABLE_EXISTS_SQL, ("stores",))
        if cursor.fetchone() is None:
            raise RuntimeError(
                "The stores table does not exist. Create the base schema first."
            )

        existing = _read_columns(cursor)
        missing = []
        conflicts = []
        for name, expected in STORE_METADATA_COLUMNS.items():
            actual = existing.get(name)
            if actual is None:
                missing.append(name)
            elif _definition_mismatch(actual, expected):
                conflicts.append(
                    f"{name}: expected {expected['column_type']} "
                    f"nullable={expected['is_nullable']} default={expected['default']!r}; "
                    f"found {actual['column_type']} "
                    f"nullable={actual['is_nullable']} default={actual['default']!r}"
                )

        if conflicts:
            raise RuntimeError(
                "Store metadata migration stopped because existing column "
                "definitions conflict with the migration: " + "; ".join(conflicts)
            )

        if missing:
            additions = ", ".join(
                f"ADD COLUMN `{name}` {STORE_METADATA_COLUMNS[name]['definition']}"
                for name in missing
            )
            cursor.execute(f"ALTER TABLE `stores` {additions}")
            connection.commit()

        verified = _read_columns(cursor)
        unverified = [
            name for name, expected in STORE_METADATA_COLUMNS.items()
            if name not in verified
            or _definition_mismatch(verified[name], expected)
        ]
        if unverified:
            raise RuntimeError(
                "Store metadata migration could not verify these columns: "
                + ", ".join(unverified)
            )

        return tuple(missing)
    except Exception:
        connection.rollback()
        raise
    finally:
        if cursor is not None:
            cursor.close()
        connection.close()


if __name__ == "__main__":
    try:
        added_columns = apply_migration()
    except Exception as error:
        print(
            f"Could not apply store metadata migration ({type(error).__name__}): {error}",
            file=sys.stderr,
        )
        raise SystemExit(1) from error

    if added_columns:
        print("Added store metadata columns: " + ", ".join(added_columns))
    else:
        print("Store metadata columns already match the expected schema.")
