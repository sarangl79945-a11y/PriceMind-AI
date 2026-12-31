"""Find comparable retailer offers for a user-supplied product page."""

import logging
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from decimal import Decimal, InvalidOperation
from urllib.parse import urlsplit

from services.datablue_service import DataBlueService
from services.google_search_service import (
    GoogleSearchConfigurationError,
    GoogleSearchError,
    GoogleSearchService,
)
from services.manual_price_service import (
    SUPPORTED_RETAILERS,
    ManualPriceError,
    normalize_product_url,
    retailer_for_url,
)

logger = logging.getLogger(__name__)
_ACCESSORY_TERMS = {
    "case", "cover", "charger", "cable", "adapter", "earphone", "earphones",
    "headphone", "headphones", "screen", "protector", "tempered", "glass",
    "skin", "sleeve", "holder", "stand", "mount", "battery", "powerbank",
}
_RETAILER_LABELS = {
    "amazon": "Buy on Amazon",
    "flipkart": "Buy on Flipkart",
    "croma": "Buy on Croma",
}
_SUPPORTED_DOMAINS = set(SUPPORTED_RETAILERS)


def _valid_product_url(value):
    try:
        normalized = normalize_product_url(value)
    except ManualPriceError:
        return None
    host = (urlsplit(normalized).hostname or "").lower().removeprefix("www.")
    if host.startswith("google.") or host.endswith(".google.com") or "googleusercontent" in host:
        return None
    return normalized


def _tokens(value):
    return re.findall(r"[a-z0-9]+", (value or "").casefold())


def _matches_same_product(target_name, candidate):
    candidate_name = candidate.get("product_name") or ""
    target_tokens = _tokens(target_name)
    candidate_tokens = set(_tokens(candidate_name))
    if not target_tokens or not candidate_tokens:
        return False
    numeric_model_tokens = set(re.findall(r"\d+", " ".join(target_tokens)))
    candidate_numbers = set(re.findall(r"\d+", " ".join(candidate_tokens)))
    if numeric_model_tokens and not numeric_model_tokens.issubset(candidate_numbers):
        return False
    if _ACCESSORY_TERMS.intersection(candidate_tokens):
        return False
    significant = {token for token in target_tokens if len(token) > 1}
    if not significant:
        return False
    overlap = significant.intersection(candidate_tokens)
    return len(overlap) / len(significant) >= 0.7


def _same_url(left, right):
    left_url, right_url = _valid_product_url(left), _valid_product_url(right)
    if not left_url or not right_url:
        return False
    a, b = urlsplit(left_url), urlsplit(right_url)
    return a.netloc.casefold() == b.netloc.casefold() and a.path.rstrip("/") == b.path.rstrip("/") and a.query == b.query


def _is_supported_offer(item, original_url):
    url = _valid_product_url(item.get("product_url"))
    if not url:
        return False
    if _same_url(url, original_url):
        return True
    host = (urlsplit(url).hostname or "").lower().removeprefix("www.")
    return any(host == domain or host.endswith("." + domain) for domain in _SUPPORTED_DOMAINS)


def _data_blue_search(query, limit=10):
    service = DataBlueService()
    methods = (service.search_amazon, service.search_flipkart, service.search_ajio)
    found = []
    with ThreadPoolExecutor(max_workers=len(methods)) as executor:
        futures = [executor.submit(method, query, limit=limit) for method in methods]
        for future in as_completed(futures):
            try:
                found.extend(future.result())
            except Exception:
                logger.error("DataBlue offer search failed")
    for item in found:
        item["search_provider"] = "DataBlue Backup"
        item["price_is_verified"] = item.get("price") is not None
    return found


def _search_google(query):
    try:
        results = GoogleSearchService().search_products(query, limit=10)
    except (GoogleSearchConfigurationError, GoogleSearchError) as error:
        logger.warning("Google offer search unavailable: %s", error)
        return []
    except Exception:
        logger.exception("Unexpected Google offer search failure")
        return []
    for item in results:
        item["search_provider"] = "Google Search"
        item["price_is_verified"] = bool(item.get("price_is_structured"))
    return results


