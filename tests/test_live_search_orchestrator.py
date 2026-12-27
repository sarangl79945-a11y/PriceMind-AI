import unittest
from threading import Lock
from unittest.mock import MagicMock

from services.google_search_service import GoogleSearchError
from services.live_search_orchestrator import (
    fetch_live_products,
    get_provider_health_snapshot,
    reset_provider_health,
)


class LiveSearchOrchestratorTests(unittest.TestCase):
    def setUp(self):
        reset_provider_health()

    def test_caches_results_and_tracks_health_metrics(self):
        cache = {}
        lock = Lock()
        google = MagicMock()
        google.search_products.return_value = [
            {"product_name": "Phone X", "product_url": "https://amazon.in/dp/1", "price": 50000}
        ]
        datablue = MagicMock()

        first = fetch_live_products(
            "Phone X",
            google_service_factory=lambda: google,
            datablue_service_factory=lambda: datablue,
            cache=cache,
            cache_lock=lock,
        )
        second = fetch_live_products(
            "  phone   x ",
            google_service_factory=lambda: google,
            datablue_service_factory=lambda: datablue,
            cache=cache,
            cache_lock=lock,
        )

        self.assertEqual(len(first), 1)
        self.assertEqual(len(second), 1)
        self.assertIsNotNone(first[0]["last_updated"])
        google.search_products.assert_called_once()
        snapshot = get_provider_health_snapshot()
        self.assertEqual(snapshot["cache"]["hits"], 1)
        self.assertEqual(snapshot["cache"]["misses"], 1)
        self.assertEqual(snapshot["providers"]["google_search"]["successes"], 1)

    def test_quota_error_triggers_cooldown_and_falls_back_to_datablue(self):
        cache = {}
        lock = Lock()
        google = MagicMock()
        google.search_products.side_effect = GoogleSearchError("Google Custom Search rate limit reached")
        datablue = MagicMock()
        datablue.search_amazon.return_value = [
            {"product_name": "Phone Y", "product_url": "https://amazon.in/dp/2", "price": 45000}
        ]
        datablue.search_flipkart.return_value = []
        datablue.search_ajio.return_value = []

        results = fetch_live_products(
            "Phone Y",
            google_service_factory=lambda: google,
            datablue_service_factory=lambda: datablue,
            cache=cache,
            cache_lock=lock,
        )
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["search_provider"], "DataBlue Backup")

        # Subsequent search with different query skips Google during cooldown
        fetch_live_products(
            "Phone Z",
            google_service_factory=lambda: google,
            datablue_service_factory=lambda: datablue,
            cache=cache,
            cache_lock=lock,
        )
        google.search_products.assert_called_once()
        snapshot = get_provider_health_snapshot()
        self.assertEqual(snapshot["providers"]["google_search"]["status"], "quota_cooldown")
        self.assertGreater(snapshot["providers"]["google_search"]["cooldown_seconds_remaining"], 0)


if __name__ == "__main__":
    unittest.main()
