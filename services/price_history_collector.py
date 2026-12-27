"""Collect verified daily price observations from DataBlue retailer APIs."""

import logging
import re
from decimal import Decimal, InvalidOperation

from database import get_db_connection
from services.datablue_service import DataBlueService

logger = logging.getLogger(__name__)

# These are the retailer integrations exposed by DataBlueService. In
# particular, PriceInIndia is intentionally not consulted by this collector.
_RETAILER_SEARCH = {
    "amazon": ("Amazon", "search_amazon"),
    "amazon.in": ("Amazon", "search_amazon"),
    "flipkart": ("Flipkart", "search_flipkart"),
    "flipkart.com": ("Flipkart", "search_flipkart"),
    "ajio": ("AJIO", "search_ajio"),
    "ajio.com": ("AJIO", "search_ajio"),
}
_VARIANT_WORDS = {
    "air", "fe", "lite", "mini", "neo", "plus", "pro", "ultra",
    "max", "se", "super", "fold", "flip",
}
_STOP_WORDS = {"a", "an", "and", "for", "in", "of", "on", "the", "with"}
_TOKEN_RE = re.compile(r"[a-z0-9]+")
_UNIT_JOIN_RE = re.compile(r"(\d+)\s+(gb|tb|mah|mp|hz|inch|inches)\b", re.I)

_ELIGIBLE_SQL = """
    SELECT p.product_id, p.product_name, p.brand, p.category,
           s.store_id, s.store_name, s.store_type, s.price_data_source,
           pp.product_url
    FROM products AS p
    INNER JOIN product_prices AS pp ON pp.product_id = p.product_id
    INNER JOIN stores AS s ON s.store_id = pp.store_id
    WHERE p.product_name IS NOT NULL AND TRIM(p.product_name) <> ''
      AND p.brand IS NOT NULL AND TRIM(p.brand) <> ''
    ORDER BY p.product_id, s.store_id, pp.price_id
"""


class PriceHistoryCollector:
    """Fetch and store daily observations for existing retailer associations.

    ``data_blue_service`` and ``connection_factory`` are injectable for tests.
    A run key should identify the scheduled collection window (normally the
    local/production calendar date); database uniqueness makes retries safe.
    """

    def __init__(self, data_blue_service=None, connection_factory=None):
        self.data_blue = data_blue_service or DataBlueService()
        self.connection_factory = connection_factory or get_db_connection

    def collect(self, run_key):
        """Collect all eligible observations once for ``run_key``.

        Returns a count summary. Existing observations for the run are skipped,
        while an incomplete run can safely retry missing product/store pairs.
        """
        if not isinstance(run_key, str) or not run_key.strip() or len(run_key) > 64:
            raise ValueError("run_key must be a non-empty string of at most 64 characters")
        run_key = run_key.strip()

        connection = self.connection_factory()
        cursor = None
        counts = {"eligible": 0, "collected": 0, "skipped": 0, "errors": 0}
        try:
            connection.autocommit = False
            cursor = connection.cursor(dictionary=True)
            cursor.execute(
                "INSERT INTO price_collection_runs (run_key, status) VALUES (%s, 'running') "
                "ON DUPLICATE KEY UPDATE run_key = VALUES(run_key)",
                (run_key,),
            )
            cursor.execute(
                "SELECT collection_run_id FROM price_collection_runs WHERE run_key = %s FOR UPDATE",
                (run_key,),
            )
            run = cursor.fetchone()
            run_id = run["collection_run_id"]
            cursor.execute(_ELIGIBLE_SQL)
            associations = cursor.fetchall()
            counts["eligible"] = len(associations)

            for association in associations:
                product_id = association["product_id"]
                store_id = association["store_id"]
                retailer = _retailer_integration(association)
                if retailer is None:
                    counts["skipped"] += 1
                    logger.info(
                        "Skipping product_id=%s store_id=%s: no DataBlue retailer integration",
                        product_id, store_id,
                    )
                    continue

                cursor.execute(
                    "SELECT history_id FROM price_history WHERE collection_run_id=%s "
                    "AND product_id=%s AND store_id=%s LIMIT 1",
                    (run_id, product_id, store_id),
                )
                if cursor.fetchone():
                    counts["skipped"] += 1
                    logger.info(
                        "Skipping existing collection observation product_id=%s store_id=%s run_key=%s",
                        product_id, store_id, run_key,
                    )
                    continue

                retailer_name, method_name = retailer
                search = getattr(self.data_blue, method_name, None)
                if not callable(search):
                    counts["skipped"] += 1
                    logger.warning("DataBlue integration %s is unavailable", retailer_name)
                    continue
                query = " ".join(
                    value.strip() for value in
                    (association.get("brand"), association.get("product_name"))
                    if value and value.strip()
                )
                try:
                    results = search(query, limit=10, raise_on_error=True) or []
                except Exception:
                    counts["errors"] += 1
                    logger.exception(
                        "DataBlue %s error for product_id=%s", retailer_name, product_id
                    )
                    continue

                candidate, reason = _select_candidate(
                    results, association["product_name"], association["brand"], retailer_name
                )
                if candidate is None:
                    counts["skipped"] += 1
                    logger.info(
                        "Skipping product_id=%s store_id=%s: %s",
                        product_id, store_id, reason,
                    )
                    continue
                price = _valid_price(candidate.get("price"))
                if price is None:
                    counts["skipped"] += 1
                    logger.info(
                        "Skipping product_id=%s store_id=%s: invalid price",
                        product_id, store_id,
                    )
                    continue
                original_price = _valid_original_price(
                    price,
                    candidate.get("original_price"),
                )

                cursor.execute(
                    """INSERT INTO price_history
                       (product_id, store_id, price, original_price,
                        tracking_source, collection_run_id)
                       VALUES (%s, %s, %s, %s, 'automatic', %s)
                       ON DUPLICATE KEY UPDATE history_id = history_id""",
                    (
                        product_id,
                        store_id,
                        price,
                        original_price,
                        run_id,
                    ),
                )
                counts["collected"] += cursor.rowcount == 1

            status = "completed" if counts["errors"] == 0 else (
                "partial" if counts["collected"] or counts["skipped"] else "failed"
            )
            cursor.execute(
                "UPDATE price_collection_runs SET completed_at=CURRENT_TIMESTAMP, status=%s "
                "WHERE collection_run_id=%s",
                (status, run_id),
            )
            connection.commit()
            return counts
        except Exception:
            connection.rollback()
            logger.exception("Price history collection failed for run_key=%s", run_key)
            raise
        finally:
            if cursor is not None:
                cursor.close()
            connection.close()


