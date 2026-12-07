"""Apply the nullable local offer image path migration."""

from pathlib import Path

from database import get_db_connection


MIGRATION_PATH = Path(__file__).resolve().parent / "migrations" / "002_add_offer_image_url.sql"


def apply_migration():
    connection = get_db_connection()
    cursor = connection.cursor()
    try:
        cursor.execute("SHOW COLUMNS FROM telegram_offers LIKE 'image_url'")
        if cursor.fetchone() is None:
            cursor.execute(MIGRATION_PATH.read_text(encoding="utf-8").strip())
            connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        cursor.close()
        connection.close()


if __name__ == "__main__":
    apply_migration()
    print("Offer image path migration applied and verified.")
