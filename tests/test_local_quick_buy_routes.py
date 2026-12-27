import os
import unittest
from unittest.mock import patch

os.environ["SECRET_KEY"] = "test-only-pricemind-secret-key"

import app as application


class LocalQuickBuyRouteTests(unittest.TestCase):
    def setUp(self):
        application.app.config["TESTING"] = True
        self.client = application.app.test_client()
        self.products_patcher = patch(
            "app.search_product_catalog",
            return_value=[{
                "product_id": 17,
                "product_name": "Example Phone 128 GB",
                "brand": "Example",
            }],
        )
        self.search_products = self.products_patcher.start()
        self.owned_shop_patcher = patch("app.get_owned_shop", return_value=None)
        self.get_owned_shop = self.owned_shop_patcher.start()
        self.dashboard_patcher = patch("app.get_shop_dashboard")
        self.get_shop_dashboard = self.dashboard_patcher.start()
        self.public_shop_patcher = patch("app.get_public_shop", return_value=None)
        self.get_public_shop = self.public_shop_patcher.start()

    def tearDown(self):
        self.products_patcher.stop()
        self.owned_shop_patcher.stop()
        self.dashboard_patcher.stop()
        self.public_shop_patcher.stop()

    def _login_as(self, user_id=12):
        with self.client.session_transaction() as session:
            session["user_id"] = user_id
            session["username"] = "shop-user"
            session["_local_shop_csrf_token"] = "test-csrf-token"

    def test_customer_can_search_catalog_and_forward_area_filter(self):
        response = self.client.get(
            "/local-quick-buy?product_query=Example%20Phone&local_location=Central"
        )
        page = response.get_data(as_text=True)

        self.assertEqual(response.status_code, 200)
        self.assertIn("Example Phone 128 GB", page)
        self.assertIn("Compare local shops", page)
        self.assertIn('name="local_location" value="Central"', page)
        self.search_products.assert_called_once_with("Example Phone")

    def test_local_search_requests_geolocation_only_after_button_click(self):
        response = self.client.get("/local-quick-buy?product_query=Phone")
        page = response.get_data(as_text=True)

        self.assertEqual(response.status_code, 200)
        self.assertIn('data-geolocate', page)
        self.assertIn("local_quick_buy.js", page)
        self.assertIn("Browser location is requested only", page)

    def test_shop_management_requires_login(self):
        response = self.client.get("/shop/dashboard")
        self.assertEqual(response.status_code, 302)
        self.assertIn("/login", response.headers["Location"])

    def test_authenticated_customer_without_shop_cannot_access_dashboard(self):
        self._login_as()
        self.get_shop_dashboard.side_effect = PermissionError("not a shop owner")

        response = self.client.get("/shop/dashboard")

        self.assertEqual(response.status_code, 403)
        self.get_shop_dashboard.assert_called_once_with(12)

    def test_registered_owner_sees_only_dashboard_data_returned_for_account(self):
        self._login_as()
        self.get_shop_dashboard.return_value = {
            "shop": {
                "shop_id": 4,
                "shop_name": "Owner's Shop",
                "is_active": True,
            },
            "inventory": [],
            "products": [],
        }

        response = self.client.get("/shop/dashboard")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Owner&#39;s Shop", response.data)
        self.get_shop_dashboard.assert_called_once_with(12)

    def test_authenticated_user_can_open_shop_registration_not_management(self):
        self._login_as()
        response = self.client.get("/shop/register")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Register your shop", response.data)
        self.get_owned_shop.assert_called_once_with(12)

    @patch("app.register_shop", return_value=31)
    def test_shop_registration_creates_shop_for_authenticated_account(self, register):
        self._login_as()
        response = self.client.post("/shop/register", data={
            "local_shop_csrf_token": "test-csrf-token",
            "shop_name": "Corner Electronics",
            "address_line": "1 Market Road",
            "city": "Example City",
            "postal_code": "123456",
            "contact_phone": "1234567890",
        })

        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.headers["Location"].endswith("/shop/dashboard"))
        register.assert_called_once()
        self.assertEqual(register.call_args.args[0], 12)

    @patch("app.register_shop")
    def test_shop_registration_rejects_missing_csrf_token(self, register):
        self._login_as()
        response = self.client.post("/shop/register", data={
            "shop_name": "Corner Electronics",
            "address_line": "1 Market Road",
            "city": "Example City",
            "postal_code": "123456",
            "contact_phone": "1234567890",
        })

        self.assertEqual(response.status_code, 400)
        register.assert_not_called()

    @patch("app.upsert_shop_inventory")
    def test_inventory_update_is_sent_with_authenticated_owner_and_selected_product(self, update):
        self._login_as()
        response = self.client.post("/shop/inventory", data={
            "local_shop_csrf_token": "test-csrf-token",
            "shop_id": "4",
            "product_id": "17",
            "local_price": "125.50",
            "stock_status": "in_stock",
            "stock_quantity": "2",
        })

        self.assertEqual(response.status_code, 302)
        update.assert_called_once()
        self.assertEqual(update.call_args.args[:3], (12, "4", "17"))

    def test_public_shop_route_returns_not_found_for_unlisted_shop(self):
        response = self.client.get("/local-shops/999")

        self.assertEqual(response.status_code, 404)
        self.get_public_shop.assert_called_once_with(999)


if __name__ == "__main__":
    unittest.main()