def _identify_product(product_url, supplied_name="", supplied_brand=""):
    if supplied_name.strip():
        return {"product_name": supplied_name.strip(), "brand": supplied_brand.strip() or None,
                "product_url": product_url}, "User supplied product name"

    # First ask Google for the exact retailer page; a different search hit is
    # not reliable evidence of the page's product identity.
    google_items = _search_google(product_url)
    exact = next((item for item in google_items if _same_url(product_url, item.get("product_url"))), None)
    if exact and exact.get("product_name"):
        return exact, "Google Search"

    # Google returned no exact page match, so use the existing DataBlue backup
    # and accept only an exact URL match.
    data_blue_items = _data_blue_search(product_url)
    exact = next((item for item in data_blue_items if _same_url(product_url, item.get("product_url"))), None)
    if exact and exact.get("product_name"):
        return exact, "DataBlue Backup"
    return None, None


def _reliable_discount_percentage(price, original_price):
    """Calculate a discount percentage from two valid prices with a real reduction.

    Returns an integer percentage (e.g. 25) or None if the calculation is not possible.
    """
    try:
        current = Decimal(str(price))
        original = Decimal(str(original_price))
    except (InvalidOperation, TypeError, ValueError):
        return None
    if not current.is_finite() or not original.is_finite() or current < 0 or original <= current:
        return None
    percentage = ((original - current) * Decimal("100") / original).quantize(Decimal("0.1"))
    return int(percentage) if percentage == percentage.to_integral_value() else percentage


def find_product_offers(product_url, product_name="", supplied_brand=""):
    """Return matching offers and provider label for a validated product URL."""
    product_url = _valid_product_url(product_url)
    if not product_url:
        raise ManualPriceError("Enter a valid HTTP or HTTPS retailer product URL.")

    identity, identity_provider = _identify_product(product_url, product_name, supplied_brand)
    if not identity:
        return {"product": None, "offers": [], "provider": None, "message":
                "We could not identify this product from the URL. Enter its product name and try again."}

    product_name = identity["product_name"]
    brand = identity.get("brand")
    query = " ".join(part for part in (brand, product_name) if part)

    google_results = _search_google(query)
    matching = [
        item for item in google_results
        if _is_supported_offer(item, product_url)
        and _matches_same_product(product_name, item)
    ]
    provider = "Google Search"

    if not matching:
        backup_results = _data_blue_search(query)
        matching = [
            item for item in backup_results
            if _is_supported_offer(item, product_url)
            and _matches_same_product(product_name, item)
        ]
        provider = "DataBlue Backup"

    if not any(_same_url(item.get("product_url"), product_url) for item in matching):
        original = dict(identity)
        original.setdefault("store_name", retailer_for_url(product_url))
        original.setdefault("price", None)
        original.setdefault("product_url", product_url)
        original.setdefault("search_provider", identity_provider or provider)
        original.setdefault("price_is_verified", False)
        if _matches_same_product(product_name, original):
            matching.append(original)

    unique = []
    seen_urls = set()
    for item in matching:
        url = _valid_product_url(item.get("product_url"))
        if not url or url in seen_urls:
            continue
        seen_urls.add(url)
        item["product_url"] = url
        store = (item.get("store_name") or retailer_for_url(url)).strip()
        item["store_name"] = store
        lower_store = store.casefold()
        item["purchase_label"] = next(
            (label for keyword, label in _RETAILER_LABELS.items() if keyword in lower_store),
            f"Visit {store}",
        )
        item["search_provider"] = provider if item.get("search_provider") != identity_provider else item["search_provider"]
        unique.append(item)

    unique.sort(key=lambda item: (item.get("price") is None, float(item.get("price") or 0)))
    lowest = next((item for item in unique if item.get("price_is_verified") and item.get("price") is not None), None)
    return {
        "product": {"product_name": product_name, "brand": brand,
                    "image_url": identity.get("image_url"), "product_url": product_url},
        "offers": unique,
        "provider": provider,
        "identity_provider": identity_provider,
        "lowest_price": lowest,
        "message": "" if unique else "No matching offers were found for this product.",
    }
