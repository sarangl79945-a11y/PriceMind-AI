"""Product matching, variant extraction, and price-history bridging for Telegram offers."""

import re
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

_VARIANT_RE = re.compile(
    r"\b(\d+\s*(?:GB|TB|MB|G|RAM|ROM|mAh|W|Hz|inch|cm))\b",
    re.IGNORECASE,
)
_TOKEN_RE = re.compile(r"[a-z0-9]+")
_STOP_WORDS = frozenset({"the", "and", "for", "with", "from", "new", "deal", "offer"})
_CENT = Decimal("0.01")


def extract_model_variant(product_name):
    """Extract storage/RAM/size variant tokens from a product name."""
    if not product_name:
        return None
    matches = _VARIANT_RE.findall(str(product_name))
    if not matches:
        return None
    normalized = []
    seen = set()
    for m in matches:
        clean = re.sub(r"\s+", "", m).upper()
        if clean not in seen:
            seen.add(clean)
            normalized.append(clean)
    return " ".join(normalized)


def calculate_verified_discount(selling_price, original_price):
    """Calculate discount percentage only when both prices are finite, positive, and original > selling."""
    if selling_price is None or original_price is None:
        return None
    try:
        selling = Decimal(str(selling_price))
        original = Decimal(str(original_price))
    except (InvalidOperation, ValueError):
        return None
    if not selling.is_finite() or not original.is_finite():
        return None
    if selling <= 0 or original <= 0 or original <= selling:
        return None
    discount = ((original - selling) / original) * Decimal("100")
    return discount.quantize(_CENT, rounding=ROUND_HALF_UP)


_UNIT_JOIN_RE = re.compile(r"\b(\d+)\s+(gb|tb|mb|g|ram|rom|mah|w|hz|inch|cm)\b", re.IGNORECASE)


def _tokens(text):
    normalized = _UNIT_JOIN_RE.sub(r"\1\2", str(text or "").casefold())
    return frozenset(t for t in _TOKEN_RE.findall(normalized) if t not in _STOP_WORDS)


def match_offer_to_product(offer_name, candidate_products):
    """Match an offer name against candidate products with confidence scoring.

    Returns dict with matched_product_id, match_confidence, and match_status:
    - 'matched' (>= 0.75)
    - 'review' (0.45 to < 0.75)
    - 'unmatched' (< 0.45)
    """
    offer_tokens = _tokens(offer_name)
    offer_variant = extract_model_variant(offer_name)
    if not offer_tokens or not candidate_products:
        return {"matched_product_id": None, "match_confidence": 0.0, "match_status": "unmatched"}

    best_id = None
    best_score = 0.0

    for prod in candidate_products:
        prod_name = prod.get("product_name", "")
        prod_tokens = _tokens(prod_name)
        if not prod_tokens:
            continue
        overlap = len(offer_tokens & prod_tokens)
        union = len(offer_tokens | prod_tokens)
        jaccard = overlap / union if union else 0.0
        recall = overlap / len(prod_tokens)
        score = 0.4 * jaccard + 0.6 * recall

        prod_variant = extract_model_variant(prod_name)
        if offer_variant and prod_variant and offer_variant != prod_variant:
            score = min(score * 0.5, 0.74)

        if score > best_score:
            best_score = score
            best_id = prod.get("product_id")

    best_score = round(best_score, 3)
    if best_score >= 0.75:
        status = "matched"
    elif best_score >= 0.45:
        status = "review"
    else:
        status = "unmatched"
        best_id = None

    return {
        "matched_product_id": best_id,
        "match_confidence": best_score,
        "match_status": status,
    }


def detect_price_change(previous_price, current_price):
    """Return price delta and direction without inventing missing prices."""
    if previous_price is None or current_price is None:
        return None
    try:
        prev = Decimal(str(previous_price))
        curr = Decimal(str(current_price))
    except (InvalidOperation, ValueError):
        return None
    if prev <= 0 or curr <= 0:
        return None
    diff = (curr - prev).quantize(_CENT, rounding=ROUND_HALF_UP)
    direction = "down" if diff < 0 else ("up" if diff > 0 else "unchanged")
    return {"previous_price": prev, "current_price": curr, "difference": diff, "direction": direction}


def record_telegram_price_observation(connection, product_id, store_id, price, original_price=None, observed_at=None):
    """Record a Telegram-reported price in price_history under tracking_source='telegram_offer'.

    Keeps Telegram-reported prices separate from 'automatic' retailer observations.
    """
    if not product_id or not store_id or price is None:
        return False
    cursor = connection.cursor()
    try:
        cursor.execute(
            """INSERT INTO price_history
               (product_id, store_id, price, original_price, tracking_source, recorded_at)
               VALUES (%s, %s, %s, %s, 'telegram_offer', COALESCE(%s, CURRENT_TIMESTAMP))""",
            (
                product_id,
                store_id,
                str(price),
                str(original_price) if original_price is not None else None,
                observed_at,
            ),
        )
        connection.commit()
        return True
    except Exception:
        connection.rollback()
        raise
    finally:
        cursor.close()
