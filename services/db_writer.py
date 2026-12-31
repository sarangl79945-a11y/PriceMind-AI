"""services/db_writer.py

Safe database-writing layer for PriceMind AI.

This module accepts validated ``MappedProduct`` objects (produced by
``services/db_mapper.py``) and persists them to the MySQL database whose
schema is defined in ``database.py``.

Design goals
------------
- Uses the existing ``get_db_connection()`` helper – no duplicated connection
  logic.
- All SQL statements use parameterized queries (%s placeholders) to prevent
  SQL injection.
- Every write operation runs inside a transaction; any failure triggers a
  full rollback so the database is never left in a partial state.
- Duplicate handling:
    * Products   – matched by (product_name LOWER, brand LOWER); if a match
                   exists the existing product_id is reused.
    * Stores     – looked up by store_name; the row must already exist
                   (populated by the seed/migration scripts) or a
                   ``LookupError`` is raised.
    * Prices     – uses INSERT … ON DUPLICATE KEY UPDATE so a second call
                   for the same (product_id, store_id) pair refreshes the
                   price rather than inserting a duplicate row.
    * History    – every call appends a new row to ``price_history``
                   (append-only audit trail; no uniqueness constraint).
- A ``dry_run=True`` flag causes the writer to log every statement it
  *would* execute without touching MySQL (useful for testing and demos).
- Database errors are re-raised after rollback so callers can handle them.
"""

import logging
from decimal import Decimal
from typing import Optional

# ``get_db_connection`` is defined in the project-root ``database.py``.
# The import works as long as the caller sets up sys.path (or runs from the
# project root), which Flask and all existing scripts already do.
from database import get_db_connection

from services.db_mapper import MappedProduct

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Public entry-point
# ---------------------------------------------------------------------------

def write_product_price(
    mapped: MappedProduct,
    *,
    dry_run: bool = False,
) -> Optional[int]:
    """Persist one validated product+price record to MySQL.

    Parameters
    ----------
    mapped:
        A ``MappedProduct`` instance produced by
        ``services.db_mapper.map_normalized_result``.  The function does
        **not** re-validate the data; it trusts that the mapper has already
        done so.
    dry_run:
        When ``True`` the function logs every SQL statement it *would* run
        but opens no connection and makes no changes.  Returns ``None``.

    Returns
    -------
    int or None
        The ``product_id`` of the inserted or already-existing product row,
        or ``None`` when ``dry_run=True``.

    Raises
    ------
    LookupError
        If the ``store_name`` on ``mapped`` is not found in the ``stores``
        table.  (The store rows are managed by migration/seed scripts, not by
        this writer.)
    Exception
        Any MySQL connector error is re-raised after the transaction is
        rolled back.
    """
    if dry_run:
        _dry_run_log(mapped)
        return None

    connection = get_db_connection()
    # Use autocommit=False (the default) so we control the transaction.
    connection.autocommit = False

    try:
        cursor = connection.cursor(dictionary=True)

        # 1. Find or create the product row.
        product_id = _get_or_create_product(cursor, mapped)

        # 2. Look up the store – it must already exist.
        store_id = _get_store_id(cursor, mapped.store_name)

        # 3. Insert or update the current price.
        _upsert_product_price(cursor, product_id, store_id, mapped)

        # 4. Append to the price history (audit trail).
        _insert_price_history(
            cursor,
            product_id,
            store_id,
            mapped.price,
            mapped.original_price,
        )

        # Everything succeeded – commit.
        connection.commit()
        logger.info(
            "Committed price record: product_id=%d store=%s price=%s",
            product_id,
            mapped.store_name,
            mapped.price,
        )
        return product_id

    except Exception as exc:
        # Roll back any partial changes before re-raising.
        connection.rollback()
        logger.error(
            "Transaction rolled back for product '%s' at store '%s': %s",
            mapped.product_name,
            mapped.store_name,
            exc,
        )
        raise

    finally:
        cursor.close()
        connection.close()


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _get_or_create_product(cursor, mapped: MappedProduct) -> int:
    """Return the product_id for this product, inserting a new row if needed.

    Matching is done on the lower-cased product_name AND lower-cased brand so
    that "Samsung Galaxy S24" / "samsung galaxy s24" / "SAMSUNG GALAXY S24"
    all resolve to the same DB row.
    """
    # Try to find an existing row first.
    cursor.execute(
        """
        SELECT product_id
        FROM   products
        WHERE  LOWER(product_name) = LOWER(%s)
          AND  LOWER(COALESCE(brand, '')) = LOWER(%s)
        LIMIT  1
        """,
        (mapped.product_name, mapped.brand or ""),
    )
    row = cursor.fetchone()

    if row:
        product_id = row["product_id"]
        logger.debug("Found existing product_id=%d for '%s'", product_id, mapped.product_name)
        return product_id

    # No existing row – insert a new product.
    cursor.execute(
        """
        INSERT INTO products (product_name, brand, image_url)
        VALUES (%s, %s, %s)
        """,
        (mapped.product_name, mapped.brand, mapped.image_url),
    )
    product_id = cursor.lastrowid
    logger.debug("Inserted new product_id=%d for '%s'", product_id, mapped.product_name)
    return product_id


