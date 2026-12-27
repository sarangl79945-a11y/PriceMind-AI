"""Persist trustworthy live retailer observations into the existing price history."""

import logging
import re
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from urllib.parse import urlsplit

from database import get_db_connection
from services.manual_price_service import (
    SUPPORTED_RETAILERS,
    ManualPriceError,
    normalize_product_url,
    retailer_for_url,
)
from services.price_history_collector import supports_scheduled_collection

logger = logging.getLogger(__name__)

_TOKEN_RE = re.compile(r"[a-z0-9]+")
_UNIT_JOIN_RE = re.compile(r"(\d+)\s+(gb|tb|mah|mp|hz|inch|inches)\b", re.I)
_STOP_WORDS = {
    "a", "an", "and", "best", "buy", "for", "in", "of", "online", "on",
    "price", "the", "with",
}
_MAX_PRICE = Decimal("99999999.99")
_CENT = Decimal("0.01")


def persist_live_listing_observations(
    listings, search_query, *, connection_factory=None, observed_on=None
):
    """Persist eligible listings once per UTC-day live-search collection event.

    The returned mapping associates normalized retailer URLs with their saved
    product IDs. Unsupported or ambiguous listings are intentionally omitted.
    """
    candidates = []
    for listing in listings or []:
        candidate = _validated_candidate(listing, search_query)
        if candidate is not None:
            candidates.append(candidate)
    candidates = _unambiguous_candidates(candidates)
    if not candidates:
        return {}

    collection_date = observed_on or datetime.now(timezone.utc).date()
    run_key = f"live-search-{collection_date.isoformat()}"
    connection = (connection_factory or get_db_connection)()
    cursor = None
    persisted = {}
    try:
        connection.autocommit = False
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            "INSERT INTO price_collection_runs (run_key, status) VALUES (%s, 'running') "
            "ON DUPLICATE KEY UPDATE run_key = VALUES(run_key)",
            (run_key,),
        )
        cursor.execute(
            "SELECT collection_run_id FROM price_collection_runs WHERE run_key=%s FOR UPDATE",
            (run_key,),
        )
        run = cursor.fetchone()
        if not run or not run.get("collection_run_id"):
            raise RuntimeError("Could not obtain the live-search collection run.")
        run_id = run["collection_run_id"]

        for candidate in candidates:
            product_id, store_id = _resolve_listing(cursor, candidate)
            if product_id is None or store_id is None:
                continue
            _save_observation(cursor, candidate, product_id, store_id, run_id)
            persisted[candidate["product_url"]] = product_id

        cursor.execute(
            "UPDATE price_collection_runs SET completed_at=CURRENT_TIMESTAMP, status='completed' "
            "WHERE collection_run_id=%s",
            (run_id,),
        )
        connection.commit()
        return persisted
    except Exception:
        connection.rollback()
        logger.exception("Could not persist live retailer observations for run_key=%s", run_key)
        raise
    finally:
        if cursor is not None:
            cursor.close()
        connection.close()


def _validated_candidate(listing, search_query):
    if not isinstance(listing, dict):
        return None
    if not isinstance(listing.get("product_name"), str) or not isinstance(listing.get("brand"), str):
        return None
    name = listing["product_name"].strip()
    brand = listing["brand"].strip()
    if not name or len(name) > 255 or not brand or len(brand) > 100:
        return None

    identity = _identity_tokens(name, brand)
    brand_tokens = _tokens(brand)
    model_tokens = _tokens(name) - brand_tokens - _STOP_WORDS
    query_tokens = _tokens(search_query) - _STOP_WORDS
    if (
        len(model_tokens) < 2
        or not brand_tokens
        or not identity
        or len(query_tokens) < 2
        or not query_tokens.issubset(identity)
    ):
        return None

    provider = str(listing.get("source_provider") or "").strip().casefold()
    if provider == "datablue":
        pass
    elif provider == "google search" and listing.get("price_is_structured") is True:
        pass
    else:
        return None

    currency = str(listing.get("currency") or "INR").strip().upper()
    price = _valid_price(listing.get("price"))
    if currency != "INR" or price is None:
        return None

    try:
        product_url = normalize_product_url(
            listing.get("official_product_url") or listing.get("product_url")
        )
    except (ManualPriceError, TypeError, ValueError):
        return None
    host = (urlsplit(product_url).hostname or "").casefold().removeprefix("www.")
    retailer = retailer_for_url(product_url)
    domain = next(
        (
            supported_domain
            for supported_domain, canonical_name in SUPPORTED_RETAILERS.items()
            if canonical_name.casefold() == retailer.casefold()
            and (host == supported_domain or host.endswith("." + supported_domain))
        ),
        None,
    )
    supplied_store = str(listing.get("store_name") or "").strip().casefold().removeprefix("www.")
    if not domain or supplied_store not in {
        retailer.casefold(), domain.casefold(), host,
    } or not supports_scheduled_collection(retailer):
        return None

    original_price = _valid_price(listing.get("original_price"))
    if original_price is not None and original_price <= price:
        original_price = None
    image_url = None
    if listing.get("image_url"):
        try:
            image_url = normalize_product_url(listing["image_url"])
        except (ManualPriceError, TypeError, ValueError):
            pass

    return {
        "product_name": name,
        "brand": brand,
        "category": str(listing.get("category") or "Product").strip()[:100] or "Product",
        "image_url": image_url,
        "identity": identity,
        "store_name": retailer,
        "store_website": f"https://{domain}",
        "price": price,
        "original_price": original_price,
        "product_url": product_url,
    }


