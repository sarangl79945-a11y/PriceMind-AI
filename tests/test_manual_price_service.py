import json
import os
import unittest
from unittest.mock import MagicMock, patch

os.environ["SECRET_KEY"] = "test-only-pricemind-secret-key"

import app as application
import migrate_manual_prices
from services import manual_price_service as manual_prices


class ManualPriceServiceTests(unittest.TestCase):
    def test_url_validation_normalizes_host_and_drops_fragment(self):
        self.assertEqual(
            manual_prices.normalize_product_url(
                "HTTPS://WWW.Example.com/item/1?color=blue#details"
            ),
            "https://www.example.com/item/1?color=blue",
        )

    def test_invalid_url_is_rejected(self):
        with self.assertRaises(manual_prices.ManualPriceError):
            manual_prices.normalize_product_url("javascript:alert(1)")

    def test_json_ld_product_and_offer_are_parsed(self):
        data = {
            "@type": "Product",
            "name": "Example Phone 128GB",
            "brand": {"name": "Example"},
            "image": ["https://shop.example/image.jpg"],
            "offers": {
                "@type": "Offer",
                "price": "49999.00",
                "priceSpecification": {
                    "price": "54999.00",
                    "priceType": "https://schema.org/StrikethroughPrice",
                },
            },
        }
        html = (
            '<script type="application/ld+json">'
            + json.dumps(data)
            + "</script>"
        )
        details = manual_prices.parse_product_json_ld(html)
        self.assertEqual(details["product_name"], "Example Phone 128GB")
        self.assertEqual(details["brand"], "Example")
        self.assertEqual(details["price"], "49999.00")
        self.assertEqual(details["original_price"], "54999.00")

    def test_price_must_be_positive_and_present(self):
        self.assertEqual(manual_prices.parse_price("₹49,999"), manual_prices.Decimal("49999.00"))
        with self.assertRaises(manual_prices.ManualPriceError):
            manual_prices.parse_price(0)
        with self.assertRaises(manual_prices.ManualPriceError):
            manual_prices.parse_price(None)

    def test_named_retailers_are_manual_only_without_authorization(self):
        for url in (
            "https://www.amazon.in/dp/example",
            "https://www.flipkart.com/item/example",
            "https://www.ajio.com/p/example",
        ):
            with self.subTest(url=url):
                with patch.object(manual_prices.requests, "get") as request:
                    with self.assertRaises(manual_prices.ManualPriceError):
                        manual_prices.fetch_product_details(url, "Example product")
                    request.assert_not_called()

    def test_blocked_page_returns_manual_fallback_message(self):
        robots_response = MagicMock(status_code=404)
        robots_response.__enter__.return_value = robots_response
        blocked_response = MagicMock(status_code=403)
        blocked_response.__enter__.return_value = blocked_response
        manual_prices._last_host_request.clear()

        with patch.object(manual_prices, "AUTO_FETCH_ALLOWED_HOSTS", {"shop.example"}):
            with patch.object(
                manual_prices.requests,
                "get",
                side_effect=[robots_response, blocked_response],
            ):
                with self.assertRaisesRegex(
                    manual_prices.ManualPriceError, "blocked or rate-limited"
                ):
                    manual_prices.fetch_product_details(
                        "https://shop.example/item/1", "Example item"
                    )

    def test_readding_same_url_updates_instead_of_inserting_duplicate(self):
        connection = MagicMock()
        cursor = connection.cursor.return_value
        cursor.fetchone.return_value = {
            "price_id": 7,
            "product_id": 3,
            "store_id": 2,
        }

        with patch.object(manual_prices, "get_db_connection", return_value=connection):
            saved = manual_prices.save_product_price(
                product_name="Example Phone",
                product_url="https://amazon.in/dp/example",
                price="49999",
                store_name="Amazon",
                price_source="manual",
            )

        self.assertTrue(saved["duplicate_url"])
        self.assertEqual(saved["price_id"], 7)
        sql_statements = [call.args[0] for call in cursor.execute.call_args_list]
        self.assertFalse(any("INSERT INTO products" in sql for sql in sql_statements))
        self.assertFalse(any("INSERT INTO product_prices" in sql for sql in sql_statements))
        history_insert = next(
            sql for sql in sql_statements if "INSERT INTO price_history" in sql
        )
        self.assertIn("tracking_source", history_insert)
        self.assertIn("'manual'", history_insert)
        connection.commit.assert_called_once()

    def test_original_price_only_change_records_history_while_identical_update_skips(self):
        connection = MagicMock()
        cursor = connection.cursor.return_value
        cursor.fetchone.return_value = {
            "price_id": 7,
            "product_id": 3,
            "store_id": 2,
            "price": manual_prices.Decimal("49999.00"),
            "original_price": manual_prices.Decimal("54999.00"),
        }

        with patch.object(manual_prices, "get_db_connection", return_value=connection):
            manual_prices.save_product_price(
                product_name="Example Phone",
                product_url="https://amazon.in/dp/example",
                price="49999.00",
                original_price="59999.00",
                store_name="Amazon",
                price_source="manual",
            )
        sql_statements = [call.args[0] for call in cursor.execute.call_args_list]
        self.assertTrue(any("INSERT INTO price_history" in sql for sql in sql_statements))

        cursor.execute.reset_mock()
        with patch.object(manual_prices, "get_db_connection", return_value=connection):
            manual_prices.save_product_price(
                product_name="Example Phone",
                product_url="https://amazon.in/dp/example",
                price="49999.00",
                original_price="59999.00",
                store_name="Amazon",
                price_source="manual",
            )
        sql_statements = [call.args[0] for call in cursor.execute.call_args_list]
        self.assertTrue(any("INSERT INTO price_history" in sql for sql in sql_statements))

        cursor.execute.reset_mock()
        with patch.object(manual_prices, "get_db_connection", return_value=connection):
            manual_prices.save_product_price(
                product_name="Example Phone",
                product_url="https://amazon.in/dp/example",
                price="49999.00",
                original_price="54999.00",
                store_name="Amazon",
                price_source="manual",
            )
        sql_statements = [call.args[0] for call in cursor.execute.call_args_list]
        self.assertFalse(any("INSERT INTO price_history" in sql for sql in sql_statements))

    def test_invalid_or_lower_original_price_is_cleared_before_saving(self):
        connection = MagicMock()
        cursor = connection.cursor.return_value
        cursor.fetchone.return_value = {
            "price_id": 7,
            "product_id": 3,
            "store_id": 2,
            "price": manual_prices.Decimal("40000.00"),
            "original_price": None,
        }

        with patch.object(manual_prices, "get_db_connection", return_value=connection):
            manual_prices.save_product_price(
                product_name="Example Phone",
                product_url="https://amazon.in/dp/example",
                price="49999.00",
                original_price="45000.00",
                store_name="Amazon",
                price_source="manual",
            )
        history_call = next(
            call for call in cursor.execute.call_args_list
            if "INSERT INTO price_history" in call.args[0]
        )
        self.assertIsNone(history_call.args[1][3])