def _get_store_id(cursor, store_name: str) -> int:
    """Return the store_id for the given store_name.

    Raises
    ------
    LookupError
        If the store does not exist in the ``stores`` table.
    """
    cursor.execute(
        "SELECT store_id FROM stores WHERE store_name = %s LIMIT 1",
        (store_name,),
    )
    row = cursor.fetchone()
    if not row:
        raise LookupError(
            f"Store '{store_name}' was not found in the stores table. "
            "Add it via the seed/migration script before writing prices."
        )
    return row["store_id"]


def _upsert_product_price(cursor, product_id: int, store_id: int, mapped: MappedProduct) -> None:
    """Insert or update the current price for (product_id, store_id).

    Uses INSERT … ON DUPLICATE KEY UPDATE so a second call for the same
    (product_id, store_id) pair refreshes the price and product_url rather
    than raising a duplicate-key error.

    Note: this requires a UNIQUE KEY on (product_id, store_id) in the
    ``product_prices`` table.  If that constraint is not yet present, the
    statement falls back to a plain INSERT (no error, but duplicates may
    accumulate).  The database schema in ``database.py`` does not currently
    define the unique key; we therefore use a manual SELECT + INSERT/UPDATE
    approach that is safe regardless of the schema state.
    """
    # Check whether a price row already exists.
    cursor.execute(
        """
        SELECT price_id
        FROM   product_prices
        WHERE  product_id = %s AND store_id = %s
        LIMIT  1
        """,
        (product_id, store_id),
    )
    existing = cursor.fetchone()

    if existing:
        # Update the existing row (triggers the ON UPDATE CURRENT_TIMESTAMP).
        cursor.execute(
            """
            UPDATE product_prices
            SET    price       = %s,
                   original_price = %s,
                   product_url = %s
            WHERE  price_id    = %s
            """,
            (
                str(mapped.price),
                str(mapped.original_price) if mapped.original_price is not None else None,
                mapped.product_url,
                existing["price_id"],
            ),
        )
        logger.debug(
            "Updated product_prices price_id=%d → price=%s",
            existing["price_id"],
            mapped.price,
        )
    else:
        # Insert a new price row.
        cursor.execute(
            """
            INSERT INTO product_prices
                (product_id, store_id, price, original_price, product_url)
            VALUES (%s, %s, %s, %s, %s)
            """,
            (
                product_id,
                store_id,
                str(mapped.price),
                str(mapped.original_price) if mapped.original_price is not None else None,
                mapped.product_url,
            ),
        )
        logger.debug(
            "Inserted product_prices for product_id=%d store_id=%d price=%s",
            product_id,
            store_id,
            mapped.price,
        )


def _insert_price_history(
    cursor,
    product_id: int,
    store_id: int,
    price: Decimal,
    original_price: Optional[Decimal] = None,
) -> None:
    """Append an audit row to price_history."""
    cursor.execute(
        """
        INSERT INTO price_history
            (product_id, store_id, price, original_price)
        VALUES (%s, %s, %s, %s)
        """,
        (
            product_id,
            store_id,
            str(price),
            str(original_price) if original_price is not None else None,
        ),
    )
    logger.debug(
        "Inserted price_history for product_id=%d store_id=%d price=%s",
        product_id,
        store_id,
        price,
    )


def _dry_run_log(mapped: MappedProduct) -> None:
    """Print a human-readable plan of what *would* be written, without touching MySQL."""
    separator = "─" * 60
    print(separator)
    print("DRY RUN – db_writer.write_product_price()")
    print(separator)
    print(f"  Product name  : {mapped.product_name}")
    print(f"  Brand         : {mapped.brand or '(none)'}")
    print(f"  Store         : {mapped.store_name}")
    print(f"  Price (INR)   : {mapped.price}")
    print(f"  Original MRP  : {mapped.original_price or '(none)'}")
    print(f"  Product URL   : {mapped.product_url or '(none)'}")
    print(f"  Image URL     : {mapped.image_url or '(none)'}")
    print()
    print("  SQL that WOULD run (no connection opened):")
    print("  1. SELECT product_id FROM products WHERE LOWER(product_name) = ? ...")
    print("     → If not found: INSERT INTO products (product_name, brand, image_url) VALUES (...)")
    print("  2. SELECT store_id FROM stores WHERE store_name = ?")
    print("  3. SELECT price_id FROM product_prices WHERE product_id=? AND store_id=?")
    print("     → UPDATE product_prices SET price=?, original_price=?, product_url=? WHERE price_id=?")
    print("     → or INSERT INTO product_prices (product_id, store_id, price, original_price, product_url)")
    print("  4. INSERT INTO price_history (product_id, store_id, price, original_price) VALUES (...)")
    print("  5. COMMIT")
    print(separator)
