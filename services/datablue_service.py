import os
import json
from typing import List, Dict

class DataBlueService:
    """Service wrapper for DataBlue e‑commerce APIs.

    At the moment the official catalogue lists **Amazon** and **Flipkart** product
    endpoints (no Croma or Reliance Digital endpoints are documented). The class
    provides thin helpers that would call the real SDK when an API key is set;
    otherwise it returns a mock response useful for early development.
    """

    def __init__(self):
        self.api_key = os.getenv("DATABLUE_API_KEY")
        # The official SDK is `datablue`. Import lazily so the project can run
        # without the package being installed (we use mock data in that case).
        try:
            from datablue import DataBlue  # type: ignore
            self.client = DataBlue(api_key=self.api_key) if self.api_key else None
        except Exception:
            self.client = None

    # ---------------------------------------------------------------------
    # Public methods – Amazon
    # ---------------------------------------------------------------------
    def search_amazon(self, keyword: str, limit: int = 5) -> List[Dict]:
        """Search Amazon via DataBlue.

        Real request (when a valid API key and SDK are present)::

            response = self.client.amazon.products(
                query=keyword,
                country="IN",
                include_offers=True,
                max_offers=1,
                limit=limit,
            )

        The method abstracts the SDK call and converts the response into a
        normalized list of dicts with the fields required by PriceMind AI.
        """
        if self.client:
            try:
                raw = self.client.amazon.products(
                    query=keyword,
                    country="IN",
                    include_offers=True,
                    max_offers=1,
                    limit=limit,
                )
                return self._normalize_amazon(raw)
            except Exception as e:
                # In production we would log the error; for now we fall back to mock.
                print(f"DataBlue Amazon call failed: {e}, returning mock data")
        # Mock fallback ----------------------------------------------------
        return self._mock_amazon(keyword, limit)

    # ---------------------------------------------------------------------
    # Public methods – Flipkart
    # ---------------------------------------------------------------------
    def search_flipkart(self, keyword: str, limit: int = 5) -> List[Dict]:
        """Search Flipkart via DataBlue.

        Real request (when the SDK is available)::

            response = self.client.flipkart.products(
                query=keyword,
                country="IN",
                include_offers=True,
                max_offers=1,
                limit=limit,
            )
        """
        if self.client:
            try:
                raw = self.client.flipkart.products(
                    query=keyword,
                    country="IN",
                    include_offers=True,
                    max_offers=1,
                    limit=limit,
                )
                return self._normalize_flipkart(raw)
            except Exception as e:
                print(f"DataBlue Flipkart call failed: {e}, using mock")
        return self._mock_flipkart(keyword, limit)

    # ---------------------------------------------------------------------
    # Normalization helpers – they map the SDK response to the common schema.
    # ---------------------------------------------------------------------
    def _normalize_amazon(self, raw) -> List[Dict]:
        # The exact SDK payload shape is documented in DataBlue API docs.
        # We extract the most common fields; missing values become None.
        items = []
        for prod in raw.get("products", []):
            offer = prod.get("offers", [{}])[0]
            items.append({
                "product_name": prod.get("title"),
                "brand": prod.get("brand"),
                "store_name": "Amazon",
                "price": offer.get("price", {}).get("amount"),
                "currency": offer.get("price", {}).get("currency"),
                "product_url": offer.get("url"),
                "image_url": prod.get("image_url"),
                "source_provider": "DataBlue",
                "last_updated": None,
            })
        return items

    def _normalize_flipkart(self, raw) -> List[Dict]:
        items = []
        for prod in raw.get("products", []):
            offer = prod.get("offers", [{}])[0]
            items.append({
                "product_name": prod.get("title"),
                "brand": prod.get("brand"),
                "store_name": "Flipkart",
                "price": offer.get("price", {}).get("amount"),
                "currency": offer.get("price", {}).get("currency"),
                "product_url": offer.get("url"),
                "image_url": prod.get("image_url"),
                "source_provider": "DataBlue",
                "last_updated": None,
            })
        return items

    # ---------------------------------------------------------------------
    # Mock data generators – useful until real credentials are added.
    # ---------------------------------------------------------------------
    def _mock_amazon(self, keyword: str, limit: int) -> List[Dict]:
        return [
            {
                "product_name": f"Mock Amazon {keyword.title()} {i+1}",
                "brand": "MockBrand",
                "store_name": "Amazon",
                "price": 99.99 + i,
                "currency": "INR",
                "product_url": "https://www.amazon.in/dp/MOCKASIN",
                "image_url": "https://via.placeholder.com/150",
                "source_provider": "DataBlue",
                "last_updated": None,
            }
            for i in range(limit)
        ]

    def _mock_flipkart(self, keyword: str, limit: int) -> List[Dict]:
        return [
            {
                "product_name": f"Mock Flipkart {keyword.title()} {i+1}",
                "brand": "MockBrand",
                "store_name": "Flipkart",
                "price": 89.99 + i,
                "currency": "INR",
                "product_url": "https://www.flipkart.com/p/mockproduct",
                "image_url": "https://via.placeholder.com/150",
                "source_provider": "DataBlue",
                "last_updated": None,
            }
            for i in range(limit)
        ]
