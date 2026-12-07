"""Turn LootScanner Telegram messages into reviewable offer dictionaries.

This parser uses conservative text heuristics. It keeps the full source message
and leaves uncertain fields as None rather than guessing.
"""

import json
import re
from datetime import date, datetime
from services.retailer_links import normalize_retailer_url, unique_retailer_urls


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
    return normalize_retailer_url(url)


def parse_message(message):
    """Parse one Telethon-like message or a dict into one or more offers."""
    if isinstance(message, dict):
        body = message.get("message") or message.get("text") or ""
        message_id = message.get("id")
        sent_date = message.get("date")
        has_image = message.get("has_image", message.get("photo"))
        entities = message.get("entities") or []
    else:
        body = getattr(message, "message", "") or ""
        message_id = getattr(message, "id", None)
        sent_date = getattr(message, "date", None)
        has_image = getattr(message, "photo", None)
        entities = getattr(message, "entities", None) or []
    lines = [
        (line_index, line.strip(" \t-*•"))
        for line_index, line in enumerate(body.splitlines()) if line.strip()
    ]
    urls = list(dict.fromkeys(clean for url in URL_RE.findall(body) if (clean := _clean_url(url))))
    entity_urls = []
    entity_records = []
    for entity in entities:
        entity_url = entity.get("url") if isinstance(entity, dict) else getattr(entity, "url", None)
        clean = _clean_url(entity_url) if entity_url else None
        if clean:
            offset = entity.get("offset") if isinstance(entity, dict) else getattr(entity, "offset", None)
            line_index = None
            if isinstance(offset, int) and offset >= 0:
                prefix_bytes = body.encode("utf-16-le")[:offset * 2]
                prefix = prefix_bytes.decode("utf-16-le", errors="ignore")
                line_index = prefix.count("\n")
            entity_records.append((clean, line_index))
            if clean not in urls and clean not in entity_urls:
                entity_urls.append(clean)
    urls.extend(entity_urls)
    discounts = list(DISCOUNT_RE.finditer(body))
    general = bool(re.search(r"\b(?:up to\s+)?\d{1,3}\s*%\s*off\b", body, re.I))

    # Product-like lines are those with a price or a nearby product link.
    candidates = [
        (line_index, line) for line_index, line in lines
        if PRICE_RE.search(line) or (URL_RE.search(line) and not DISCOUNT_RE.search(line))
    ]
    linked_entity_lines = {line_index for _, line_index in entity_records if line_index is not None}
    if len(lines) > 1 and not general and len(linked_entity_lines) == len(lines):
        candidates = lines[:]
    # A single generic sale message remains one offer, even if it has several
    # retailer links; links are preserved together instead of becoming products.
    if not candidates:
        # Keep a useful description even when a message has no price or URL.
        # Pure sale copy remains an unlinked general offer.
        candidates = [(None, None if general else body.strip() or None)]

    candidate_line_indices = [line_index for line_index, _ in candidates if line_index is not None]
    entity_urls_by_candidate = {index: [] for index in range(len(candidates))}
    for entity_url, entity_line in entity_records:
        if entity_line is None or not candidate_line_indices:
            continue
        preceding = [i for i, line_index in enumerate(candidate_line_indices) if line_index <= entity_line]
        assigned = preceding[-1] if preceding else 0
        entity_urls_by_candidate[assigned].append(entity_url)

    offers = []
    used_urls = set()
    for index, (source_line_index, description) in enumerate(candidates):
        line = description or body
        price_matches = list(PRICE_RE.finditer(line))
        price = float(price_matches[-1].group(1).replace(",", "")) if price_matches else None
        original = float(price_matches[0].group(1).replace(",", "")) if len(price_matches) > 1 else None
        discount_match = DISCOUNT_RE.search(line) or (discounts[0] if len(candidates) == 1 and discounts else None)
        discount = int(discount_match.group(1)) if discount_match else None
        # Assign links from the same line first, then links in following text
        # only when there is a single product. This avoids false product rows.
        visible_line_urls = unique_retailer_urls(URL_RE.findall(line))
        line_urls = unique_retailer_urls(
            [*visible_line_urls, *entity_urls_by_candidate.get(index, [])],
            exclude=used_urls,
        )
        if not line_urls and entity_urls:
            if len(candidates) == 1:
                line_urls = [u for u in entity_urls if u not in used_urls]
            elif len(entity_urls) == len(candidates):
                entity_url = entity_urls[index]
                if entity_url not in used_urls:
                    line_urls = [entity_url]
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
            "other_product_urls": unique_retailer_urls(line_urls, exclude=[chosen_url]),
            "telegram_message_id": message_id,
            "message_date": _date_value(sent_date),
            "image_available": bool(has_image) if has_image is not None else None,
            "image_url": message.get("image_url") if isinstance(message, dict) else getattr(message, "image_url", None),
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
