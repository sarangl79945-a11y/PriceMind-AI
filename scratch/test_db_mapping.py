"""scratch/test_db_mapping.py
Unit tests for the pure‑Python DB mapper (services/db_mapper.py).
Only uses mock data – no DB connection.
"""

import sys, os
PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.append(PROJECT_ROOT)

import unittest
from decimal import Decimal, InvalidOperation
from services.db_mapper import (
    map_normalized_result,
    MappedProduct,
    VALID_RETAILERS,
    product_lookup_key,
)

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.append(PROJECT_ROOT)

import unittest
from services.db_mapper import map_normalized_result, MappedProduct, VALID_RETAILERS

# Helper to build a minimal valid result dict
def make_valid_result(**overrides):
    base = {
        "product_name": "Mock Smartphone",
        "brand": "MockBrand",
        "store_name": "Amazon",
        "price": 99.99,
        "product_url": "https://www.amazon.in/dp/MOCKASIN",
        "image_url": "https://via.placeholder.com/150",
    }
    base.update(overrides)
    return base

class TestDbMapper(unittest.TestCase):
    def test_valid_mapping(self):
        result = make_valid_result()
        mapped = map_normalized_result(result)
        self.assertIsInstance(mapped, MappedProduct)
        self.assertEqual(mapped.store_name, "Amazon")
        self.assertEqual(mapped.product_name, "Mock Smartphone")
        self.assertEqual(mapped.brand, "MockBrand")
        self.assertEqual(mapped.price, Decimal('99.99'))
        self.assertEqual(mapped.product_url, "https://www.amazon.in/dp/MOCKASIN")
        self.assertEqual(mapped.image_url, "https://via.placeholder.com/150")

        result = make_valid_result()
        mapped = map_normalized_result(result)
        self.assertIsInstance(mapped, MappedProduct)
        self.assertEqual(mapped.store_name, "Amazon")
        self.assertEqual(mapped.product_name, "Mock Smartphone")
        self.assertEqual(mapped.brand, "MockBrand")
        self.assertEqual(mapped.price, Decimal('99.99'))
        self.assertEqual(mapped.product_url, "https://www.amazon.in/dp/MOCKASIN")
        self.assertEqual(mapped.image_url, "https://via.placeholder.com/150")

    def test_missing_product_name(self):
        result = make_valid_result(product_name="   ")
        with self.assertRaises(ValueError) as ctx:
            map_normalized_result(result)
        self.assertIn("Product name must be a non‑empty string", str(ctx.exception))

    def test_invalid_price(self):
        result = make_valid_result(price="not-a-number")
        with self.assertRaises(ValueError) as ctx:
            map_normalized_result(result)
        self.assertIn("Price 'not-a-number' is not a valid number", str(ctx.exception))

    def test_negative_price(self):
        result = make_valid_result(price="-5")
        with self.assertRaises(ValueError) as ctx:
            map_normalized_result(result)
        self.assertIn("Price must be non‑negative", str(ctx.exception))

    def test_boolean_price(self):
        result = make_valid_result(price=True)
        with self.assertRaises(ValueError) as ctx:
            map_normalized_result(result)
        self.assertIn("Price must be a numeric value, not boolean", str(ctx.exception))

    def test_nan_infinity_price(self):
        import math
        for bad in [float('nan'), float('inf'), float('-inf')]:
            result = make_valid_result(price=bad)
            with self.assertRaises(ValueError) as ctx:
                map_normalized_result(result)
            self.assertIn("Price must be a finite number", str(ctx.exception))

    def test_decimal_price(self):
        from decimal import Decimal
        result = make_valid_result(price=Decimal('123.45'))
        mapped = map_normalized_result(result)
        self.assertEqual(mapped.price, Decimal('123.45'))

    def test_product_lookup_key_equivalence(self):
        # Same name/brand with different whitespace/casing produce same key
        key1 = product_lookup_key('  Mock Phone ', 'MockBrand')
        key2 = product_lookup_key('mock phone', 'mockbrand')
        self.assertEqual(key1, key2)

    def test_product_lookup_key_different_brand(self):
        key1 = product_lookup_key('Mock Phone', 'BrandA')
        key2 = product_lookup_key('Mock Phone', 'BrandB')
        self.assertNotEqual(key1, key2)

        result = make_valid_result(price="not-a-number")
        with self.assertRaises(ValueError) as ctx:
            map_normalized_result(result)
        self.assertIn("Price 'not-a-number' is not a valid number", str(ctx.exception))

    def test_negative_price(self):
        result = make_valid_result(price="-5")
        with self.assertRaises(ValueError) as ctx:
            map_normalized_result(result)
        self.assertIn("Price must be non‑negative", str(ctx.exception))

    def test_missing_store_name(self):
        result = make_valid_result(store_name="   ")
        with self.assertRaises(ValueError) as ctx:
            map_normalized_result(result)
        self.assertIn("Store name must be provided", str(ctx.exception))

    def test_provider_name_rejected(self):
        # Provider names are not in VALID_RETAILERS set
        result = make_valid_result(store_name="DataBlue")
        with self.assertRaises(ValueError) as ctx:
            map_normalized_result(result)
        self.assertIn("is not a recognised retailer", str(ctx.exception))

    def test_duplicate_lookup_key(self):
        # Two results that differ only by retailer – same product name & brand
        r1 = make_valid_result(store_name="Amazon")
        r2 = make_valid_result(store_name="Flipkart")
        m1 = map_normalized_result(r1)
        m2 = map_normalized_result(r2)
        # The lookup key for a product is (product_name, brand)
        key1 = (m1.product_name.lower(), (m1.brand or "").lower())
        key2 = (m2.product_name.lower(), (m2.brand or "").lower())
        self.assertEqual(key1, key2)

if __name__ == "__main__":
    unittest.main()
