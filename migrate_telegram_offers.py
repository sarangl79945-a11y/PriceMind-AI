"""Apply the Telegram offers schema migration to the configured MySQL database."""

from pathlib import Path

from database import get_db_connection


PROJECT_DIR = Path(__file__).resolve().parent
MIGRATION_PATH = PROJECT_DIR / "migrations" / "001_create_telegram_offers.sql"


def apply_migration():
    sql = MIGRATION_PATH.read_text(encoding="utf-8").strip()
    if not sql or "CREATE TABLE IF NOT EXISTS telegram_offers" not in sql:
        raise RuntimeError("Telegram offers migration is missing or unexpected.")

    connection = get_db_connection()
    cursor = connection.cursor()
    try:
        cursor.execute(sql)
        connection.commit()
        cursor.execute("SHOW TABLES LIKE %s", ("telegram_offers",))
        if cursor.fetchone() is None:
            raise RuntimeError("Migration completed but telegram_offers was not found.")
    except Exception:
        connection.rollback()
        raise
    finally:
        cursor.close()
        connection.close()


if __name__ == "__main__":
    apply_migration()
    print("telegram_offers migration applied and table verified.")
