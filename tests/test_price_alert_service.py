"""Tests for price_alert_service and Flask price alert routes."""

import os
import sys
import unittest
from decimal import Decimal
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import app
from services.price_alert_service import (
    PriceAlertError,
    create_price_alert,
    delete_price_alert,
    evaluate_alerts_for_product,
    list_user_alerts,
)


class TestPriceAlertService(unittest.TestCase):
    def test_create_price_alert_rejects_invalid_price(self):
        for bad_price in [None, "", "abc", "0", "-100", True]:
            with self.subTest(bad_price=bad_price):
                with self.assertRaises(PriceAlertError):
                    create_price_alert(1, 10, bad_price)

    @patch("services.price_alert_service.get_db_connection")
    def test_create_price_alert_prevents_duplicate(self, mock_get_conn):
        mock_conn = MagicMock()
        mock_cursor = MagicMock()
        mock_cursor.fetchone.return_value = {
            "alert_id": 7,
            "user_id": 1,
            "product_id": 10,
            "target_price": Decimal("49999.00"),
            "is_active": True,
        }
        mock_conn.cursor.return_value = mock_cursor
        mock_get_conn.return_value = mock_conn

        result = create_price_alert(1, 10, "49999")
        self.assertFalse(result["created"])
        self.assertEqual(result["alert"]["alert_id"], 7)

    @patch("services.price_alert_service.get_db_connection")
    def test_create_price_alert_inserts_new(self, mock_get_conn):
        mock_conn = MagicMock()
        mock_cursor = MagicMock()
        mock_cursor.fetchone.return_value = None
        mock_cursor.lastrowid = 12
        mock_conn.cursor.return_value = mock_cursor
        mock_get_conn.return_value = mock_conn

        result = create_price_alert(1, 10, "45000.50")
        self.assertTrue(result["created"])
        self.assertEqual(result["alert"]["alert_id"], 12)
        self.assertEqual(result["alert"]["target_price"], Decimal("45000.50"))
        mock_conn.commit.assert_called_once()

    @patch("services.price_alert_service.get_db_connection")
    def test_evaluate_alerts_for_product_marks_triggered_inactive(self, mock_get_conn):
        mock_conn = MagicMock()
        mock_cursor = MagicMock()
        mock_cursor.fetchall.return_value = [
            {"alert_id": 3, "user_id": 1, "product_id": 10, "target_price": Decimal("50000.00")}
        ]
        mock_conn.cursor.return_value = mock_cursor
        mock_get_conn.return_value = mock_conn

        triggered = evaluate_alerts_for_product(10, 48999)
        self.assertEqual(len(triggered), 1)
        self.assertEqual(triggered[0]["alert_id"], 3)
        mock_conn.commit.assert_called_once()

    @patch("services.price_alert_service.get_db_connection")
    def test_delete_price_alert_checks_ownership(self, mock_get_conn):
        mock_conn = MagicMock()
        mock_cursor = MagicMock()
        mock_cursor.rowcount = 1
        mock_conn.cursor.return_value = mock_cursor
        mock_get_conn.return_value = mock_conn

        self.assertTrue(delete_price_alert(1, 5))
        mock_conn.commit.assert_called_once()

    @patch("services.price_alert_service.get_db_connection")
    def test_list_user_alerts_sets_triggered_flag(self, mock_get_conn):
        mock_conn = MagicMock()
        mock_cursor = MagicMock()
        mock_cursor.fetchall.return_value = [
            {
                "alert_id": 1,
                "user_id": 1,
                "product_id": 10,
                "target_price": Decimal("50000.00"),
                "is_active": True,
                "product_name": "iPhone 15",
                "current_lowest_price": Decimal("48999.00"),
            }
        ]
        mock_conn.cursor.return_value = mock_cursor
        mock_get_conn.return_value = mock_conn

        alerts = list_user_alerts(1)
        self.assertEqual(len(alerts), 1)
        self.assertTrue(alerts[0]["is_triggered_now"])


class TestPriceAlertRoutes(unittest.TestCase):
    def setUp(self):
        app.config["TESTING"] = True
        self.client = app.test_client()

    def test_create_alert_requires_login(self):
        resp = self.client.post("/alerts/create", data={"product_id": "10", "target_price": "45000"})
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/login", resp.location)

    @patch("app.create_price_alert")
    def test_create_alert_authenticated(self, mock_create):
        mock_create.return_value = {"created": True, "alert": {"alert_id": 1}}
        with self.client.session_transaction() as sess:
            sess["user_id"] = 1
            sess["username"] = "sarang"

        resp = self.client.post(
            "/alerts/create",
            data={"product_id": "10", "target_price": "45000"},
        )
        self.assertEqual(resp.status_code, 302)
        mock_create.assert_called_once_with(1, 10, "45000")

    @patch("app.delete_price_alert", return_value=True)
    def test_delete_alert_authenticated(self, mock_delete):
        with self.client.session_transaction() as sess:
            sess["user_id"] = 1
            sess["username"] = "sarang"

        resp = self.client.post("/alerts/5/delete")
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/dashboard", resp.location)
        mock_delete.assert_called_once_with(1, 5)


if __name__ == "__main__":
    unittest.main()
