import json
import unittest

from services.telegram_offer_parser import parse_message, parse_messages, to_json


class TelegramOfferParserTests(unittest.TestCase):
    def test_single_product_with_price_and_url(self):
        offer = parse_message({"id": 10, "message": "Nike Air Shoes - Rs. 2,499 https://www.amazon.in/dp/example"})[0]
        self.assertEqual(offer["price"], 2499.0)
        self.assertEqual(offer["product_url"], "https://www.amazon.in/dp/example")
        self.assertEqual(offer["retailer_name"], "Amazon")
        self.assertEqual(offer["telegram_message_id"], 10)

    def test_multiple_products_in_one_message(self):
        offers = parse_message({"message": "Nike Shoes Rs. 2,499 https://amazon.in/shoe\nPuma Tee Rs. 999 https://myntra.com/tee"})
        self.assertEqual(len(offers), 2)
        self.assertEqual([offer["price"] for offer in offers], [2499.0, 999.0])
        self.assertEqual([offer["retailer_name"] for offer in offers], ["Amazon", "Myntra"])

    def test_multiple_retailer_links_stay_with_one_product(self):
        offers = parse_message({"message": "Smart watch Rs. 1,999 https://amazon.in/watch https://ajio.com/watch"})
        self.assertEqual(len(offers), 1)
        self.assertEqual(offers[0]["product_url"], "https://amazon.in/watch")
        self.assertEqual(offers[0]["other_product_urls"], ["https://ajio.com/watch"])

    def test_general_discount_is_not_split_per_link(self):
        offers = parse_message({"message": "Up to 80% Off on selected styles https://myntra.com https://ajio.com"})
        self.assertEqual(len(offers), 1)
        self.assertEqual(offers[0]["offer_type"], "general_discount")
        self.assertEqual(offers[0]["discount_percentage"], 80)
        self.assertIsNone(offers[0]["price"])

    def test_retailers_amazon_myntra_ajio(self):
        for retailer, url in (("Amazon", "amazon.in"), ("Myntra", "myntra.com"), ("AJIO", "ajio.com")):
            with self.subTest(retailer=retailer):
                result = parse_message({"message": f"Item Rs. 100 https://{url}/item"})[0]
                self.assertEqual(result["retailer_name"], retailer)

    def test_messages_without_price_and_without_product_link(self):
        result = parse_message({"message": "Cotton casual shirt available today"})[0]
        self.assertIsNone(result["price"])
        self.assertIsNone(result["product_url"])
        self.assertEqual(result["product_name"], "Cotton casual shirt available today")

    def test_missing_information_is_none_and_json_serializes(self):
        result = parse_message({"id": 7, "message": "Up to 80% off", "has_image": False})[0]
        for key in ("brand", "price", "original_price", "product_url", "retailer_name"):
            self.assertIsNone(result[key])
        self.assertFalse(result["image_available"])
        self.assertEqual(result["original_message"], "Up to 80% off")
        self.assertEqual(json.loads(to_json([{"id": 7, "message": "Up to 80% off"}]))[0]["discount_percentage"], 80)
        self.assertEqual(len(parse_messages([{"message": "Up to 80% off"}])), 1)


if __name__ == "__main__":
    unittest.main()
