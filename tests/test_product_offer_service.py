import unittest
from unittest.mock import patch

from services.manual_price_service import ManualPriceError
from services import product_offer_service as offers


class ProductOfferServiceTests(unittest.TestCase):
    @patch.object(offers, "_data_blue_search")
    @patch.object(offers, "_search_google")
    @patch.object(offers, "_identify_product")
    def test_usable_google_offers_skip_datablue(self, identify, google, datablue):
        identity = {
            "product_name": "Samsung Galaxy S24 128GB",
            "brand": "Samsung",
            "product_url": "https://amazon.in/s24",
        }
        identify.return_value = (identity, "User supplied product name")
        google.return_value = [{
            "product_name": "Samsung Galaxy S24 128GB Smartphone",
            "store_name": "Flipkart",
            "product_url": "https://flipkart.com/s24",
            "price": 50000,
            "price_is_structured": True,
            "price_is_verified": True,
        }]

        result = offers.find_product_offers("https://amazon.in/s24", identity["product_name"])

        datablue.assert_not_called()
        self.assertEqual(result["provider"], "Google Search")
        self.assertEqual(result["lowest_price"]["price"], 50000)
        self.assertEqual(result["offers"][0]["purchase_label"], "Buy on Flipkart")

    @patch.object(offers, "_data_blue_search")
    @patch.object(offers, "_search_google", return_value=[])
    @patch.object(offers, "_identify_product")
    def test_data_blue_is_used_when_google_has_no_matching_offer(self, identify, _google, datablue):
        identity = {
            "product_name": "Samsung Galaxy S24 128GB",
            "brand": "Samsung",
            "product_url": "https://amazon.in/s24",
        }
        identify.return_value = (identity, "User supplied product name")
        datablue.return_value = [{
            "product_name": "Samsung Galaxy S24 128GB",
            "store_name": "Amazon",
            "product_url": "https://amazon.in/s24-offer",
            "price": 49000,
            "price_is_verified": True,
        }]

        result = offers.find_product_offers("https://amazon.in/s24", identity["product_name"])

        self.assertEqual(result["provider"], "DataBlue Backup")
        self.assertEqual(result["lowest_price"]["price"], 49000)
        self.assertEqual(result["offers"][0]["search_provider"], "DataBlue Backup")

    @patch.object(offers, "_data_blue_search", return_value=[])
    @patch.object(offers, "_search_google")
    @patch.object(offers, "_identify_product")
    def test_different_model_variant_is_not_compared(self, identify, google, _datablue):
        identity = {
            "product_name": "Samsung Galaxy S24 128GB",
            "product_url": "https://amazon.in/s24",
        }
        identify.return_value = (identity, "User supplied product name")
        google.return_value = [{
            "product_name": "Samsung Galaxy S24 256GB",
            "store_name": "Flipkart",
            "product_url": "https://flipkart.com/s24-256",
            "price": 50000,
        }]

        result = offers.find_product_offers("https://amazon.in/s24", identity["product_name"])

        self.assertFalse(any("256" in item["product_name"] for item in result["offers"]))

    def test_rejects_non_http_product_urls(self):
        with self.assertRaises(ManualPriceError):
            offers.find_product_offers("javascript:alert(1)")


if __name__ == "__main__":
    unittest.main()
