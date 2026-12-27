import unittest
from datetime import date, datetime, timedelta
from decimal import Decimal
from services.ai_comparison_service import (
    compare_products,
    PRICE_STALENESS_DAYS
)

class AIComparisonServiceTests(unittest.TestCase):
    def setUp(self):
        self.today = datetime.now().date()
        self.fresh_date = (self.today - timedelta(days=5)).isoformat()
        self.stale_date = (self.today - timedelta(days=40)).isoformat()

    def test_cheapest_product_filters_stale_prices_mode_a(self):
        """Mode A (Same product): A stale low price should not be recommended over a fresh higher price."""
        products = [
            {
                "product_name": "iPhone 15",
                "store_name": "Stale Store",
                "current_price": 70000,
                "last_updated": self.stale_date
            },
            {
                "product_name": "iPhone 15",
                "store_name": "Fresh Store",
                "current_price": 75000,
                "last_updated": self.fresh_date
            }
        ]
        
        result = compare_products(products)
        rec = result["recommendations"].get("Cheapest Product")
        
        self.assertIsNotNone(rec)
        # Should pick Fresh Store (75000) even though Stale Store (70000) is numerically lower
        self.assertEqual(rec["store"], "Fresh Store")
        self.assertEqual(rec["current_price"], "₹75000.00")

    def test_cheapest_product_filters_stale_prices_mode_b(self):
        """Mode B (Different products): A stale low price should not be recommended over a fresh higher price."""
        products = [
            {
                "product_name": "Cheap Stale Phone",
                "store_name": "Retailer A",
                "current_price": 10000,
                "last_updated": self.stale_date,
                "category": "Smartphone"
            },
            {
                "product_name": "Pridier Fresh Phone",
                "store_name": "Retailer B",
                "current_price": 15000,
                "last_updated": self.fresh_date,
                "category": "Smartphone"
            }
        ]
        
        result = compare_products(products)
        rec = result["recommendations"].get("Cheapest Product")
        
        self.assertIsNotNone(rec)
        # Should pick Fresh Phone (15000)
        self.assertEqual(rec["product_name"], "Pridier Fresh Phone")
        self.assertEqual(rec["price"], "₹15000.00")

    def test_fallback_to_stale_if_no_fresh_prices(self):
        """If all prices are stale, it should still pick the cheapest among them."""
        products = [
            {
                "product_name": "Phone A",
                "store_name": "Store A",
                "current_price": 10000,
                "last_updated": self.stale_date
            },
            {
                "product_name": "Phone B",
                "store_name": "Store B",
                "current_price": 12000,
                "last_updated": self.stale_date
            }
        ]
        
        result = compare_products(products)
        rec = result["recommendations"].get("Cheapest Product")
        
        self.assertIsNotNone(rec)
            # Mode B uses "price" not "current_price" for the recommendation
            self.assertEqual(rec["price"], "₹10000.00")

    def test_price_age_calculation(self):
        """Verify the price rows include correct age and staleness flag."""
        products = [
            {
                "product_name": "P1",
                "store_name": "S1",
                "current_price": 100,
                "last_updated": self.fresh_date
            }
        ]
        # Need at least 2 products for compare_products to work
        products.append({
            "product_name": "P2",
            "store_name": "S2",
            "current_price": 200,
            "last_updated": self.stale_date
        })
        
        result = compare_products(products)
        price_rows = result["price_comparison"]
        
        p1_row = next(r for r in price_rows if r["store_name"] == "S1")
        p2_row = next(r for r in price_rows if r["store_name"] == "S2")
        
        self.assertEqual(p1_row["price_age_days"], 5)
        self.assertFalse(p1_row["price_is_stale"])
        
        self.assertEqual(p2_row["price_age_days"], 40)
        self.assertTrue(p2_row["price_is_stale"])

if __name__ == "__main__":
    unittest.main()
