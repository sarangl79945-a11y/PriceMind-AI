"""Local shop discovery and owner-scoped inventory operations."""

import logging
import math
from collections.abc import Mapping
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from email.utils import parseaddr

from database import get_db_connection

logger = logging.getLogger(__name__)

LIMITED_STOCK_MAX_QUANTITY = 3
MAX_STOCK_VERIFICATION_AGE = timedelta(days=2)
_MAX_PRICE = Decimal("99999999.99")
_CENT = Decimal("0.01")
_EARTH_RADIUS_KM = 6371.0088
_SHOP_FIELDS = (
    "shop_name",
    "address_line",
    "area",
    "city",
    "state",
    "postal_code",
    "contact_phone",
    "contact_email",
    "latitude",
    "longitude",
)


def search_product_catalog(query, *, connection_factory=None):
    """Find existing catalog products without creating or merging variants."""
    query = str(query or "").strip()
    if not query:
        return []
    if len(query) > 120:
        raise ValueError("Product search must be 120 characters or fewer.")

    pattern = _like_pattern(query)
    connection = (connection_factory or get_db_connection)()
    cursor = None
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """SELECT product_id, product_name, brand, category, image_url
               FROM products
               WHERE product_name LIKE %s OR brand LIKE %s
               ORDER BY product_name, product_id
               LIMIT 30""",
            (pattern, pattern),
        )
        return cursor.fetchall() or []
    finally:
        if cursor is not None:
            cursor.close()
        connection.close()


def find_local_shop_listings(
    product_id,
    *,
    location=None,
    customer_lat=None,
    customer_lon=None,
    sort_by="price",
    online_lowest_price=None,
    as_of=None,
    connection_factory=None,
):
    """Find active shops for one exact catalog product and annotate evidence."""
    product_id = _positive_id(product_id, "product_id")
    location = str(location or "").strip()
    if len(location) > 120:
        raise ValueError("Area, city, or PIN search must be 120 characters or fewer.")
    if sort_by not in {"price", "distance"}:
        raise ValueError("sort_by must be 'price' or 'distance'.")
    customer_coordinates = _coordinate_pair(customer_lat, customer_lon)
    today = (
        _as_datetime(as_of)
        if as_of is not None
        else datetime.now(timezone.utc).replace(tzinfo=None)
    )
    if today is None:
        raise ValueError("as_of must be a valid date or timestamp.")
    online_price = _valid_price(online_lowest_price)

    sql = """SELECT s.shop_id, s.shop_name, s.address_line, s.area, s.city,
                    s.state, s.postal_code, s.contact_phone, s.contact_email,
                    s.latitude, s.longitude, p.product_id, p.product_name,
                    p.brand, i.inventory_id, i.local_price, i.stock_quantity,
                    i.stock_status, i.stock_verified_at
             FROM local_shop_inventory AS i
             INNER JOIN local_shops AS s ON s.shop_id = i.shop_id
             INNER JOIN products AS p ON p.product_id = i.product_id
             WHERE i.product_id = %s AND s.is_active = TRUE"""
    parameters = [product_id]
    if location:
        sql += """ AND (s.address_line LIKE %s OR s.area LIKE %s
                        OR s.city LIKE %s OR s.postal_code LIKE %s)"""
        pattern = _like_pattern(location)
        parameters.extend([pattern] * 4)
    connection = (connection_factory or get_db_connection)()
    cursor = None
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(sql, tuple(parameters))
        rows = cursor.fetchall() or []
    except Exception:
        logger.exception("Could not search local shops for product_id=%s", product_id)
        raise
    finally:
        if cursor is not None:
            cursor.close()
        connection.close()

    listings = []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        local_price = _valid_price(row.get("local_price"))
        if local_price is None:
            logger.warning(
                "Ignoring invalid local price for inventory_id=%s",
                row.get("inventory_id"),
            )
            continue
        shop_coordinates = _valid_coordinate_pair(row.get("latitude"), row.get("longitude"))
        distance = None
        if customer_coordinates is not None and shop_coordinates is not None:
            distance = calculate_distance_km(
                customer_coordinates[0],
                customer_coordinates[1],
                shop_coordinates[0],
                shop_coordinates[1],
            )
        difference = compare_local_price(local_price, online_price)
        listings.append({
            "shop_id": row["shop_id"],
            "shop_name": row.get("shop_name"),
            "address_line": row.get("address_line"),
            "area": row.get("area"),
            "city": row.get("city"),
            "state": row.get("state"),
            "postal_code": row.get("postal_code"),
            "contact_phone": row.get("contact_phone"),
            "contact_email": row.get("contact_email"),
            "product_id": row["product_id"],
            "product_name": row.get("product_name"),
            "brand": row.get("brand"),
            "inventory_id": row["inventory_id"],
            "local_price": local_price,
            "online_lowest_price": online_price,
            "price_difference": difference,
            "stock_quantity": row.get("stock_quantity"),
            "stock_status": row.get("stock_status"),
            "stock_label": stock_availability(
                row.get("stock_status"),
                row.get("stock_quantity"),
                row.get("stock_verified_at"),
                as_of=today,
            ),
            "stock_verified_at": row.get("stock_verified_at"),
            "distance_km": distance,
        })

    if sort_by == "distance" and customer_coordinates is not None:
        listings.sort(key=lambda item: (
            item["distance_km"] is None,
            item["distance_km"] if item["distance_km"] is not None else 0,
            item["local_price"],
        ))
    else:
        listings.sort(key=lambda item: (item["local_price"], item["shop_name"] or ""))
    return listings