class ManualPriceRouteTests(unittest.TestCase):
    def setUp(self):
        application.app.config["TESTING"] = True
        self.client = application.app.test_client()

    def test_home_separates_name_only_search_from_manual_tracking(self):
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        page = response.data.decode("utf-8")
        self.assertIn("Find Offers", page)
        self.assertIn('id="manual-product-url" name="product_url"', page)
        self.assertIn('id="product-search-form"', page)
        self.assertIn('id="manual-price-tracking"', page)
        self.assertLess(page.index('id="product-search-form"'), page.index('id="manual-price-tracking"'))
        self.assertNotIn('id="backup-product-search"', page)
        self.assertEqual(page.count("Search for a product (e.g. iPhone 15, Galaxy S24)..."), 1)

    @patch("app.find_product_offers", return_value={"offers": [], "provider": "Google Search"})
    def test_offer_finder_api_returns_json_without_redirect(self, _offers):
        response = self.client.post(
            "/api/find-offers",
            json={"product_url": "https://amazon.in/dp/example", "product_name": "Example phone"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["provider"], "Google Search")

    @patch("app.save_product_without_price", return_value={"product_id": 8, "duplicate": False})
    @patch("app.list_saved_prices", return_value=[])
    @patch("app.fetch_product_details")
    def test_add_product_without_retailer_url_saves_catalog_item(self, fetch, _list, save):
        response = self.client.post(
            "/manual-products",
            data={
                "action": "add",
                "product_name": "Example Phone",
                "product_url": "",
                "image_url": "https://images.example/phone.jpg",
                "brand": "Example",
            },
            follow_redirects=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Product added to your product list", response.data)
        save.assert_called_once_with(
            product_name="Example Phone",
            image_url="https://images.example/phone.jpg",
            brand="Example",
        )
        fetch.assert_not_called()

    @patch("app.get_live_products", return_value=[{
        "product_name": "Example Phone", "image_url": "https://images.example/phone.jpg",
        "price": 123.0, "store_name": "Example Store", "search_provider": "Google Search",
    }])
    def test_add_product_search_api_returns_internal_picker_results(self, _search):
        response = self.client.post("/api/product-search", json={"query": "Example Phone"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["provider"], "Google Search")
        self.assertEqual(response.get_json()["products"][0]["product_name"], "Example Phone")

    @patch("app.list_saved_prices", return_value=[])
    @patch("app.fetch_product_details", side_effect=manual_prices.ManualPriceError(
        "The retailer blocked or rate-limited this request. Enter the current price manually."
    ))
    def test_blocked_retailer_shows_manual_price_form(self, _fetch, _list):
        response = self.client.post(
            "/manual-products",
            data={
                "action": "add",
                "product_name": "Example Phone",
                "product_url": "https://amazon.in/dp/example",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Enter the current price manually", response.data)
        self.assertIn(b"Save Manual Price", response.data)

    @patch("app.list_saved_prices", return_value=[])
    def test_invalid_url_shows_error_without_crashing(self, _list):
        response = self.client.post(
            "/manual-products",
            data={
                "action": "add",
                "product_name": "Example Phone",
                "product_url": "file:///etc/passwd",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Use a full http:// or https://", response.data)

    @patch("app.list_saved_prices", return_value=[])
    def test_missing_manual_price_shows_validation_error(self, _list):
        response = self.client.post(
            "/manual-products",
            data={
                "action": "manual_add",
                "product_name": "Example Phone",
                "product_url": "https://amazon.in/dp/example",
                "price": "",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Enter a valid price greater than zero", response.data)

    @patch("app.list_saved_prices", return_value=[])
    @patch("app.save_product_price", return_value={"duplicate_url": False})
    @patch(
        "app.fetch_product_details",
        return_value={
            "product_name": "Example Phone",
            "brand": "Example",
            "price": manual_prices.Decimal("49999.00"),
            "original_price": None,
            "image_url": None,
            "store_name": "Example Shop",
        },
    )
    def test_add_product_url_saves_extracted_price(self, _fetch, save, _list):
        response = self.client.post(
            "/manual-products",
            data={
                "action": "add",
                "product_name": "Example Phone",
                "product_url": "https://shop.example/item/1",
            },
            follow_redirects=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Product price was extracted and saved", response.data)
        self.assertEqual(save.call_args.kwargs["price_source"], "automatic")

    @patch("app.list_saved_prices", return_value=[])
    @patch("app.get_saved_price", return_value={
        "price_id": 4,
        "product_name": "Example Phone",
        "product_url": "https://amazon.in/dp/example",
        "store_name": "Amazon",
        "price": manual_prices.Decimal("51000.00"),
        "original_price": None,
        "brand": "Example",
        "image_url": None,
    })
    @patch("app.save_product_price", return_value={"duplicate_url": True})
    def test_manual_refresh_updates_saved_price(self, save, _get, _list):
        response = self.client.post(
            "/manual-products",
            data={
                "action": "manual_refresh",
                "price_id": "4",
                "price": "49999.50",
            },
            follow_redirects=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Manual price updated", response.data)
        self.assertEqual(save.call_args.kwargs["price_source"], "manual")
        self.assertEqual(save.call_args.kwargs["price"], manual_prices.Decimal("49999.50"))

    @patch("app.list_saved_prices", return_value=[])
    @patch("app.save_product_price", return_value={"duplicate_url": False})
    def test_manual_add_saves_with_manual_source(self, save, _list):
        response = self.client.post(
            "/manual-products",
            data={
                "action": "manual_add",
                "product_name": "Example Phone",
                "product_url": "https://amazon.in/dp/example",
                "price": "49999.50",
            },
            follow_redirects=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"manually entered price", response.data)
        self.assertEqual(save.call_args.kwargs["price_source"], "manual")

    @patch("app.list_saved_prices", return_value=[{
        "price_id": 4,
        "product_name": "Example Phone",
        "store_name": "Amazon",
        "price": manual_prices.Decimal("49999.00"),
        "price_source": "manual",
        "last_updated": "2026-12-01 12:00",
        "product_url": "https://amazon.in/dp/example",
    }])
    def test_saved_price_is_labelled_manually_entered(self, _list):
        response = self.client.get("/manual-products")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Manually entered", response.data)


class ManualPriceMigrationTests(unittest.TestCase):
    @patch("migrate_manual_prices.get_db_connection")
    def test_migration_stops_before_changes_when_urls_are_duplicated(self, get_db):
        connection = get_db.return_value
        cursor = connection.cursor.return_value
        cursor.fetchone.return_value = {"duplicate_groups": 2}

        with self.assertRaisesRegex(RuntimeError, "2 duplicate product URL"):
            migrate_manual_prices.migrate()

        self.assertEqual(cursor.execute.call_count, 1)
        connection.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
