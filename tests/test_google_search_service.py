import os
import unittest
from unittest.mock import patch
import requests

os.environ["SECRET_KEY"] = "test-only-pricemind-secret-key"

import app as application
from services.google_search_service import GoogleSearchConfigurationError, GoogleSearchError, GoogleSearchService


class GoogleSearchTests(unittest.TestCase):
    def test_site_search_forms_stay_inside_pricemind(self):
        response = application.app.test_client().get("/")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b'action="/search"', response.data)
        self.assertNotIn(b"google.com/search", response.data)

    def test_missing_credentials_raise_clear_configuration_error(self):
        with self.assertRaisesRegex(GoogleSearchConfigurationError, "GOOGLE_API_KEY"):
            GoogleSearchService(api_key="", search_engine_id="").search_products("phone")

    def test_google_results_prevent_data_blue_call(self):
        application._live_search_cache.clear()
        result = {"product_name": "Example Phone", "product_url": "https://shop.example/phone"}
        with patch.object(application, "GoogleSearchService") as google, \
             patch.object(application, "DataBlueService") as datablue:
            google.return_value.search_products.return_value = [result]
            products = application.get_live_products("google-first-test")
        datablue.assert_not_called()
        self.assertEqual(products[0]["search_provider"], "Google Search")

    def test_empty_google_results_trigger_data_blue_backup(self):
        application._live_search_cache.clear()
        with patch.object(application, "GoogleSearchService") as google, \
             patch.object(application, "DataBlueService") as datablue:
            google.return_value.search_products.return_value = []
            client = datablue.return_value
            client.search_amazon.return_value = [{"product_name": "Backup Phone"}]
            client.search_flipkart.return_value = []
            client.search_ajio.return_value = []
            products = application.get_live_products("google-empty-test")
        self.assertEqual(products[0]["search_provider"], "DataBlue Backup")
        client.search_amazon.assert_called_once()

    def test_explicit_relevance_fallback_skips_google(self):
        application._live_search_cache.clear()
        with patch.object(application, "GoogleSearchService") as google, \
             patch.object(application, "DataBlueService") as datablue:
            datablue.return_value.search_amazon.return_value = [{"product_name": "Fallback Phone"}]
            datablue.return_value.search_flipkart.return_value = []
            datablue.return_value.search_ajio.return_value = []
            results = application.get_live_products("irrelevant-test", force_datablue=True)
        google.assert_not_called()
        self.assertEqual(results[0]["search_provider"], "DataBlue Backup")

    @patch("services.google_search_service.requests.get")
    def test_google_timeout_is_reported_as_provider_failure(self, get):
        get.side_effect = requests.Timeout()
        service = GoogleSearchService(api_key="key", search_engine_id="engine")
        with self.assertRaisesRegex(GoogleSearchError, "timed out"):
            service.search_products("phone")

    @patch("services.google_search_service.requests.get")
    def test_google_server_error_is_reported_as_provider_failure(self, get):
        get.return_value.status_code = 503
        get.return_value.ok = False
        service = GoogleSearchService(api_key="key", search_engine_id="engine")
        with self.assertRaisesRegex(GoogleSearchError, "server error"):
            service.search_products("phone")

    @patch("services.google_search_service.requests.get")
    def test_google_discards_non_higher_or_unstructured_original_price(self, get):
        get.return_value.status_code = 200
        get.return_value.ok = True
        get.return_value.json.return_value = {
            "items": [
                {
                    "title": "Phone A",
                    "link": "https://www.amazon.in/dp/B000000001",
                    "snippet": "₹50,000",
                    "pagemap": {
                        "product": [{"price": "₹50,000", "highPrice": "₹45,000"}],
                    },
                },
                {
                    "title": "Phone B",
                    "link": "https://www.amazon.in/dp/B000000002",
                    "snippet": "₹50,000",
                    "pagemap": {
                        "product": [{"highPrice": "₹60,000"}],
                    },
                },
                {
                    "title": "Phone C",
                    "link": "https://www.amazon.in/dp/B000000003",
                    "snippet": "₹50,000",
                    "pagemap": {
                        "product": [{"price": "₹50,000", "highPrice": "₹60,000"}],
                    },
                },
            ]
        }
        items = GoogleSearchService(api_key="key", search_engine_id="engine").search_products("Phone")
        self.assertIsNone(items[0]["original_price"])
        self.assertIsNone(items[1]["original_price"])
        self.assertEqual(items[2]["original_price"], 60000.0)


if __name__ == "__main__":
    unittest.main()
