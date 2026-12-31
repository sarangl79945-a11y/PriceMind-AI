import unittest
from unittest.mock import MagicMock

from services.datablue_service import DataBlueService


class DataBlueServiceTests(unittest.TestCase):
    def _service_with_response(self, response):
        service = DataBlueService.__new__(DataBlueService)
        service.api_key = "test-key"
        service.client = MagicMock()
        service.client.data_api.return_value = response
        return service

    def test_normalizes_amazon_flipkart_and_ajio_original_prices(self):
        service = self._service_with_response({
            "data": {
                "products": [
                    {
                        "title": "Apple iPhone 15 128GB",
                        "brand": "Apple",
                        "price": "₹69,999",
                        "mrp": "₹79,900",
                        "url": "https://www.amazon.in/dp/B0CHX1W1XY",
                        "image_url": "https://images.example/amazon.jpg",
                        "availability": "In stock",
                    }
                ]
            }
        })
        amazon = service.search_amazon("iPhone 15")
        self.assertEqual(len(amazon), 1)
        self.assertEqual(amazon[0]["store_name"], "Amazon")
        self.assertEqual(amazon[0]["price"], 69999.0)
        self.assertEqual(amazon[0]["original_price"], 79900.0)
        self.assertEqual(amazon[0]["availability"], "In stock")

        service.client.data_api.return_value = {
            "data": [
                {
                    "title": "Apple iPhone 15 128GB",
                    "brand": "Apple",
                    "price_value": 68999,
                    "list_price": 79900,
                    "url": "https://www.flipkart.com/apple-iphone-15/p/123",
                    "image": "https://images.example/fk.jpg",
                }
            ]
        }
        flipkart = service.search_flipkart("iPhone 15")
        self.assertEqual(len(flipkart), 1)
        self.assertEqual(flipkart[0]["store_name"], "Flipkart")
        self.assertEqual(flipkart[0]["original_price"], 79900.0)

        service.client.data_api.return_value = {
            "data": {
                "products": [
                    {
                        "title": "Nike Running Shoes",
                        "brand": "Nike",
                        "price": "3999",
                        "original_price": "5995",
                        "url": "https://www.ajio.com/nike-shoes/p/123",
                        "image": "https://images.example/ajio.jpg",
                    }
                ]
            }
        }
        ajio = service.search_ajio("Nike Shoes")
        self.assertEqual(len(ajio), 1)
        self.assertEqual(ajio[0]["store_name"], "AJIO")
        self.assertEqual(ajio[0]["original_price"], 5995.0)

    def test_rejects_invalid_or_non_higher_original_price_across_retailers(self):
        for method_name in ("search_amazon", "search_flipkart", "search_ajio"):
            for bad_original in (None, 0, -100, "NaN", 5000, 4999):
                with self.subTest(method=method_name, bad_original=bad_original):
                    service = self._service_with_response({
                        "data": {
                            "products": [
                                {
                                    "title": "Example Item",
                                    "price": 5000,
                                    "original_price": bad_original,
                                    "url": "https://example.com/item",
                                }
                            ]
                        }
                    })
                    items = getattr(service, method_name)("Example Item")
                    self.assertEqual(len(items), 1)
                    self.assertIsNone(items[0]["original_price"])

    def test_skips_missing_titles_and_respects_raise_on_error(self):
        service = self._service_with_response({
            "data": {"products": [{"title": "  ", "price": 5000}]}
        })
        self.assertEqual(service.search_amazon("item"), [])
        self.assertEqual(service.search_flipkart("item"), [])
        self.assertEqual(service.search_ajio("item"), [])

        service.client.data_api.side_effect = RuntimeError("timeout")
        self.assertEqual(service.search_amazon("item"), [])
        with self.assertRaises(RuntimeError):
            service.search_amazon("item", raise_on_error=True)


if __name__ == "__main__":
    unittest.main()
