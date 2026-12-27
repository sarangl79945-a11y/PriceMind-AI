import unittest
from datetime import datetime, timedelta
from decimal import Decimal

from services.local_quick_buy_service import (
    calculate_distance_km,
    compare_local_price,
    find_local_shop_listings,
    register_shop,
    stock_availability,
    update_shop_details,
    upsert_shop_inventory,
)


NOW = datetime(2026, 4, 12, 12, 0, 0)


class FakeCursor:
    def __init__(self, *, rows=None, one=None, ones=None, lastrowid=41):
        self.rows = rows or []
        self.one = one
        self.ones = list(ones or [])
        self.lastrowid = lastrowid
        self.calls = []
        self.closed = False

    def execute(self, query, parameters=None):
        self.calls.append((query, parameters))

    def fetchall(self):
        return self.rows

    def fetchone(self):
        if self.ones:
            return self.ones.pop(0)
        return self.one

    def close(self):
        self.closed = True


class FakeConnection:
    def __init__(self, cursor):
        self.fake_cursor = cursor
        self.autocommit = True
        self.committed = False
        self.rolled_back = False
        self.closed = False

    def cursor(self, **_kwargs):
        return self.fake_cursor

    def commit(self):
        self.committed = True

    def rollback(self):
        self.rolled_back = True

    def close(self):
        self.closed = True


def _listing(shop_id, price, latitude, longitude, quantity, status="in_stock"):
    return {
        "shop_id": shop_id,
        "shop_name": f"Shop {shop_id}",
        "address_line": "1 Market Road",
        "area": "Central",
        "city": "Example City",
        "state": "Example State",
        "postal_code": "123456",
        "contact_phone": "1234567890",
        "contact_email": None,
        "latitude": latitude,
        "longitude": longitude,
        "product_id": 17,
        "product_name": "Example Phone 128 GB",
        "brand": "Example",
        "inventory_id": shop_id + 100,
        "local_price": Decimal(str(price)),
        "stock_quantity": quantity,
        "stock_status": status,
        "stock_verified_at": NOW,
    }


class LocalListingServiceTests(unittest.TestCase):
    def _search(self, rows, **kwargs):
        cursor = FakeCursor(rows=rows)
        connection = FakeConnection(cursor)
        results = find_local_shop_listings(
            17,
            as_of=NOW,
            connection_factory=lambda: connection,
            **kwargs,
        )
        return results, cursor, connection

    def test_exact_product_matches_sort_by_price_or_distance_and_compare_online(self):
        rows = [
            _listing(1, 110, 0, 0.1, 2),
            _listing(2, 90, 0, 1, 10),
        ]
        by_price, cursor, connection = self._search(
            rows,
            customer_lat=0,
            customer_lon=0,
            sort_by="price",
            online_lowest_price=100,
        )
        by_distance, _, _ = self._search(
            rows,
            customer_lat=0,
            customer_lon=0,
            sort_by="distance",
            online_lowest_price=100,
        )

        self.assertEqual([item["shop_id"] for item in by_price], [2, 1])
        self.assertEqual([item["shop_id"] for item in by_distance], [1, 2])
        self.assertEqual(by_price[0]["price_difference"], Decimal("-10.00"))
        self.assertEqual(by_distance[0]["price_difference"], Decimal("10.00"))
        self.assertEqual(by_distance[0]["stock_label"], "Limited stock")
        self.assertEqual(cursor.calls[0][1][0], 17)
        self.assertIn("i.product_id = %s", cursor.calls[0][0])
        self.assertTrue(connection.closed)

    def test_area_filter_escapes_wildcards_and_missing_location_uses_price_order(self):
        rows = [
            _listing(1, 150, 0, 0, 5),
            _listing(2, 120, None, None, 5),
        ]
        results, cursor, _ = self._search(
            rows, location="North_100%", sort_by="distance"
        )
        sql, params = cursor.calls[0]

        self.assertIn("s.postal_code LIKE %s", sql)
        self.assertNotIn("LIMIT 100", sql)
        self.assertEqual(params[1], r"%North\_100\%%")
        self.assertEqual([item["shop_id"] for item in results], [2, 1])
        self.assertIsNone(results[0]["distance_km"])
        self.assertIsNone(results[0]["price_difference"])

    def test_invalid_prices_are_not_displayed(self):
        rows = [
            _listing(1, 0, 0, 0, 1),
            _listing(2, -10, 0, 0, 1),
            _listing(3, 10, 0, 0, 1),
        ]
        results, _, _ = self._search(rows)

        self.assertEqual([item["shop_id"] for item in results], [3])

    def test_partial_or_out_of_range_customer_coordinates_are_rejected(self):
        with self.assertRaises(ValueError):
            self._search([], customer_lat=12, customer_lon=None)
        with self.assertRaises(ValueError):
            self._search([], customer_lat=91, customer_lon=0)

    def test_distance_uses_coordinates_and_rejects_invalid_values(self):
        self.assertAlmostEqual(calculate_distance_km(0, 0, 0, 1), 111.2, places=1)
        self.assertIsNone(calculate_distance_km(91, 0, 0, 1))
        self.assertIsNone(calculate_distance_km(None, None, 0, 1))

    def test_stock_labels_distinguish_current_and_stale_observations(self):
        self.assertEqual(
            stock_availability("in_stock", 3, NOW, as_of=NOW + timedelta(hours=48)),
            "Limited stock",
        )
        self.assertEqual(
            stock_availability("in_stock", 10, NOW, as_of=NOW + timedelta(hours=48, seconds=1)),
            "Stock status not recently verified",
        )
        self.assertEqual(stock_availability("out_of_stock", 0, NOW, as_of=NOW), "Out of stock")
        self.assertEqual(
            stock_availability("in_stock", 1, None, as_of=NOW),
            "Stock status not recently verified",
        )
        self.assertEqual(
            stock_availability("unknown", None, NOW, as_of=NOW),
            "Stock status not recently verified",
        )
        self.assertEqual(
            stock_availability("in_stock", True, NOW, as_of=NOW),
            "Stock status not recently verified",
        )

    def test_comparison_requires_two_valid_positive_prices(self):
        self.assertEqual(compare_local_price("12.50", "10.00"), Decimal("2.50"))
        self.assertIsNone(compare_local_price("0", "10"))
        self.assertIsNone(compare_local_price("10", None))