def calculate_distance_km(latitude_a, longitude_a, latitude_b, longitude_b):
    """Return a rounded great-circle distance, or None for invalid coordinates."""
    first = _valid_coordinate_pair(latitude_a, longitude_a)
    second = _valid_coordinate_pair(latitude_b, longitude_b)
    if first is None or second is None:
        return None

    lat_a, lon_a = (math.radians(value) for value in first)
    lat_b, lon_b = (math.radians(value) for value in second)
    delta_lat = lat_b - lat_a
    delta_lon = lon_b - lon_a
    haversine = (
        math.sin(delta_lat / 2) ** 2
        + math.cos(lat_a) * math.cos(lat_b) * math.sin(delta_lon / 2) ** 2
    )
    central_angle = 2 * math.asin(math.sqrt(min(1.0, max(0.0, haversine))))
    return round(_EARTH_RADIUS_KM * central_angle, 1)


def stock_availability(status, quantity, verified_at, *, as_of=None):
    """Describe only stock verified within the previous 48 hours."""
    today = _as_datetime(as_of) if as_of is not None else datetime.now(timezone.utc).replace(tzinfo=None)
    if today is None:
        raise ValueError("as_of must be a valid date or timestamp.")
    verified = _as_datetime(verified_at)
    if (
        verified is None
        or verified > today
        or today - verified > MAX_STOCK_VERIFICATION_AGE
    ):
        return "Stock status not recently verified"

    if isinstance(quantity, bool):
        quantity = None
    try:
        quantity = int(quantity) if quantity is not None else None
    except (TypeError, ValueError, OverflowError):
        quantity = None
    if quantity is None or quantity < 0:
        return "Stock status not recently verified"
    if status == "out_of_stock" and quantity == 0:
        return "Out of stock"
    if status == "in_stock" and quantity > 0:
        if quantity <= LIMITED_STOCK_MAX_QUANTITY:
            return "Limited stock"
        return "In stock"
    return "Stock status not recently verified"


def compare_local_price(local_price, online_lowest_price):
    """Return signed local-minus-online difference when both are valid."""
    local = _valid_price(local_price)
    online = _valid_price(online_lowest_price)
    if local is None or online is None:
        return None
    return (local - online).quantize(_CENT)


def get_owned_shop(owner_user_id, *, connection_factory=None):
    owner_user_id = _positive_id(owner_user_id, "owner_user_id")
    connection = (connection_factory or get_db_connection)()
    cursor = None
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """SELECT shop_id, shop_name, address_line, area, city, state,
                      postal_code, contact_phone, contact_email, latitude,
                      longitude, is_active
               FROM local_shops WHERE owner_user_id = %s LIMIT 1""",
            (owner_user_id,),
        )
        return cursor.fetchone()
    finally:
        if cursor is not None:
            cursor.close()
        connection.close()


