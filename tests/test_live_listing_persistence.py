import unittest
from datetime import date
from decimal import Decimal

from services.live_listing_persistence import (
    _tokens as _persistence_tokens,
    persist_live_listing_observations,
)


class _DatabaseState:
    def __init__(self, products=None, stores=None):
        self.products = list(products or [])
        self.stores = list(stores or [])
        self.offers = []
        self.observations = []
        self.run_id = 41
        self.run_keys = set()
        self.run_status = None
        self.next_product_id = max(
            (row["product_id"] for row in self.products), default=0
        ) + 1
        self.next_store_id = max((row["store_id"] for row in self.stores), default=0) + 1
        self.next_price_id = 1
        self.connections = []


class _Cursor:
    def __init__(self, state):
        self.state = state
        self.current = None
        self.lastrowid = None
        self.rowcount = 0
        self.statements = []

    def execute(self, sql, params=None):
        query = " ".join(sql.split())
        params = params or ()
        self.statements.append((query, params))
        self.current = None
        self.lastrowid = None
        self.rowcount = 0

        if query.startswith("INSERT INTO price_collection_runs"):
            self.state.run_keys.add(params[0])
        elif "SELECT collection_run_id FROM price_collection_runs" in query:
            self.current = {"collection_run_id": self.state.run_id}
        elif "FROM product_prices AS pp" in query:
            url = params[0]
            self.current = [
                {
                    "product_id": offer["product_id"],
                    "store_id": offer["store_id"],
                    "product_name": next(
                        row["product_name"] for row in self.state.products
                        if row["product_id"] == offer["product_id"]
                    ),
                    "brand": next(
                        row["brand"] for row in self.state.products
                        if row["product_id"] == offer["product_id"]
                    ),
                    "store_name": next(
                        row["store_name"] for row in self.state.stores
                        if row["store_id"] == offer["store_id"]
                    ),
                }
                for offer in self.state.offers if offer["product_url"] == url
            ]
        elif query.startswith("SELECT product_id, product_name, brand FROM products"):
            brand = params[0].casefold()
            self.current = [
                row for row in self.state.products
                if (row.get("brand") or "").casefold() == brand
            ]
        elif query.startswith("SELECT store_id FROM stores"):
            name = params[0].casefold()
            self.current = [
                row for row in self.state.stores
                if row["store_name"].casefold() == name
            ]
        elif query.startswith("SELECT price_id, product_url FROM product_prices"):
            product_id, store_id = params
            self.current = [
                row for row in self.state.offers
                if row["product_id"] == product_id and row["store_id"] == store_id
            ]
        elif query.startswith("SELECT price_id FROM product_prices"):
            url = params[0]
            self.current = next(
                ({"price_id": row["price_id"]} for row in self.state.offers
                 if row["product_url"] == url),
                None,
            )
        elif query.startswith("INSERT INTO products"):
            product_id = self.state.next_product_id
            self.state.next_product_id += 1
            self.state.products.append({
                "product_id": product_id,
                "product_name": params[0],
                "brand": params[1],
                "category": params[2],
                "image_url": params[3],
            })
            self.lastrowid = product_id
            self.rowcount = 1
        elif query.startswith("INSERT INTO stores"):
            store_id = self.state.next_store_id
            self.state.next_store_id += 1
            self.state.stores.append({
                "store_id": store_id,
                "store_name": params[0],
                "website_url": params[1],
            })
            self.lastrowid = store_id
            self.rowcount = 1
        elif query.startswith("INSERT INTO product_prices"):
            price_id = self.state.next_price_id
            self.state.next_price_id += 1
            self.state.offers.append({
                "price_id": price_id,
                "product_id": params[0],
                "store_id": params[1],
                "price": Decimal(params[2]),
                "original_price": Decimal(params[3]) if params[3] else None,
                "product_url": params[4],
            })
            self.lastrowid = price_id
            self.rowcount = 1
        elif query.startswith("UPDATE product_prices"):
            price, original_price, price_id = params
            offer = next(row for row in self.state.offers if row["price_id"] == price_id)
            offer["price"] = Decimal(price)
            offer["original_price"] = Decimal(original_price) if original_price else None
            self.rowcount = 1
        elif query.startswith("INSERT INTO price_history"):
            product_id, store_id, price, original_price, run_id = params
            if not any(
                row["collection_run_id"] == run_id
                and row["product_id"] == product_id
                and row["store_id"] == store_id
                for row in self.state.observations
            ):
                self.state.observations.append({
                    "product_id": product_id,
                    "store_id": store_id,
                    "price": Decimal(price),
                    "original_price": (
                        Decimal(original_price) if original_price else None
                    ),
                    "tracking_source": "automatic",
                    "collection_run_id": run_id,
                })
                self.rowcount = 1
        elif query.startswith("UPDATE price_collection_runs"):
            self.state.run_status = "completed"
            self.rowcount = 1

    def fetchone(self):
        if isinstance(self.current, list):
            return self.current[0] if self.current else None
        return self.current

    def fetchall(self):
        if isinstance(self.current, list):
            return self.current
        return [self.current] if self.current else []

    def close(self):
        pass