def _retailer_integration(association):
    """Resolve an existing store association to a DataBlue endpoint."""
    names = [association.get("store_name"), association.get("store_type")]
    for name in names:
        if not name:
            continue
        key = str(name).strip().casefold()
        resolved = _RETAILER_SEARCH.get(key)
        if resolved:
            return resolved
    return None


def supports_scheduled_collection(store_name):
    """Return whether the scheduled collector has an integration for a retailer."""
    return _retailer_integration({"store_name": store_name}) is not None


def _select_candidate(results, product_name, brand, retailer_name):
    """Return exactly one strongly matching listing; ambiguity is rejected."""
    if not isinstance(results, (list, tuple)):
        return None, "provider returned an invalid result set"
    matches = []
    for result in results:
        if not isinstance(result, dict):
            continue
        title = str(result.get("product_name") or "").strip()
        if not title or not _matches_product(title, product_name, brand):
            continue
        if str(result.get("store_name") or "").strip().casefold() != retailer_name.casefold():
            continue
        if str(result.get("currency") or "INR").strip().upper() != "INR":
            continue
        price = _valid_price(result.get("price"))
        if price is not None:
            matches.append((result, price))
    if not matches:
        return None, "no reliable matching provider result"
    if len(matches) != 1:
        return None, "multiple matching variants were returned"
    return matches[0][0], None


def _matches_product(candidate_title, product_name, brand):
    expected = _tokens(" ".join((str(brand or ""), str(product_name or "")))) - _STOP_WORDS
    actual = _tokens(candidate_title) - _STOP_WORDS
    if not expected or not actual or not expected.issubset(actual):
        return False
    expected_brand = _tokens(brand or "") - _STOP_WORDS
    if expected_brand and not expected_brand.issubset(actual):
        return False
    expected_variants = (expected & _VARIANT_WORDS)
    actual_variants = (actual & _VARIANT_WORDS)
    if expected_variants != actual_variants:
        return False
    expected_numbers = {token for token in expected if any(char.isdigit() for char in token)}
    actual_numbers = {token for token in actual if any(char.isdigit() for char in token)}
    if not expected_numbers.issubset(actual_numbers):
        return False
    # A result with unrecorded numeric model/storage identifiers may be another
    # configuration, so only allow numbers explicitly present in the product.
    return expected_numbers == actual_numbers


def _tokens(value):
    normalized = _UNIT_JOIN_RE.sub(r"\1\2", str(value).casefold())
    return set(_TOKEN_RE.findall(normalized))


def _valid_price(value):
    if isinstance(value, bool) or value is None:
        return None
    try:
        price = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    if not price.is_finite() or price <= 0 or price > Decimal("99999999.99"):
        return None
    return price.quantize(Decimal("0.01"))


def _valid_original_price(selling_price, value):
    if selling_price is None or selling_price <= 0:
        return None
    original_price = _valid_price(value)
    if original_price is None or original_price <= selling_price:
        return None
    return original_price
