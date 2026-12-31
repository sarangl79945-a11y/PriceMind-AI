"""Google Custom Search JSON API integration for product discovery."""

import logging
import os
import re
from decimal import Decimal, InvalidOperation
from urllib.parse import urlparse

import requests
from dotenv import load_dotenv

load_dotenv()
logger = logging.getLogger(__name__)


class GoogleSearchConfigurationError(RuntimeError):
    """Google search is not configured or its credentials were rejected."""


class GoogleSearchError(RuntimeError):
    """Google search failed for a transient or response-related reason."""


def _money(text):
    if not text:
        return None
    match = re.search(r"(?:₹|INR\s*)\s*([\d,]+(?:\.\d{1,2})?)", text, re.I)
    if not match:
        return None
    try:
        value = Decimal(match.group(1).replace(",", ""))
        return float(value) if value > 0 else None
    except (InvalidOperation, ValueError):
        return None


class GoogleSearchService:
    ENDPOINT = "https://www.googleapis.com/customsearch/v1"

    def __init__(self, api_key=None, search_engine_id=None, timeout=8):
        self.api_key = api_key if api_key is not None else os.getenv("GOOGLE_API_KEY")
        self.search_engine_id = search_engine_id if search_engine_id is not None else os.getenv("GOOGLE_SEARCH_ENGINE_ID")
        self.timeout = timeout

    def search_products(self, query, limit=10):
        if not self.api_key or not self.search_engine_id:
            raise GoogleSearchConfigurationError(
                "Google product search is not configured; set GOOGLE_API_KEY and GOOGLE_SEARCH_ENGINE_ID."
            )
        try:
            response = requests.get(
                self.ENDPOINT,
                params={"key": self.api_key, "cx": self.search_engine_id,
                        "q": query, "num": min(max(int(limit), 1), 10),
                        "gl": "in", "hl": "en"},
                timeout=self.timeout,
            )
        except requests.Timeout as error:
            raise GoogleSearchError("Google search timed out") from error
        except requests.RequestException as error:
            raise GoogleSearchError("Google search network request failed") from error

        if response.status_code in (401, 403):
            logger.error("Google Custom Search rejected credentials or access (HTTP %s).", response.status_code)
            raise GoogleSearchConfigurationError(
                "Google Custom Search credentials or API access are invalid. Check GOOGLE_API_KEY, API enablement, and search-engine configuration."
            )
        if response.status_code == 429:
            raise GoogleSearchError("Google Custom Search rate limit reached")
        if response.status_code >= 500:
            raise GoogleSearchError("Google Custom Search server error")
        if not response.ok:
            raise GoogleSearchConfigurationError(
                "Google Custom Search request was rejected (HTTP %s); check API configuration." % response.status_code
            )
        try:
            payload = response.json()
        except ValueError as error:
            raise GoogleSearchError("Google Custom Search returned invalid JSON") from error

        products = []
        for item in payload.get("items", []) if isinstance(payload, dict) else []:
            if not isinstance(item, dict):
                continue
            title, link = (item.get("title") or "").strip(), item.get("link")
            parsed = urlparse(link or "")
            if not title or parsed.scheme not in ("http", "https") or not parsed.netloc:
                continue
            pagemap = item.get("pagemap") or {}
            product_meta = (pagemap.get("product") or [{}])[0]
            offer_meta = (pagemap.get("offer") or [{}])[0]
            image_meta = (pagemap.get("cse_image") or [{}])[0]
            snippet = item.get("snippet") or ""
            price = _money(" ".join(str(v) for v in (product_meta.get("price"), offer_meta.get("price"), snippet) if v))
            price_is_structured = bool(product_meta.get("price") or offer_meta.get("price"))
            original_price = _money(
                product_meta.get("highPrice") or offer_meta.get("highPrice")
            )
            if not price_is_structured or price is None or (original_price is not None and original_price <= price):
                original_price = None
            image_url = image_meta.get("src")
            retailer = parsed.netloc.lower().removeprefix("www.")
            products.append({
                "product_name": title, "brand": product_meta.get("brand"),
                "store_name": retailer, "price": price,
                "original_price": original_price,
                "product_url": link, "image_url": image_url,
                "price_is_structured": price_is_structured,
                "availability": offer_meta.get("availability") or product_meta.get("availability"),
                "price_display_text": snippet,
                "source_provider": "Google Search", "search_provider": "Google Search",
                "official_product_url": None, "official_offer_url": None,
                "last_updated": None,
            })
        return products