class ShopInventoryAuthorizationTests(unittest.TestCase):
    def test_registration_associates_shop_with_authenticated_owner(self):
        cursor = FakeCursor(ones=[None])
        connection = FakeConnection(cursor)

        shop_id = register_shop(
            9,
            {
                "shop_name": "Corner Electronics",
                "address_line": "1 Market Road",
                "city": "Example City",
                "postal_code": "123456",
                "contact_phone": "1234567890",
                "contact_email": "owner@example.test",
                "latitude": "12.5",
                "longitude": "77.6",
            },
            connection_factory=lambda: connection,
        )

        self.assertEqual(shop_id, 41)
        self.assertIn("owner_user_id", cursor.calls[1][0])
        self.assertEqual(cursor.calls[1][1][0], 9)
        self.assertEqual(cursor.calls[1][1][-2:], (12.5, 77.6))
        self.assertTrue(connection.committed)

    def test_registration_rejects_duplicate_shop_and_invalid_coordinates(self):
        cursor = FakeCursor(ones=[{"shop_id": 4}])
        connection = FakeConnection(cursor)

        with self.assertRaises(ValueError):
            register_shop(
                9,
                {
                    "shop_name": "Another Shop",
                    "address_line": "1 Market Road",
                    "city": "Example City",
                    "postal_code": "123456",
                    "contact_phone": "1234567890",
                },
                connection_factory=lambda: connection,
            )
        self.assertTrue(connection.rolled_back)
        self.assertEqual(len(cursor.calls), 1)

        with self.assertRaises(ValueError):
            register_shop(
                9,
                {
                    "shop_name": "Another Shop",
                    "address_line": "1 Market Road",
                    "city": "Example City",
                    "postal_code": "123456",
                    "contact_phone": "1234567890",
                    "latitude": "12.5",
                },
                connection_factory=lambda: self.fail("database must not be accessed"),
            )

    def test_shop_details_update_locks_and_scopes_shop_by_owner(self):
        cursor = FakeCursor(ones=[{"shop_id": 4}])
        connection = FakeConnection(cursor)

        update_shop_details(
            9,
            4,
            {
                "shop_name": "Corner Electronics",
                "address_line": "1 Market Road",
                "city": "Example City",
                "postal_code": "123456",
                "contact_phone": "1234567890",
                "is_active": "1",
            },
            connection_factory=lambda: connection,
        )

        self.assertEqual(cursor.calls[0][1], (4, 9))
        self.assertIn("owner_user_id = %s", cursor.calls[1][0])
        self.assertEqual(cursor.calls[1][1][-1], 9)
        self.assertTrue(connection.committed)

    def test_inventory_upsert_is_owner_scoped_and_uses_existing_product_id(self):
        cursor = FakeCursor(ones=[{"shop_id": 4}, {"product_id": 17}])
        connection = FakeConnection(cursor)

        upsert_shop_inventory(
            9,
            4,
            17,
            {"local_price": "125.50", "stock_status": "in_stock", "stock_quantity": "2"},
            connection_factory=lambda: connection,
        )

        self.assertIn("owner_user_id = %s FOR UPDATE", cursor.calls[0][0])
        self.assertEqual(cursor.calls[0][1], (4, 9))
        self.assertIn("ON DUPLICATE KEY UPDATE", cursor.calls[2][0])
        self.assertEqual(cursor.calls[2][1][:5], (4, 17, "125.50", 2, "in_stock"))
        self.assertIsNotNone(cursor.calls[2][1][5])
        self.assertTrue(connection.committed)
        self.assertFalse(connection.rolled_back)

    def test_inventory_cannot_be_modified_without_shop_ownership(self):
        cursor = FakeCursor(ones=[None])
        connection = FakeConnection(cursor)

        with self.assertRaises(PermissionError):
            upsert_shop_inventory(
                9, 4, 17,
                {"local_price": "125.50", "stock_status": "in_stock", "stock_quantity": 2},
                connection_factory=lambda: connection,
            )

        self.assertTrue(connection.rolled_back)
        self.assertFalse(connection.committed)
        self.assertEqual(len(cursor.calls), 1)

    def test_inventory_rejects_invalid_price_and_inconsistent_stock(self):
        with self.assertRaises(ValueError):
            upsert_shop_inventory(
                9, 4, 17,
                {"local_price": "0", "stock_status": "unknown", "stock_quantity": ""},
                connection_factory=lambda: self.fail("database must not be accessed"),
            )
        with self.assertRaises(ValueError):
            upsert_shop_inventory(
                9, 4, 17,
                {"local_price": "10", "stock_status": "out_of_stock", "stock_quantity": "2"},
                connection_factory=lambda: self.fail("database must not be accessed"),
            )


if __name__ == "__main__":
    unittest.main()
