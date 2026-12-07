"""Idempotently create the Telegram media and offer-match tables."""

from pathlib import Path
import sys

from database import get_db_connection


PROJECT_DIR = Path(__file__).resolve().parent
MIGRATION_PATH = PROJECT_DIR / "migrations" / "003_create_telegram_offer_media.sql"
REQUIRED_COLUMNS = {
    "telegram_offer_media": {
        "media_id", "telegram_message_id", "telegram_grouped_id", "album_position",
        "mime_type", "original_filename", "image_format", "content_hash",
        "local_image_path", "created_at",
    },
    "telegram_offer_media_matches": {
        "match_id", "media_id", "telegram_offer_id", "matching_method",
        "confidence_score", "review_status", "created_at",
    },
}


def _migration_statements():
    sql = MIGRATION_PATH.read_text(encoding="utf-8")
    statements = [statement.strip() for statement in sql.split(";") if statement.strip()]
    if len(statements) != 2 or any("CREATE TABLE IF NOT EXISTS" not in item for item in statements):
        raise RuntimeError("Telegram offer media migration is missing or unexpected.")
    return statements


def _column_name(row):
    if isinstance(row, dict):
        return row.get("Field") or row.get("field")
    return row[0]


def apply_migration(connection_factory=None):
    """Create both tables if needed, then verify their required columns."""
    connection_factory = connection_factory or get_db_connection
    connection = connection_factory()
    cursor = connection.cursor()
    try:
        for statement in _migration_statements():
            cursor.execute(statement)
        connection.commit()

        for table_name, required_columns in REQUIRED_COLUMNS.items():
            cursor.execute("SHOW TABLES LIKE %s", (table_name,))
            if cursor.fetchone() is None:
                raise RuntimeError(f"Migration completed but {table_name} was not found.")
            cursor.execute(f"SHOW COLUMNS FROM `{table_name}`")
            actual_columns = {_column_name(row) for row in cursor.fetchall()}
            if not required_columns.issubset(actual_columns):
                missing = ", ".join(sorted(required_columns - actual_columns))
                raise RuntimeError(f"{table_name} is missing required columns: {missing}")
    except Exception:
        connection.rollback()
        raise
    finally:
        cursor.close()
        connection.close()


if __name__ == "__main__":
    try:
        apply_migration()
    except Exception as error:
        print(f"Could not apply Telegram offer media migration ({type(error).__name__}).", file=sys.stderr)
        raise SystemExit(1) from error
    print("Telegram offer media and match tables are ready.")
