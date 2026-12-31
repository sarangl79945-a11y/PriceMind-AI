
import os
import re
import logging
from decimal import Decimal, InvalidOperation
from typing import List, Dict, Any

from dotenv import load_dotenv

load_dotenv()
logger = logging.getLogger(__name__)


class DataBlueService:
    """Search Amazon, Flipkart, and AJIO using DataBlue product APIs."""

    def __init__(self):
        self.api_key = os.getenv("DATABLUE_API_KEY")
        self.client = None

        if not self.api_key:
            logger.error("DataBlue API key is not configured.")
            return

        try:
            from datablue import DataBlue

            self.client = DataBlue(
                api_key=self.api_key,
                timeout=12.0,
                max_retries=1,
            )

        except Exception:
            logger.error("Could not initialize DataBlue client")

    # ---------------------------------------------------------
    # Amazon search
    # ---------------------------------------------------------
    def search_amazon(
        self, keyword: str, limit: int = 5, *, raise_on_error: bool = False
    ) -> List[Dict]:

        if not self.client or not keyword.strip():
            return []

        try:
            response = self.client.data_api(
                "amazon/products",
                query=keyword.strip(),
                domain="amazon.in",
                num_results=limit,
            )

            products = self._extract_products(response)

            return [
                item
                for product in products
                if (item := self._normalize_amazon(product)) is not None
            ]

        except Exception:
            logger.error("DataBlue Amazon search failed")
            if raise_on_error:
                raise
            return []

    # ---------------------------------------------------------
    # Flipkart search
    # ---------------------------------------------------------
    def search_flipkart(
        self, keyword: str, limit: int = 5, *, raise_on_error: bool = False
    ) -> List[Dict]:

        if not self.client or not keyword.strip():
            return []

        try:
            response = self.client.data_api(
                "flipkart/products",
                query=keyword.strip(),
                num_results=limit,
            )

            products = self._extract_products(response)

            return [
                item
                for product in products
                if (item := self._normalize_flipkart(product)) is not None
            ]

        except Exception:
            logger.error("DataBlue Flipkart search failed")
            if raise_on_error:
                raise
            return []

    # ---------------------------------------------------------
    # AJIO search
    # ---------------------------------------------------------
    def search_ajio(
        self, keyword: str, limit: int = 5, *, raise_on_error: bool = False
    ) -> List[Dict]:

        if not self.client or not keyword.strip():
            return []

        try:
            response = self.client.data_api(
                "ajio/products",
                query=keyword.strip(),
                domain="ajio.com",
                num_results=limit,
            )
            products = self._extract_products(response)
            return [
                item
                for product in products
                if (item := self._normalize_ajio(product)) is not None
            ]
        except Exception:
            # Keep API error details out of the page and logs; fail softly.
            logger.error("DataBlue AJIO search failed; continuing without AJIO results.")
            if raise_on_error:
                raise
            return []

    # ---------------------------------------------------------
    # Extract product list from API response
    # ---------------------------------------------------------
    @staticmethod
    def _extract_products(response: Any) -> List[Dict]:

        if not isinstance(response, dict):
            return []

        data = response.get("data", response)

        if isinstance(data, dict):
            products = data.get("products", [])
        elif isinstance(data, list):
            products = data
        else:
            products = []

        if not isinstance(products, list):
            return []

        return [
            product
            for product in products
            if isinstance(product, dict)
        ]

    # ---------------------------------------------------------
    # Convert price to a numeric INR value
    # ---------------------------------------------------------
    @staticmethod
    def _parse_price(value: Any):

        if value is None or isinstance(value, bool):
            return None

        try:
            if isinstance(value, (int, float, Decimal)):
                price = Decimal(str(value))
            else:
                # Handles values such as ₹76,990 or INR 76,990
                cleaned = re.sub(
                    r"[^0-9.]",
                    "",
                    str(value).replace(",", "")
                )

                if not cleaned:
                    return None

                price = Decimal(cleaned)

            if not price.is_finite() or price <= 0:
                return None

            return float(price.quantize(Decimal("0.01")))

        except (InvalidOperation, ValueError, TypeError):
            return None

    # ---------------------------------------------------------
    # Normalize original/MRP price helper
    # ---------------------------------------------------------
    def _extract_valid_original_price(self, product: Dict, selling_price: float):
        original_price = self._parse_price(
            product.get("original_price")
            or product.get("list_price")
            or product.get("mrp")
        )
        if original_price is not None and original_price <= selling_price:
            return None
        return original_price

    # ---------------------------------------------------------
    # Normalize Amazon product
    # ---------------------------------------------------------
    def _normalize_amazon(self, product: Dict):

        title = product.get("title")
        price = self._parse_price(product.get("price"))

        if not title or not str(title).strip() or price is None:
            return None
        original_price = self._extract_valid_original_price(product, price)

        return {
            "product_name": str(title).strip(),
            "brand": product.get("brand"),
            "store_name": "Amazon",
            "price": price,
            "original_price": original_price,
            "currency": product.get("currency", "INR"),
            "product_url": product.get("url"),
            "image_url": product.get("image_url"),
            "availability": product.get("availability"),
            "source_provider": "DataBlue",
            "last_updated": None,
        }

    # ---------------------------------------------------------
    # Normalize Flipkart product
    # ---------------------------------------------------------
    def _normalize_flipkart(self, product: Dict):

        title = product.get("title")

        # Flipkart API provides price_value as a numeric price.
        price_value = product.get(
            "price_value",
            product.get("price")
        )

        price = self._parse_price(price_value)

        if not title or not str(title).strip() or price is None:
            return None
        original_price = self._extract_valid_original_price(product, price)

        return {
            "product_name": str(title).strip(),
            "brand": product.get("brand"),
            "store_name": "Flipkart",
            "price": price,
            "original_price": original_price,
            "currency": product.get("currency", "INR"),
            "product_url": product.get("url"),
            "image_url": (
                product.get("image")
                or product.get("image_url")
            ),
            "availability": product.get("availability"),
            "source_provider": "DataBlue",
            "last_updated": None,
        }

    # ---------------------------------------------------------
    # Normalize AJIO product
    # ---------------------------------------------------------
    def _normalize_ajio(self, product: Dict):
        title = product.get("title") or product.get("product_name")
        price = self._parse_price(
            product.get("price_value", product.get("price"))
        )
        if not title or not str(title).strip() or price is None:
            return None
        original_price = self._extract_valid_original_price(product, price)
        return {
            "product_name": str(title).strip(),
            "brand": product.get("brand"),
            "store_name": "AJIO",
            "price": price,
            "original_price": original_price,
            "currency": product.get("currency", "INR"),
            "product_url": product.get("url") or product.get("product_url"),
            "image_url": product.get("image_url") or product.get("image"),
            "availability": product.get("availability"),
            "source_provider": "DataBlue",
            "last_updated": None,
        }
