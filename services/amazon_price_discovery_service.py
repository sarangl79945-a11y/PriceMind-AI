"""Discover Amazon India prices through approved search APIs only.

Search results are indicative prices and are not verified checkout prices.
This module never fetches or parses Google or Amazon HTML.
"""

import logging
import re
from decimal import Decimal, InvalidOperation
from urllib.parse import urlsplit

from services.datablue_service import DataBlueService
from services.google_search_service import (
    GoogleSearchConfigurationError,
    GoogleSearchError,
    GoogleSearchService,
)
from services.manual_price_service import ManualPriceError, normalize_product_url

logger = logging.getLogger(__name__)

_STOP_WORDS = {
    "a", "an", "and", "for", "in", "new", "of", "on", "or", "the", "with",
}
_PRODUCT_PATH = re.compile(r"/(?:dp|gp/product|gp/aw/d)/[a-z0-9]{8,}(?:/|$)", re.I)


def discover_amazon_price(
    product_name,
    *,
    brand=None,
    model=None,
    specifications=None,
    google_service=None,
    data_blue_service=None,
):
    """Return a validated Amazon.in search-result price, or ``None``.

    Google Custom Search JSON API is attempted first. If it is not configured,
    fails, or provides no valid Amazon product result, DataBlue's Amazon API is
    used as the fallback. Result dictionaries contain ``product_name``,
    ``price`` (Decimal), ``product_url``, ``store_name``, ``availability``,
    ``image_url``, ``source_provider``, ``price_source`` and
    ``price_is_checkout_verified`` (always False).
    """
    name = str(product_name or "").strip()
    if not name:
        return None

    query_parts = [str(part).strip() for part in (brand, name, model, specifications) if part and str(part).strip()]
    escaped_parts = [f'"{part.replace(chr(34), "")}"' for part in query_parts]
    query = "site:amazon.in " + " ".join(escaped_parts)

    google = google_service or GoogleSearchService()
    try:
        candidates = google.search_products(query, limit=10)
    except (GoogleSearchConfigurationError, GoogleSearchError) as error:
        logger.info("Google Amazon price discovery unavailable: %s", error)
        candidates = []
    except Exception:
        logger.exception("Unexpected Google Amazon price discovery failure")
        candidates = []

    for candidate in candidates or []:
        validated = _validate_candidate(candidate, name, brand, model, specifications, "Google Search")
        if validated:
            return validated

    data_blue = data_blue_service or DataBlueService()
    try:
        candidates = data_blue.search_amazon(" ".join(query_parts), limit=10)
    except Exception:
        logger.exception("DataBlue Amazon price discovery failed")
        candidates = []

    for candidate in candidates or []:
        validated = _validate_candidate(candidate, name, brand, model, specifications, "DataBlue")
        if validated:
            return validated
    return None


def _validate_candidate(candidate, product_name, brand, model, specifications, provider):
    """Validate retailer, product-page URL, title match, and displayed price."""
    if not isinstance(candidate, dict):
        return None
    title = str(candidate.get("product_name") or "").strip()
    try:
        product_url = normalize_product_url(candidate.get("product_url"))
    except ManualPriceError:
        return None

    parsed = urlsplit(product_url)
    host = (parsed.hostname or "").lower().removeprefix("www.")
    if not (host == "amazon.in" or host.endswith(".amazon.in")):
        return None
    if not _PRODUCT_PATH.search(parsed.path):
        return None
    if not title or not _matches_requested_product(title, product_name, brand, model, specifications):
        return None

    try:
        price = Decimal(str(candidate.get("price")))
    except (InvalidOperation, TypeError, ValueError):
        return None
    if not price.is_finite() or price <= 0 or price > Decimal("99999999.99"):
        return None

    provider = "Google Search" if provider == "Google Search" else "DataBlue"
    return {
        "product_name": title,
        "requested_product_name": product_name,
        "brand": candidate.get("brand") or brand,
        "price": price.quantize(Decimal("0.01")),
        "product_url": product_url,
        "store_name": "Amazon",
        "availability": candidate.get("availability"),
        "image_url": candidate.get("image_url"),
        "source_provider": provider,
        "price_source": "google_search" if provider == "Google Search" else "datablue",
        "price_is_checkout_verified": False,
    }


def _matches_requested_product(title, product_name, brand, model, specifications):
    """Require strong token overlap, brand agreement, and matching model digits."""
    requested = " ".join(str(part) for part in (brand, product_name, model, specifications) if part)
    wanted = _tokens(requested) - _STOP_WORDS
    found = _tokens(title)
    if not wanted or not found:
        return False

    required_brand = _tokens(str(brand or "")) - _STOP_WORDS
    if required_brand and not required_brand.issubset(found):
        return False

    # Numeric model/specification tokens distinguish variants (for example,
    # model generations and storage sizes) and must all appear in the result.
    required_numbers = {token for token in wanted if any(char.isdigit() for char in token)}
    if not required_numbers.issubset(found):
        return False

    overlap = wanted.intersection(found)
    return len(overlap) / len(wanted) >= 0.7


def _tokens(value):
    """Tokenize text while treating common joined units consistently."""
    normalized = re.sub(r"(\d)\s+(gb|tb|mah|mp|hz|inch|inches)", r"\1\2", value.casefold())
    return set(re.findall(r"[a-z0-9]+", normalized))