def get_shop_dashboard(owner_user_id, *, connection_factory=None):
    owner_user_id = _positive_id(owner_user_id, "owner_user_id")
    connection = (connection_factory or get_db_connection)()
    cursor = None
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """SELECT shop_id, shop_name, address_line, area, city, state,
                      postal_code, contact_phone, contact_email, latitude,
                      longitude, is_active
               FROM local_shops WHERE owner_user_id = %s LIMIT 1""",
            (owner_user_id,),
        )
        shop = cursor.fetchone()
        if shop is None:
            raise PermissionError("This account does not own a registered shop.")
        cursor.execute(
            """SELECT i.inventory_id, i.product_id, p.product_name, p.brand,
                      i.local_price, i.stock_quantity, i.stock_status,
                      i.stock_verified_at
               FROM local_shop_inventory AS i
               INNER JOIN products AS p ON p.product_id = i.product_id
               WHERE i.shop_id = %s
               ORDER BY p.product_name, p.product_id""",
            (shop["shop_id"],),
        )
        inventory = cursor.fetchall() or []
        cursor.execute(
            """SELECT product_id, product_name, brand
               FROM products ORDER BY product_name, product_id LIMIT 200"""
        )
        products = cursor.fetchall() or []
        today = datetime.now(timezone.utc).replace(tzinfo=None)
        for item in inventory:
            item["stock_label"] = stock_availability(
                item.get("stock_status"),
                item.get("stock_quantity"),
                item.get("stock_verified_at"),
                as_of=today,
            )
        return {"shop": shop, "inventory": inventory, "products": products}
    finally:
        if cursor is not None:
            cursor.close()
        connection.close()


def get_public_shop(shop_id, *, connection_factory=None):
    shop_id = _positive_id(shop_id, "shop_id")
    connection = (connection_factory or get_db_connection)()
    cursor = None
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """SELECT shop_id, shop_name, address_line, area, city, state,
                      postal_code, contact_phone, contact_email, latitude,
                      longitude
               FROM local_shops
               WHERE shop_id = %s AND is_active = TRUE""",
            (shop_id,),
        )
        shop = cursor.fetchone()
        if shop is None:
            return None
        cursor.execute(
            """SELECT i.inventory_id, i.product_id, p.product_name, p.brand,
                      i.local_price, i.stock_quantity, i.stock_status,
                      i.stock_verified_at
               FROM local_shop_inventory AS i
               INNER JOIN products AS p ON p.product_id = i.product_id
               WHERE i.shop_id = %s
               ORDER BY p.product_name, p.product_id""",
            (shop_id,),
        )
        inventory = cursor.fetchall() or []
        today = datetime.now(timezone.utc).replace(tzinfo=None)
        for item in inventory:
            item["stock_label"] = stock_availability(
                item.get("stock_status"),
                item.get("stock_quantity"),
                item.get("stock_verified_at"),
                as_of=today,
            )
        shop["inventory"] = inventory
        return shop
    finally:
        if cursor is not None:
            cursor.close()
        connection.close()


