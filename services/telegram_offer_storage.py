"""Persistence helpers for parsed Telegram offers (separate from product prices)."""

import json
import sqlite3
from datetime import date, datetime
from decimal import Decimal
from services.retailer_links import normalize_retailer_url, unique_retailer_urls


FIELDS = (
    "telegram_message_id", "offer_index", "product_name", "price",
    "original_price", "retailer_name", "product_url",
    "additional_retailer_urls", "original_message", "message_date",
    "image_available", "offer_type", "image_url",
)


def _db_value(value):
    if isinstance(value, (datetime, date)):
        return value.strftime("%Y-%m-%d %H:%M:%S")
    return value


def _normalize_offer(offer, offer_index):
    """Map a parser offer to table columns; prices remain nullable."""
    message_id = offer.get("telegram_message_id")
    if message_id is None:
        raise ValueError("telegram_message_id is required for stored offers")
    additional_urls = offer.get("additional_retailer_urls")
    if additional_urls is None:
        additional_urls = offer.get("other_product_urls", [])
    if not isinstance(additional_urls, (list, tuple)):
        raise ValueError("additional retailer URLs must be a list")
    product_url = normalize_retailer_url(offer.get("product_url"))
    additional_urls = unique_retailer_urls(additional_urls, exclude=[product_url])
    if offer.get("price") is None and offer.get("offer_type") == "product":
        # Products without a known price remain useful parser records. This table
        # allows them; they are never copied into product_prices here.
        pass
    values = [
        message_id, offer_index, offer.get("product_name"), offer.get("price"),
        offer.get("original_price"), offer.get("retailer_name"),
        product_url, json.dumps(additional_urls, ensure_ascii=False),
        offer.get("original_message") or "", _db_value(offer.get("message_date")),
        offer.get("image_available"), offer.get("offer_type"),
        offer.get("image_url"),
    ]
    return tuple(values)


def save_offer(connection, offer, offer_index):
    """Insert or update one offer by message ID and per-message index.

    Expects a MySQL Connector connection. Does not write product or price tables.
    """
    values = _normalize_offer(offer, offer_index)
    cursor = connection.cursor()
    try:
        if isinstance(connection, sqlite3.Connection):
            cursor.execute(
                """INSERT INTO telegram_offers
                   (telegram_message_id, offer_index, product_name, price,
                    original_price, retailer_name, product_url,
                    additional_retailer_urls, original_message, message_date,
                    image_available, offer_type, image_url)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(telegram_message_id, offer_index) DO UPDATE SET
                    product_name=excluded.product_name, price=excluded.price,
                    original_price=excluded.original_price, retailer_name=excluded.retailer_name,
                    product_url=excluded.product_url, additional_retailer_urls=excluded.additional_retailer_urls,
                    original_message=excluded.original_message, message_date=excluded.message_date,
                    image_available=excluded.image_available, offer_type=excluded.offer_type,
                    image_url=COALESCE(excluded.image_url, telegram_offers.image_url)""",
                values,
            )
            connection.commit()
            return cursor.rowcount
        cursor.execute(
            """INSERT INTO telegram_offers
               (telegram_message_id, offer_index, product_name, price,
                original_price, retailer_name, product_url,
                additional_retailer_urls, original_message, message_date,
                image_available, offer_type, image_url)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
               ON DUPLICATE KEY UPDATE
                product_name=VALUES(product_name), price=VALUES(price),
                original_price=VALUES(original_price), retailer_name=VALUES(retailer_name),
                product_url=VALUES(product_url), additional_retailer_urls=VALUES(additional_retailer_urls),
                original_message=VALUES(original_message), message_date=VALUES(message_date),
                image_available=VALUES(image_available), offer_type=VALUES(offer_type),
                image_url=COALESCE(VALUES(image_url), image_url)""",
            values,
        )
        connection.commit()
        return cursor.rowcount
    except Exception:
        connection.rollback()
        raise
    finally:
        cursor.close()


from services.telegram_product_matcher import (
    calculate_verified_discount,
    extract_model_variant,
    match_offer_to_product,
)


def enrich_offer_with_matcher(offer, candidate_products=None):
    """Return a copy of offer enriched with variant, verified discount, and product match fields."""
    enriched = dict(offer)
    product_name = enriched.get("product_name")
    if "model_variant" not in enriched:
        enriched["model_variant"] = extract_model_variant(product_name)
    if "discount_percentage" not in enriched:
        enriched["discount_percentage"] = calculate_verified_discount(
            enriched.get("price"), enriched.get("original_price")
        )
    if candidate_products is not None and "match_status" not in enriched:
        match = match_offer_to_product(product_name, candidate_products)
        enriched.update(match)
    return enriched


def save_message_offers(connection, offers, candidate_products=None):
    """Save parsed records, assigning stable sequential indices per message."""
    counts = {}
    results = []
    for offer in offers:
        enriched = enrich_offer_with_matcher(offer, candidate_products=candidate_products)
        message_id = enriched.get("telegram_message_id")
        if message_id is None:
            raise ValueError("telegram_message_id is required for stored offers")
        index = counts.get(message_id, 0)
        counts[message_id] = index + 1
        results.append(save_offer(connection, enriched, index))
    return results
