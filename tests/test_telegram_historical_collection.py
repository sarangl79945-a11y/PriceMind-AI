"""Unit tests for historical and incremental LootScanner collection."""

import asyncio
import os
import sqlite3
import sys
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from services.telegram_offer_service import (
    FloodWaitError,
    collect_incremental_messages,
    dry_run_date_range_collection,
    dry_run_historical_collection,
    fetch_historical_messages,
    get_channel_checkpoint,
    get_last_ingested_message_id,
    update_channel_checkpoint,
)


def _sqlite_db():
    conn = sqlite3.connect(":memory:")
    conn.execute(
        """CREATE TABLE telegram_offers (
            telegram_offer_id INTEGER PRIMARY KEY AUTOINCREMENT,
            telegram_message_id INTEGER NOT NULL,
            offer_index INTEGER NOT NULL,
            product_name TEXT,
            price REAL,
            original_price REAL,
            retailer_name TEXT,
            product_url TEXT,
            additional_retailer_urls TEXT NOT NULL,
            original_message TEXT NOT NULL,
            message_date TEXT,
            image_available INTEGER,
            offer_type TEXT,
            image_url TEXT,
            UNIQUE(telegram_message_id, offer_index)
        )"""
    )
    return conn


def _msg(msg_id, text):
    return SimpleNamespace(
        id=msg_id,
        message=text,
        date=datetime(2026, 12, 12, 10, 0, tzinfo=timezone.utc),
        photo=None,
        document=None,
        entities=[],
    )


class TestTelegramHistoricalCollection(unittest.TestCase):
    def test_paginated_historical_collection_and_idempotent_rerun(self):
        conn = _sqlite_db()
        batch1 = [
            _msg(104, "Apple iPhone 15 128GB at ₹69,999 https://www.flipkart.com/iphone-15"),
            _msg(103, "Samsung Galaxy S24 at ₹59,999 https://www.amazon.in/dp/B0001"),
        ]
        batch2 = [
            _msg(102, "No offer text here"),
        ]

        client = SimpleNamespace(get_messages=AsyncMock(side_effect=[batch1, batch2]))
        summary = asyncio.run(
            fetch_historical_messages(client, "@lootscanner", conn, batch_size=2, max_messages=4)
        )
        self.assertEqual(summary["batches"], 2)
        self.assertEqual(summary["messages_fetched"], 3)
        self.assertEqual(summary["last_message_id"], 102)
        self.assertEqual(get_last_ingested_message_id(conn), 104)

        # Rerun same messages: should remain idempotent (no duplicate rows)
        count_before = conn.execute("SELECT COUNT(*) FROM telegram_offers").fetchone()[0]
        client2 = SimpleNamespace(get_messages=AsyncMock(side_effect=[batch1, batch2]))
        asyncio.run(
            fetch_historical_messages(client2, "@lootscanner", conn, batch_size=2, max_messages=4)
        )
        count_after = conn.execute("SELECT COUNT(*) FROM telegram_offers").fetchone()[0]
        self.assertEqual(count_before, count_after)

    def test_incremental_collection_passes_min_id(self):
        conn = _sqlite_db()
        conn.execute(
            """INSERT INTO telegram_offers
               (telegram_message_id, offer_index, additional_retailer_urls, original_message)
               VALUES (104, 0, '[]', 'old')"""
        )
        conn.commit()

        new_batch = [_msg(105, "Sony WH-1000XM5 at ₹24,990 https://www.amazon.in/dp/B0002")]
        client = SimpleNamespace(get_messages=AsyncMock(return_value=new_batch))
        summary = asyncio.run(
            collect_incremental_messages(client, "@lootscanner", conn, batch_size=50, max_messages=50)
        )
        self.assertEqual(summary["messages_fetched"], 1)
        client.get_messages.assert_awaited_once_with("@lootscanner", limit=50, min_id=104)

    def test_flood_wait_exceeding_cap_stops_cleanly(self):
        conn = _sqlite_db()
        err = FloodWaitError(request=None, capture=120)
        client = SimpleNamespace(get_messages=AsyncMock(side_effect=err))
        summary = asyncio.run(
            fetch_historical_messages(client, "@lootscanner", conn, max_flood_wait=60)
        )
        self.assertEqual(summary["batches"], 0)
        self.assertEqual(summary["messages_fetched"], 0)

    def test_channel_checkpoint_isolation_and_dry_run(self):
        conn = _sqlite_db()
        conn.execute(
            """CREATE TABLE telegram_ingestion_checkpoints (
                channel_identity TEXT PRIMARY KEY,
                last_message_id INTEGER NOT NULL DEFAULT 0
            )"""
        )
        update_channel_checkpoint(conn, "@lootscanner", 200)
        update_channel_checkpoint(conn, "@otherchannel", 50)
        self.assertEqual(get_channel_checkpoint(conn, "@lootscanner"), 200)
        self.assertEqual(get_channel_checkpoint(conn, "@otherchannel"), 50)

        batch = [
            _msg(201, "Apple iPhone 15 128GB at ₹69,999 https://www.flipkart.com/iphone-15"),
            _msg(202, "Just a text announcement with no links"),
        ]
        client = SimpleNamespace(get_messages=AsyncMock(return_value=batch))
        dry = asyncio.run(dry_run_historical_collection(client, "@lootscanner", conn, batch_size=10, max_messages=10))
        self.assertEqual(dry["messages_fetched"], 2)
        self.assertEqual(dry["valid_offers"], 1)
        self.assertEqual(dry["skipped_no_offer"], 1)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM telegram_offers").fetchone()[0], 0)

    def test_dry_run_date_range_collection_boundaries_and_isolated_failure(self):
        conn = _sqlite_db()
        in_range_msg = SimpleNamespace(
            id=301,
            message="Apple iPhone 15 128GB at ₹69,999 https://www.flipkart.com/iphone-15",
            date=datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc),
            photo=None,
            document=None,
            entities=[],
        )
        too_old_msg = SimpleNamespace(
            id=300,
            message="Old deal at ₹999 https://www.amazon.in/dp/OLD",
            date=datetime(2025, 11, 1, 12, 0, tzinfo=timezone.utc),
            photo=None,
            document=None,
            entities=[],
        )

        async def fake_get_messages(ch, **kwargs):
            if ch == "@badchannel":
                raise RuntimeError("ChannelPrivateError")
            return [in_range_msg, too_old_msg]

        client = SimpleNamespace(get_messages=AsyncMock(side_effect=fake_get_messages))
        res = asyncio.run(
            dry_run_date_range_collection(
                client,
                ["@lootscanner", "@badchannel"],
                conn,
                start_date=datetime(2025, 12, 12, 0, 0, tzinfo=timezone.utc),
                end_date=datetime(2026, 12, 12, 23, 59, 59, tzinfo=timezone.utc),
                batch_size=50,
            )
        )
        self.assertEqual(res["totals"]["messages_examined"], 1)
        self.assertEqual(res["totals"]["valid_offers"], 1)
        self.assertIsNone(res["channels"][0]["error"])
        self.assertIn("RuntimeError", res["channels"][1]["error"])
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM telegram_offers").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
