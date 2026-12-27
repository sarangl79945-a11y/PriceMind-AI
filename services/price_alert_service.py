"""Service for managing user price alerts and evaluating alert triggers."""

from decimal import Decimal, InvalidOperation

from database import get_db_connection


class PriceAlertError(ValueError):
    """Raised when a price alert request is invalid."""


def _parse_positive_price(value):
    """Parse a positive finite Decimal price or raise PriceAlertError."""
    if value is None or isinstance(value, bool):
        raise PriceAlertError("Target price is required.")
    try:
        parsed = Decimal(str(value).strip())
    except (InvalidOperation, ValueError) as exc:
        raise PriceAlertError("Target price must be a valid number.") from exc
    if not parsed.is_finite() or parsed <= 0:
        raise PriceAlertError("Target price must be greater than zero.")
    return parsed.quantize(Decimal("0.01"))


def create_price_alert(user_id, product_id, target_price):
    """Create an active target-price alert if an identical active alert does not exist."""
    if not user_id or not product_id:
        raise PriceAlertError("User and product are required.")
    parsed_price = _parse_positive_price(target_price)

    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        cursor.execute(
            """SELECT alert_id, user_id, product_id, target_price, is_active, created_at
               FROM price_alerts
               WHERE user_id = %s AND product_id = %s AND target_price = %s AND is_active = TRUE
               LIMIT 1""",
            (user_id, product_id, str(parsed_price)),
        )
        existing = cursor.fetchone()
        if existing:
            return {"alert": existing, "created": False}

        cursor.execute(
            """INSERT INTO price_alerts (user_id, product_id, target_price, is_active)
               VALUES (%s, %s, %s, TRUE)""",
            (user_id, product_id, str(parsed_price)),
        )
        alert_id = cursor.lastrowid
        conn.commit()
        return {
            "alert": {
                "alert_id": alert_id,
                "user_id": user_id,
                "product_id": product_id,
                "target_price": parsed_price,
                "is_active": True,
            },
            "created": True,
        }
    except Exception:
        conn.rollback()
        raise
    finally:
        cursor.close()
        conn.close()


def list_user_alerts(user_id):
    """Return all price alerts for a user with product name and current lowest price."""
    if not user_id:
        return []
    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        cursor.execute(
            """SELECT pa.alert_id,
                      pa.user_id,
                      pa.product_id,
                      pa.target_price,
                      pa.is_active,
                      pa.created_at,
                      p.product_name,
                      MIN(pp.price) AS current_lowest_price
               FROM price_alerts pa
               JOIN products p ON p.product_id = pa.product_id
               LEFT JOIN product_prices pp ON pp.product_id = pa.product_id
               WHERE pa.user_id = %s
               GROUP BY pa.alert_id, pa.user_id, pa.product_id, pa.target_price,
                        pa.is_active, pa.created_at, p.product_name
               ORDER BY pa.is_active DESC, pa.created_at DESC""",
            (user_id,),
        )
        rows = cursor.fetchall()
        for row in rows:
            target = row.get("target_price")
            current = row.get("current_lowest_price")
            row["is_triggered_now"] = (
                target is not None
                and current is not None
                and Decimal(str(current)) <= Decimal(str(target))
            )
        return rows
    finally:
        cursor.close()
        conn.close()


def delete_price_alert(user_id, alert_id):
    """Delete a price alert owned by user_id. Returns True if deleted."""
    if not user_id or not alert_id:
        return False
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute(
            "DELETE FROM price_alerts WHERE alert_id = %s AND user_id = %s",
            (alert_id, user_id),
        )
        deleted = cursor.rowcount > 0
        conn.commit()
        return deleted
    except Exception:
        conn.rollback()
        raise
    finally:
        cursor.close()
        conn.close()


def evaluate_alerts_for_product(product_id, current_price):
    """Trigger active alerts for product_id where current_price <= target_price."""
    if not product_id or current_price is None:
        return []
    parsed_current = _parse_positive_price(current_price)

    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        cursor.execute(
            """SELECT alert_id, user_id, product_id, target_price
               FROM price_alerts
               WHERE product_id = %s AND is_active = TRUE AND target_price >= %s""",
            (product_id, str(parsed_current)),
        )
        triggered = cursor.fetchall()
        if triggered:
            alert_ids = [row["alert_id"] for row in triggered]
            placeholders = ", ".join(["%s"] * len(alert_ids))
            cursor.execute(
                f"UPDATE price_alerts SET is_active = FALSE WHERE alert_id IN ({placeholders})",
                tuple(alert_ids),
            )
        conn.commit()
        return triggered
    except Exception:
        conn.rollback()
        raise
    finally:
        cursor.close()
        conn.close()
