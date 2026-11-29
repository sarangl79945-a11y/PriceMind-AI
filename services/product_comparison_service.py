import os
import logging
from typing import List, Dict, Tuple, Any

# Import the provider services
from services.datablue_service import DataBlueService
from services.priceinindia_service import PriceInIndiaService

logger = logging.getLogger(__name__)

class ProductComparisonService:
    """Combine, deduplicate and sort product results from multiple providers.

    The public method ``compare(keyword, limit)`` returns a dictionary with:
      * ``combined`` – a list of normalized product dicts (deduped).
      * ``sorted_by_price`` – same list ordered by the numeric price (lowest first).
      * ``lowest_price`` – the single entry with the smallest valid price, or ``None``.
    Errors from any provider are caught and logged; they do not stop the
    aggregation of the remaining providers.
    """

    def __init__(self):
        self.datablue = DataBlueService()
        self.priceinindia = PriceInIndiaService()

    # -----------------------------------------------------------------
    # Public API
    # -----------------------------------------------------------------
    def compare(self, keyword: str, limit: int = 5) -> Dict[str, Any]:
        """Fetch results from all providers, deduplicate and sort.

        Parameters
        ----------
        keyword: str
            Search term supplied by the user.
        limit: int, optional
            Maximum number of results to request from each provider.
        """
        # 1️⃣ Gather raw results, handling provider failures independently.
        raw_results: List[Dict] = []
        # DataBlue – Amazon
        try:
            raw_results.extend(self.datablue.search_amazon(keyword, limit))
        except Exception as e:
            logger.error(f"DataBlue Amazon search failed: {e}")
        # DataBlue – Flipkart
        try:
            raw_results.extend(self.datablue.search_flipkart(keyword, limit))
        except Exception as e:
            logger.error(f"DataBlue Flipkart search failed: {e}")
        # PriceInIndia – generic search (may return multiple stores)
        try:
            raw_results.extend(self.priceinindia.search(keyword, limit))
        except Exception as e:
            logger.error(f"PriceInIndia search failed: {e}")

        # 2️⃣ Deduplicate entries.
        deduped = self._deduplicate(raw_results)

        # 3️⃣ Sort by price (only valid numeric, non‑negative prices).
        sorted_by_price = self._sort_by_price(deduped)

        # 4️⃣ Determine the lowest price entry (or None).
        lowest_price = sorted_by_price[0] if sorted_by_price else None

        return {
            "combined": deduped,
            "sorted_by_price": sorted_by_price,
            "lowest_price": lowest_price,
        }

    # -----------------------------------------------------------------
    # Helper: deduplication
    # -----------------------------------------------------------------
    def _deduplicate(self, items: List[Dict]) -> List[Dict]:
        """Remove duplicate listings coming from the same retailer.

        Preference order for identifying a product:
        1. Provider‑specific identifier (e.g. ``asin`` or ``gtin``) if present.
        2. Fallback to a case‑insensitive ``product_name`` + ``brand`` tuple.
        The retailer is part of the key because the same product on two
        different stores must be kept.
        """
        unique: Dict[Tuple, Dict] = {}
        for item in items:
            store = item.get("store_name", "")
            # Look for a reliable identifier – the normalized schema does not
            # guarantee the presence of ``asin``/``gtin`` but we check anyway.
            identifier = item.get("asin") or item.get("gtin") or item.get("product_id")
            if identifier:
                key = (store, str(identifier))
            else:
                # Normalized name/brand key – lower‑cased for case‑insensitivity.
                name = (item.get("product_name") or "").strip().lower()
                brand = (item.get("brand") or "").strip().lower()
                key = (store, name, brand)
            # Preserve the first occurrence; later duplicates are ignored.
            if key not in unique:
                unique[key] = item
        return list(unique.values())

    # -----------------------------------------------------------------
    # Helper: price sorting
    # -----------------------------------------------------------------
    def _sort_by_price(self, items: List[Dict]) -> List[Dict]:
        """Return a new list ordered by the numeric price (ascending).

        Items without a valid non‑negative price are placed at the end of the
        list and are not considered for ``lowest_price``.
        """
        def price_key(item: Dict) -> Tuple[bool, float]:
            price = item.get("price")
            # Valid price: int or float, non‑negative.
            if isinstance(price, (int, float)) and price >= 0:
                return (True, float(price))
            # Invalid / missing price – sort after valid ones.
            return (False, float('inf'))

        # Sort using the key; stable sort preserves original order for equal keys.
        return sorted(items, key=price_key)

# When run as a script, provide a tiny demo (still mock mode).
if __name__ == "__main__":
    service = ProductComparisonService()
    result = service.compare("smartphone", limit=2)
    import json
    print(json.dumps(result, indent=2, default=str))
