"""Safely add manual-price fields and URL uniqueness to an existing database.

Run once from the project folder with:
    python migrate_manual_prices.py
The migration stops before changing the schema if duplicate product URLs exist.
"""

from database import get_db_connection


def migrate():
    connection = get_db_connection()
    cursor = connection.cursor(dictionary=True)
    try:
        # Check first. Do not alter the database if the unique index would fail.
        cursor.execute(
            """
            SELECT COUNT(*) AS duplicate_groups
            FROM (
                SELECT product_url
                FROM product_prices
                WHERE product_url IS NOT NULL
                GROUP BY product_url
                HAVING COUNT(*) > 1
            ) AS duplicate_urls
            """
        )
        duplicate_groups = cursor.fetchone()["duplicate_groups"]
        if duplicate_groups:
            raise RuntimeError(
                f"Migration stopped: {duplicate_groups} duplicate product URL "
                "group(s) already exist. Review those rows and resolve them "
                "manually, then run this migration again. No rows were deleted."
            )

        cursor.execute(
            """
            SELECT column_name AS column_name
            FROM information_schema.columns
            WHERE table_schema = DATABASE()
              AND table_name = 'product_prices'
            """
        )
        columns = {row["column_name"] for row in cursor.fetchall()}

        if "original_price" not in columns:
            cursor.execute(
                "ALTER TABLE product_prices "
                "ADD COLUMN original_price DECIMAL(10, 2) NULL"
            )
        if "price_source" not in columns:
            cursor.execute(
                "ALTER TABLE product_prices "
                "ADD COLUMN price_source VARCHAR(20) NOT NULL DEFAULT 'unknown'"
            )

        cursor.execute(
            """
            SELECT index_name AS index_name
            FROM information_schema.statistics
            WHERE table_schema = DATABASE()
              AND table_name = 'product_prices'
              AND index_name = 'uq_product_prices_url'
            LIMIT 1
            """
        )
        if cursor.fetchone() is None:
            # The duplicate check above runs before this unique index is added.
            cursor.execute(
                "CREATE UNIQUE INDEX uq_product_prices_url "
                "ON product_prices (product_url)"
            )

        connection.commit()
        print("Manual-price database migration completed successfully.")
    finally:
        cursor.close()
        connection.close()


if __name__ == "__main__":
    migrate()
