"""Turn LootScanner Telegram messages into reviewable offer dictionaries.

This parser uses conservative text heuristics. It keeps the full source message
and leaves uncertain fields as None rather than guessing.
"""

import json
import re
from datetime import date, datetime
from urllib.parse import urlparse


URL_RE = re.compile(r"https?://[^\s<>]+", re.IGNORECASE)
PRICE_RE = re.compile(r"(?:₹|Rs\.?\s*)\s*([\d,]+(?:\.\d{1,2})?)", re.IGNORECASE)
DISCOUNT_RE = re.compile(r"\b(?:up to\s+)?(\d{1,3})\s*%\s*off\b", re.IGNORECASE)
RETAILERS = {
    "amazon": "Amazon",
    "myntra": "Myntra",
    "ajio": "AJIO",
}


def _date_value(value):
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return value


def _retailer(url, text):
    haystack = f"{url or ''} {text}".lower()
    for key, name in RETAILERS.items():
        if key in haystack:
            return name
    return None


def _clean_url(url):
    return url.rstrip(".,);]}")


def parse_message(message):
    """Parse one Telethon-like message or a dict into one or more offers."""
    if isinstance(message, dict):
        body = message.get("message") or message.get("text") or ""
        message_id = message.get("id")
        sent_date = message.get("date")
        has_image = message.get("has_image", message.get("photo"))
    else:
        body = getattr(message, "message", "") or ""
        message_id = getattr(message, "id", None)
        sent_date = getattr(message, "date", None)
        has_image = getattr(message, "photo", None)
    lines = [line.strip(" \t-*•") for line in body.splitlines() if line.strip()]
    urls = list(dict.fromkeys(_clean_url(url) for url in URL_RE.findall(body)))
    discounts = list(DISCOUNT_RE.finditer(body))
    general = bool(re.search(r"\b(?:up to\s+)?\d{1,3}\s*%\s*off\b", body, re.I))

    # Product-like lines are those with a price or a nearby product link.
    candidates = []
    for line in lines:
        if PRICE_RE.search(line) or (URL_RE.search(line) and not DISCOUNT_RE.search(line)):
            candidates.append(line)
    # A single generic sale message remains one offer, even if it has several
    # retailer links; links are preserved together instead of becoming products.
    if not candidates:
        # Keep a useful description even when a message has no price or URL.
        # Pure sale copy remains an unlinked general offer.
        candidates = [None if general else body.strip() or None]

    offers = []
    used_urls = set()
    for index, description in enumerate(candidates):
        line = description or body
        price_matches = list(PRICE_RE.finditer(line))
        price = float(price_matches[-1].group(1).replace(",", "")) if price_matches else None
        original = float(price_matches[0].group(1).replace(",", "")) if len(price_matches) > 1 else None
        discount_match = DISCOUNT_RE.search(line) or (discounts[0] if len(candidates) == 1 and discounts else None)
        discount = int(discount_match.group(1)) if discount_match else None
        # Assign links from the same line first, then links in following text
        # only when there is a single product. This avoids false product rows.
        line_urls = [u for u in urls if u in line and u not in used_urls]
        if len(candidates) == 1:
            line_urls = [u for u in urls if u not in used_urls]
        chosen_url = line_urls[0] if line_urls else None
        used_urls.update(line_urls)
        name = re.sub(URL_RE, "", line).strip(" -|:•") if description else None
        if price_matches:
            name = re.sub(PRICE_RE, "", name or "").strip(" -|:•") or None
        name = re.sub(DISCOUNT_RE, "", name or "").strip(" -|:•") or None
        brand = name.split()[0] if name and name.split()[0].istitle() and len(name.split()) > 1 else None
        offers.append({
            "product_name": name,
            "brand": brand,
            "price": price,
            "original_price": original,
            "discount_percentage": discount,
            "retailer_name": _retailer(chosen_url, line),
            "product_url": chosen_url,
            "other_product_urls": [u for u in line_urls[1:]],
            "telegram_message_id": message_id,
            "message_date": _date_value(sent_date),
            "image_available": bool(has_image) if has_image is not None else None,
            "original_message": body,
            "offer_type": "general_discount" if general and not description else "product",
        })
    return offers


def parse_messages(messages):
    """Parse multiple messages and return JSON-ready offer records."""
    return [offer for message in messages for offer in parse_message(message)]


def to_json(messages, *, indent=2):
    """Return structured JSON for inspection and testing."""
    return json.dumps(parse_messages(messages), indent=indent, ensure_ascii=False)
