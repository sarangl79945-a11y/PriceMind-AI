import os
import json
import time
from typing import List, Dict

# Try to import the Antigravity MCP client. If not available, we will stay in mock mode.
try:
    from google.antigravity.mcp import MCPClient  # type: ignore
    _MCP_AVAILABLE = True
except Exception:
    _MCP_AVAILABLE = False

class PriceInIndiaService:
    """Simple wrapper for the PriceInIndia MCP server.

    The real server is accessed via the Model Context Protocol (MCP).
    If the Antigravity MCP client library is installed, we will attempt a
    request; otherwise we fall back to deterministic mock data.
    """

    def __init__(self):
        self.endpoint = "https://mcp.priceinindia.website/mcp"
        self.client = MCPClient(self.endpoint) if _MCP_AVAILABLE else None

    def search(self, keyword: str, limit: int = 5) -> List[Dict]:
        """Return a list of product dictionaries for *keyword*.

        In mock mode the result contains alternating Amazon and Flipkart entries
        so you can see how downstream code would handle multiple stores.
        """
        if self.client:
            try:
                payload = {
                    "jsonrpc": "2.0",
                    "method": "search",
                    "params": {"query": keyword, "limit": limit},
                    "id": int(time.time()),
                }
                raw = self.client.request(payload)
                items = raw.get("result", {}).get("items", [])
                return [self._normalize(item) for item in items]
            except Exception as e:
                print(f"PriceInIndia MCP call failed ({e}), using mock data")
        # Mock fallback ----------------------------------------------------
        return self._mock(keyword, limit)

    def _normalize(self, raw_item: Dict) -> Dict:
        return {
            "product_name": raw_item.get("title"),
            "brand": raw_item.get("brand"),
            "store_name": raw_item.get("store_name"),
            "price": raw_item.get("price"),
            "currency": raw_item.get("currency", "INR"),
            "product_url": raw_item.get("url"),
            "image_url": raw_item.get("image"),
            "source_provider": "PriceInIndia",
            "last_updated": None,
        }

    def _mock(self, keyword: str, limit: int) -> List[Dict]:
        results = []
        for i in range(limit):
            if i % 2 == 0:
                store = "Amazon"
                url = "https://www.amazon.in/dp/MOCKASIN"
            else:
                store = "Flipkart"
                url = "https://www.flipkart.com/p/mockproduct"
            results.append({
                "product_name": f"Mock {store} {keyword.title()} {i+1}",
                "brand": "MockBrand",
                "store_name": store,
                "price": 79.99 + i,
                "currency": "INR",
                "product_url": url,
                "image_url": "https://via.placeholder.com/150",
                "source_provider": "PriceInIndia",
                "last_updated": None,
            })
        return results