def register_shop(owner_user_id, details, *, connection_factory=None):
    owner_user_id = _positive_id(owner_user_id, "owner_user_id")
    clean = _validate_shop_details(details)
    connection = (connection_factory or get_db_connection)()
    cursor = None
    try:
        connection.autocommit = False
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            "SELECT shop_id FROM local_shops WHERE owner_user_id = %s FOR UPDATE",
            (owner_user_id,),
        )
        if cursor.fetchone() is not None:
            raise ValueError("This account already has a registered shop.")
        cursor.execute(
            """INSERT INTO local_shops
               (owner_user_id, shop_name, address_line, area, city, state,
                postal_code, contact_phone, contact_email, latitude, longitude)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
            (owner_user_id, *(clean[field] for field in _SHOP_FIELDS)),
        )
        shop_id = cursor.lastrowid
        connection.commit()
        return shop_id
    except Exception:
        connection.rollback()
        raise
    finally:
        if cursor is not None:
            cursor.close()
        connection.close()


def update_shop_details(owner_user_id, shop_id, details, *, connection_factory=None):
    owner_user_id = _positive_id(owner_user_id, "owner_user_id")
    shop_id = _positive_id(shop_id, "shop_id")
    clean = _validate_shop_details(details)
    is_active = _parse_active(details.get("is_active"))
    connection = (connection_factory or get_db_connection)()
    cursor = None
    try:
        connection.autocommit = False
        cursor = connection.cursor(dictionary=True)
        _lock_owned_shop(cursor, owner_user_id, shop_id)
        cursor.execute(
            """UPDATE local_shops
               SET shop_name = %s, address_line = %s, area = %s, city = %s,
                   state = %s, postal_code = %s, contact_phone = %s,
                   contact_email = %s, latitude = %s, longitude = %s,
                   is_active = %s, updated_at = CURRENT_TIMESTAMP
               WHERE shop_id = %s AND owner_user_id = %s""",
            (
                *(clean[field] for field in _SHOP_FIELDS),
                is_active,
                shop_id,
                owner_user_id,
            ),
        )
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        if cursor is not None:
            cursor.close()
        connection.close()


def upsert_shop_inventory(
    owner_user_id, shop_id, product_id, details, *, connection_factory=None
):
    owner_user_id = _positive_id(owner_user_id, "owner_user_id")
    shop_id = _positive_id(shop_id, "shop_id")
    product_id = _positive_id(product_id, "product_id")
    local_price, quantity, status = _validate_inventory(details)
    verified_at = (
        datetime.now(timezone.utc).replace(tzinfo=None)
        if status != "unknown"
        else None
    )
    connection = (connection_factory or get_db_connection)()
    cursor = None
    try:
        connection.autocommit = False
        cursor = connection.cursor(dictionary=True)
        _lock_owned_shop(cursor, owner_user_id, shop_id)
        cursor.execute(
            "SELECT product_id FROM products WHERE product_id = %s",
            (product_id,),
        )
        if cursor.fetchone() is None:
            raise LookupError("Select a product from the existing PriceMind catalog.")
        cursor.execute(
            """INSERT INTO local_shop_inventory
               (shop_id, product_id, local_price, stock_quantity, stock_status,
                stock_verified_at)
               VALUES (%s, %s, %s, %s, %s, %s)
               ON DUPLICATE KEY UPDATE
                   local_price = VALUES(local_price),
                   stock_quantity = VALUES(stock_quantity),
                   stock_status = VALUES(stock_status),
                   stock_verified_at = VALUES(stock_verified_at),
                   updated_at = CURRENT_TIMESTAMP""",
            (
                shop_id,
                product_id,
                str(local_price),
                quantity,
                status,
                verified_at,
            ),
        )
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        if cursor is not None:
            cursor.close()
        connection.close()


def _lock_owned_shop(cursor, owner_user_id, shop_id):
    cursor.execute(
        """SELECT shop_id FROM local_shops
           WHERE shop_id = %s AND owner_user_id = %s FOR UPDATE""",
        (shop_id, owner_user_id),
    )
    if cursor.fetchone() is None:
        raise PermissionError("You may only manage your own shop.")


def _validate_shop_details(details):
    if not isinstance(details, Mapping):
        raise ValueError("Shop details are required.")
    limits = {
        "shop_name": 150,
        "address_line": 255,
        "area": 120,
        "city": 120,
        "state": 100,
        "postal_code": 20,
        "contact_phone": 30,
        "contact_email": 150,
    }
    clean = {}
    for field, limit in limits.items():
        value = str(details.get(field) or "").strip()
        if len(value) > limit:
            raise ValueError(f"{field.replace('_', ' ').title()} is too long.")
        clean[field] = value or None
    for field in ("shop_name", "address_line", "city", "postal_code", "contact_phone"):
        if not clean[field]:
            raise ValueError(f"{field.replace('_', ' ').title()} is required.")
    if clean["contact_email"]:
        parsed_email = parseaddr(clean["contact_email"])[1]
        if parsed_email != clean["contact_email"] or "@" not in parsed_email:
            raise ValueError("Enter a valid contact email address.")
    coordinates = _coordinate_pair(details.get("latitude"), details.get("longitude"))
    clean["latitude"], clean["longitude"] = coordinates or (None, None)
    return clean


def _validate_inventory(details):
    if not isinstance(details, Mapping):
        raise ValueError("Inventory details are required.")
    price = _valid_price(details.get("local_price"))
    if price is None:
        raise ValueError("Enter a valid local price between ₹0.01 and ₹99,999,999.99.")
    try:
        rounded = price.quantize(_CENT)
    except InvalidOperation as error:
        raise ValueError("Local price must fit DECIMAL(10,2).") from error
    if rounded != price:
        raise ValueError("Local price may have at most two decimal places.")

    status = str(details.get("stock_status") or "unknown").strip().casefold()
    if status not in {"in_stock", "out_of_stock", "unknown"}:
        raise ValueError("Select a valid stock status.")
    raw_quantity = details.get("stock_quantity")
    if raw_quantity in (None, ""):
        quantity = None
    else:
        try:
            quantity = int(raw_quantity)
        except (TypeError, ValueError, OverflowError) as error:
            raise ValueError("Stock quantity must be a whole number.") from error
        if isinstance(raw_quantity, bool) or str(raw_quantity).strip() != str(quantity) or quantity < 0:
            raise ValueError("Stock quantity must be a non-negative whole number.")

    if status == "in_stock" and (quantity is None or quantity < 1):
        raise ValueError("In-stock products need a positive quantity.")
    if status == "out_of_stock" and quantity != 0:
        raise ValueError("Out-of-stock products must have quantity zero.")
    if status == "unknown" and quantity is not None:
        raise ValueError("Unknown stock status must not include a quantity.")
    return price, quantity, status


def _parse_active(value):
    if value in (True, 1, "1", "on", "true", "yes"):
        return True
    if value in (False, 0, "0", "off", "false", "no", None, ""):
        return False
    raise ValueError("Shop availability must be selected.")


def _like_pattern(value):
    escaped = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _coordinate_pair(latitude, longitude):
    latitude_missing = latitude is None or str(latitude).strip() == ""
    longitude_missing = longitude is None or str(longitude).strip() == ""
    if latitude_missing and longitude_missing:
        return None
    if latitude_missing or longitude_missing:
        raise ValueError("Provide both latitude and longitude, or leave both blank.")
    lat, lon = _coordinate(latitude), _coordinate(longitude)
    if (
        lat is None
        or lon is None
        or not -90 <= lat <= 90
        or not -180 <= lon <= 180
    ):
        raise ValueError("Coordinates must be valid latitude/longitude values.")
    return lat, lon


def _coordinate(value):
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _valid_coordinate_pair(latitude, longitude):
    try:
        return _coordinate_pair(latitude, longitude)
    except ValueError:
        return None


def _valid_price(value):
    if isinstance(value, bool) or value is None:
        return None
    try:
        price = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError, OverflowError):
        return None
    if not price.is_finite() or price <= 0 or price > _MAX_PRICE:
        return None
    return price


def _positive_id(value, name):
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a positive integer.")
    try:
        parsed = int(value)
    except (TypeError, ValueError, OverflowError) as error:
        raise ValueError(f"{name} must be a positive integer.") from error
    if parsed <= 0 or str(value).strip() not in {str(parsed), f"+{parsed}"}:
        raise ValueError(f"{name} must be a positive integer.")
    return parsed


def _as_datetime(value):
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).replace(tzinfo=None) if value.utcoffset() else value
    if isinstance(value, date):
        return datetime.combine(value, datetime.min.time())
    if isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
            return parsed.astimezone(timezone.utc).replace(tzinfo=None) if parsed.utcoffset() else parsed
        except ValueError:
            return None
    return None