class _Connection:
    def __init__(self, state):
        self.cursor_instance = _Cursor(state)
        self.autocommit = None
        self.committed = False
        self.rolled_back = False
        self.closed = False
        state.connections.append(self)

    def cursor(self, dictionary=False):
        return self.cursor_instance

    def commit(self):
        self.committed = True

    def rollback(self):
        self.rolled_back = True

    def close(self):
        self.closed = True


def _listing(
    *,
    name="Apple iPhone 15 128GB",
    brand="Apple",
    store="Amazon",
    url="https://www.amazon.in/dp/iphone15-128",
    price=69999.50,
    provider="DataBlue",
    **extra,
):
    return {
        "product_name": name,
        "brand": brand,
        "store_name": store,
        "product_url": url,
        "price": price,
        "currency": "INR",
        "source_provider": provider,
        **extra,
    }


class LiveListingPersistenceTests(unittest.TestCase):
    def _persist(self, state, listings, query="iPhone 15"):
        return persist_live_listing_observations(
            listings,
            query,
            connection_factory=lambda: _Connection(state),
            observed_on=date(2026, 12, 10),
        )

    def test_persists_valid_price_with_canonical_retailer_and_collection_source(self):
        state = _DatabaseState()
        url = "https://www.amazon.in/dp/iphone15-128"

        persisted = self._persist(state, [_listing()])

        self.assertEqual(persisted, {url: 1})
        self.assertEqual(state.products[0]["product_name"], "Apple iPhone 15 128GB")
        self.assertEqual(state.stores[0]["store_name"], "Amazon")
        self.assertEqual(state.stores[0]["website_url"], "https://amazon.in")
        self.assertEqual(state.offers[0]["product_url"], url)
        self.assertEqual(state.offers[0]["price"], Decimal("69999.50"))
        self.assertEqual(state.observations[0]["tracking_source"], "automatic")
        self.assertEqual(state.observations[0]["collection_run_id"], state.run_id)
        self.assertEqual(state.run_keys, {"live-search-2026-12-10"})
        self.assertEqual(state.run_status, "completed")
        self.assertTrue(state.connections[0].committed)

    def test_persists_valid_original_price_with_automatic_observation(self):
        state = _DatabaseState()
        listing = _listing(original_price=79999.00)
        persisted = self._persist(state, [listing])

        self.assertEqual(persisted, {"https://www.amazon.in/dp/iphone15-128": 1})
        self.assertEqual(
            state.offers[0]["original_price"],
            Decimal("79999.00"),
        )
        self.assertEqual(
            state.observations[0]["original_price"],
            Decimal("79999.00"),
        )

    def test_missing_or_invalid_original_price_is_stored_as_null(self):
        for listing in (
            _listing(),
            _listing(original_price=69999.50),
            _listing(original_price=50000.00),
            _listing(original_price="NaN"),
        ):
            state = _DatabaseState()
            persisted = self._persist(state, [listing])
            if persisted:
                self.assertIsNone(state.offers[0]["original_price"])
                self.assertIsNone(state.observations[0]["original_price"])

    def test_reuses_exact_existing_product_and_separates_storage_variants(self):
        existing = {
            "product_id": 12,
            "product_name": "iPhone 15 128 GB",
            "brand": "Apple",
            "category": "Phone",
            "image_url": None,
        }
        state = _DatabaseState(products=[existing])
        persisted = self._persist(state, [_listing()])
        self.assertEqual(persisted, {"https://www.amazon.in/dp/iphone15-128": 12})
        self.assertEqual(len(state.products), 1)

        state = _DatabaseState(products=[existing])
        variant = _listing(
            name="Apple iPhone 15 256GB",
            url="https://www.amazon.in/dp/iphone15-256",
        )
        self._persist(state, [variant])
        self.assertEqual(len(state.products), 2)
        self.assertNotEqual(
            state.products[0]["product_id"], state.products[1]["product_id"]
        )

    def test_numeric_storage_units_normalize_without_merging_variants(self):
        self.assertEqual(_persistence_tokens("128 GB"), _persistence_tokens("128GB"))
        self.assertEqual(_persistence_tokens("256 GB"), _persistence_tokens("256GB"))
        self.assertNotEqual(_persistence_tokens("128GB"), _persistence_tokens("256GB"))

    def test_reuses_existing_flipkart_url_mapping_for_spacing_variant(self):
        url = "https://www.flipkart.com/apple-iphone-15-blue-128gb/p/itm123"
        state = _DatabaseState(
            products=[{
                "product_id": 12,
                "product_name": "iPhone 15 Blue 128 GB",
                "brand": "Apple",
                "category": "Phone",
                "image_url": None,
            }],
            stores=[{
                "store_id": 8,
                "store_name": "Flipkart",
                "website_url": "https://www.flipkart.com",
            }],
        )
        state.offers.append({
            "price_id": 15,
            "product_id": 12,
            "store_id": 8,
            "price": Decimal("67999.00"),
            "original_price": None,
            "product_url": url,
        })

        persisted = self._persist(
            state,
            [_listing(name="Apple iPhone 15 Blue 128GB", store="Flipkart", url=url)],
        )

        self.assertEqual(persisted, {url: 12})
        self.assertEqual(len(state.products), 1)
        self.assertEqual(len(state.offers), 1)
        self.assertEqual(state.observations[0]["product_id"], 12)

    def test_repeated_search_updates_current_price_without_duplicate_mapping_or_observation(self):
        state = _DatabaseState()
        first = self._persist(state, [_listing()])
        second = self._persist(state, [_listing(price=68999.00)])

        self.assertEqual(first, second)
        self.assertEqual(len(state.products), 1)
        self.assertEqual(len(state.stores), 1)
        self.assertEqual(len(state.offers), 1)
        self.assertEqual(state.offers[0]["price"], Decimal("68999.00"))
        self.assertEqual(len(state.observations), 1)
        self.assertEqual(state.observations[0]["price"], Decimal("69999.50"))
        self.assertEqual(len(state.run_keys), 1)
        self.assertEqual(len(state.connections), 2)
        self.assertTrue(all(connection.committed for connection in state.connections))

    def test_persists_structured_google_price_when_scheduled_retailer_is_supported(self):
        state = _DatabaseState()
        listing = _listing(
            provider="Google Search",
            price_is_structured=True,
        )

        persisted = self._persist(state, [listing])

        self.assertEqual(persisted, {"https://www.amazon.in/dp/iphone15-128": 1})
        self.assertEqual(len(state.observations), 1)

    def test_rejects_retailer_mismatch_and_untrusted_or_invalid_prices_before_database_access(self):
        invalid_listings = [
            _listing(store="Flipkart", price=69999),
            _listing(price=None),
            _listing(price=0),
            _listing(price=-1),
            _listing(price=0.001),
            _listing(price="NaN"),
            _listing(price=100000000),
            _listing(price=69999, currency="USD"),
            _listing(store="Croma", url="https://www.croma.com/example", price=69999),
            _listing(provider="Google Search", price_is_structured=False),
        ]
        for listing in invalid_listings:
            with self.subTest(listing=listing):
                state = _DatabaseState()
                self.assertEqual(self._persist(state, [listing]), {})
                self.assertEqual(state.connections, [])
                self.assertEqual(state.products, [])

    def test_rejects_ambiguous_or_insufficient_identity_and_competing_retailer_urls(self):
        state = _DatabaseState()
        unsafe = [
            _listing(name="Apple iPhone", price=50000),
            _listing(brand="", price=50000),
            _listing(
                provider="Google Search",
                price_is_structured=False,
                price=69999,
            ),
        ]
        self.assertEqual(self._persist(state, unsafe), {})
        self.assertEqual(state.connections, [])
        self.assertEqual(self._persist(state, [_listing()], query="iPhone"), {})
        self.assertEqual(state.connections, [])

        competing = [
            _listing(),
            _listing(url="https://www.amazon.in/dp/iphone15-128-refurbished"),
        ]
        self.assertEqual(self._persist(state, competing), {})
        self.assertEqual(state.connections, [])

    def test_rejects_existing_product_url_mapped_to_another_variant_or_retailer(self):
        state = _DatabaseState(
            products=[{
                "product_id": 7,
                "product_name": "iPhone 15 Pro 128GB",
                "brand": "Apple",
                "category": "Phone",
                "image_url": None,
            }],
            stores=[{"store_id": 2, "store_name": "Amazon", "website_url": "https://amazon.in"}],
        )
        state.offers.append({
            "price_id": 4,
            "product_id": 7,
            "store_id": 2,
            "price": Decimal("80000"),
            "original_price": None,
            "product_url": "https://www.amazon.in/dp/iphone15-128",
        })

        self.assertEqual(self._persist(state, [_listing()]), {})
        self.assertEqual(state.products[0]["product_name"], "iPhone 15 Pro 128GB")
        self.assertEqual(state.offers[0]["price"], Decimal("80000"))
        self.assertEqual(state.observations, [])


if __name__ == "__main__":
    unittest.main()
