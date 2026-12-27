"""Tests for Market Intelligence, AI Market Analysis, and Hybrid Price Prediction."""

import os
import sys
import unittest
from decimal import Decimal
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import app
from services.ai_market_analysis_service import (
    analyze_market_intelligence,
    validate_ai_analysis_payload,
)
from services.hybrid_price_prediction_service import generate_hybrid_predictions
from services.market_intelligence_service import (
    classify_signal,
    collect_market_intelligence,
    score_relevance,
)


class TestMarketIntelligenceEngine(unittest.TestCase):
    def test_collect_market_intelligence_deduplicates_and_filters_irrelevant(self):
        fake_items = [
            {
                "title": "Apple iPhone 15 price drop in Flipkart Big Billion Days sale",
                "source_name": "Gadgets360",
                "source_url": "https://example.com/iphone-sale",
            },
            {
                "title": "Duplicate Apple iPhone 15 sale link",
                "source_name": "Gadgets360",
                "source_url": "https://example.com/iphone-sale",
            },
            {
                "title": "Unrelated weather forecast for Mumbai",
                "source_name": "News",
                "source_url": "https://example.com/weather",
            },
        ]
        records = collect_market_intelligence(1, "Apple iPhone 15", fetcher=lambda _: fake_items)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["signal_category"], "sale")
        self.assertGreaterEqual(records[0]["relevance_score"], 0.25)

    def test_deterministic_fallback_when_no_api_key(self):
        records = [
            {
                "title": "Apple iPhone 15 Diwali sale discount announced",
                "source_name": "Gadgets360",
                "source_url": "https://example.com/1",
                "signal_category": "sale",
                "reliability_score": 0.85,
            },
            {
                "title": "iPhone 16 launch expected to cut iPhone 15 price",
                "source_name": "91Mobiles",
                "source_url": "https://example.com/2",
                "signal_category": "launch",
                "reliability_score": 0.80,
            },
        ]
        analysis = analyze_market_intelligence(1, "Apple iPhone 15", records, api_key="")
        self.assertEqual(analysis["provider_used"], "deterministic_fallback")
        self.assertEqual(analysis["predicted_direction"], "decrease")

    def test_validate_ai_analysis_payload_handles_invalid_fields(self):
        validated = validate_ai_analysis_payload(
            {"predicted_direction": "bogus", "confidence_score": 5.0, "recommended_horizon": 99},
            product_id=10,
        )
        self.assertEqual(validated["predicted_direction"], "insufficient")
        self.assertEqual(validated["confidence_score"], 1.0)
        self.assertEqual(validated["recommended_horizon"], 7)

    def test_hybrid_predictions_insufficient_data_without_history_or_evidence(self):
        preds = generate_hybrid_predictions(1, current_price=None, historical_forecasts=None, market_analysis=None, records_count=0)
        self.assertEqual(len(preds), 3)
        for p in preds:
            self.assertEqual(p["prediction_origin"], "insufficient")
            self.assertEqual(p["recommendation"], "INSUFFICIENT DATA")

    def test_hybrid_predictions_market_estimate_wait_on_decrease(self):
        analysis = {"predicted_direction": "decrease", "confidence_score": 0.70, "influencing_factors": ["Sale"]}
        preds = generate_hybrid_predictions(1, current_price=Decimal("69999.00"), market_analysis=analysis, records_count=3)
        self.assertEqual(preds[0]["prediction_origin"], "market_estimate")
        self.assertEqual(preds[1]["recommendation"], "WAIT")

    @patch("app.collect_market_intelligence", return_value=[])
    @patch("app.get_db_connection")
    def test_api_market_intelligence_route(self, mock_get_conn, _mock_collect):
        mock_conn = MagicMock()
        mock_cursor = MagicMock()
        mock_cursor.fetchone.side_effect = [
            {"product_id": 1, "product_name": "Apple iPhone 15"},
            {"current_price": Decimal("69999.00")},
        ]
        mock_conn.cursor.return_value = mock_cursor
        mock_get_conn.return_value = mock_conn

        app.config["TESTING"] = True
        client = app.test_client()
        resp = client.get("/api/products/1/market-intelligence")
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(data["product_id"], 1)
        self.assertEqual(len(data["predictions"]), 3)


if __name__ == "__main__":
    unittest.main()