def _unambiguous_candidates(candidates):
    grouped = {}
    for candidate in candidates:
        grouped.setdefault(
            (candidate["identity"], candidate["store_name"]), {}
        ).setdefault(candidate["product_url"], []).append(candidate)

    accepted = []
    for retailer_listings in grouped.values():
        if len(retailer_listings) != 1:
            continue
        same_url = next(iter(retailer_listings.values()))
        if len({item["price"] for item in same_url}) != 1:
            continue
        accepted.append(same_url[0])
    return accepted


def _resolve_listing(cursor, candidate):
    cursor.execute(
        """SELECT pp.product_id, pp.store_id, p.product_name, p.brand, s.store_name
           FROM product_prices AS pp
           INNER JOIN products AS p ON p.product_id = pp.product_id
           INNER JOIN stores AS s ON s.store_id = pp.store_id
           WHERE pp.product_url=%s
           FOR UPDATE""",
        (candidate["product_url"],),
    )
    url_matches = cursor.fetchall() or []
    if len(url_matches) > 1:
        return None, None
    if url_matches:
        match = url_matches[0]
        if (
            _identity_tokens(match.get("product_name"), match.get("brand"))
            != candidate["identity"]
            or str(match.get("store_name") or "").strip().casefold()
            != candidate["store_name"].casefold()
        ):
            return None, None
        product_id, store_id = match["product_id"], match["store_id"]
    else:
        cursor.execute(
            "SELECT store_id FROM stores WHERE LOWER(TRIM(store_name))=LOWER(%s) FOR UPDATE",
            (candidate["store_name"],),
        )
        stores = cursor.fetchall() or []
        if len(stores) > 1:
            return None, None
        if stores:
            store_id = stores[0]["store_id"]
        else:
            cursor.execute(
                "INSERT INTO stores (store_name, website_url) VALUES (%s, %s)",
                (candidate["store_name"], candidate["store_website"]),
            )
            store_id = cursor.lastrowid

        cursor.execute(
            """SELECT product_id, product_name, brand
               FROM products
               WHERE LOWER(TRIM(COALESCE(brand, ''))) = LOWER(%s)
               FOR UPDATE""",
            (candidate["brand"],),
        )
        matches = [
            row for row in (cursor.fetchall() or [])
            if _identity_tokens(row.get("product_name"), row.get("brand"))
            == candidate["identity"]
        ]
        if len(matches) > 1:
            return None, None
        if matches:
            product_id = matches[0]["product_id"]
        else:
            cursor.execute(
                """INSERT INTO products (product_name, brand, category, image_url)
                   VALUES (%s, %s, %s, %s)""",
                (
                    candidate["product_name"],
                    candidate["brand"],
                    candidate["category"],
                    candidate["image_url"],
                ),
            )
            product_id = cursor.lastrowid

        cursor.execute(
            """SELECT price_id, product_url FROM product_prices
               WHERE product_id=%s AND store_id=%s
               FOR UPDATE""",
            (product_id, store_id),
        )
        existing_pairs = cursor.fetchall() or []
        if any(row.get("product_url") != candidate["product_url"] for row in existing_pairs):
            return None, None

    cursor.execute(
        "SELECT price_id FROM product_prices WHERE product_url=%s FOR UPDATE",
        (candidate["product_url"],),
    )
    existing_offer = cursor.fetchone()
    if existing_offer:
        cursor.execute(
            """UPDATE product_prices
               SET price=%s, original_price=%s, price_source='automatic'
               WHERE price_id=%s""",
            (
                str(candidate["price"]),
                str(candidate["original_price"]) if candidate["original_price"] is not None else None,
                existing_offer["price_id"],
            ),
        )
    else:
        cursor.execute(
            """INSERT INTO product_prices
               (product_id, store_id, price, original_price, product_url, price_source)
               VALUES (%s, %s, %s, %s, %s, 'automatic')""",
            (
                product_id,
                store_id,
                str(candidate["price"]),
                str(candidate["original_price"]) if candidate["original_price"] is not None else None,
                candidate["product_url"],
            ),
        )
    return product_id, store_id


def _save_observation(cursor, candidate, product_id, store_id, run_id):
    cursor.execute(
        """INSERT INTO price_history
           (product_id, store_id, price, original_price,
            tracking_source, collection_run_id)
           VALUES (%s, %s, %s, %s, 'automatic', %s)
           ON DUPLICATE KEY UPDATE history_id=history_id""",
        (
            product_id,
            store_id,
            str(candidate["price"]),
            str(candidate["original_price"])
            if candidate["original_price"] is not None
            else None,
            run_id,
        ),
    )


def _identity_tokens(name, brand):
    return frozenset((_tokens(name) | _tokens(brand)) - _STOP_WORDS)


def _tokens(value):
    normalized = _UNIT_JOIN_RE.sub(r"\1\2", str(value or "").casefold())
    return set(_TOKEN_RE.findall(normalized))


def _valid_price(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError, OverflowError):
        return None
    if not amount.is_finite() or amount <= 0 or amount > _MAX_PRICE:
        return None
    try:
        rounded = amount.quantize(_CENT)
    except InvalidOperation:
        return None
    return rounded if rounded > 0 else None
