import sqlite3
import unittest

from services.telegram_offer_media_storage import save_media_match, save_media_record


class TelegramOfferMediaStorageTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.execute("PRAGMA foreign_keys = ON")
        self.db.executescript("""
            CREATE TABLE telegram_offers (
                telegram_offer_id INTEGER PRIMARY KEY,
                telegram_message_id INTEGER NOT NULL,
                offer_index INTEGER NOT NULL,
                UNIQUE(telegram_message_id, offer_index)
            );
            CREATE TABLE telegram_offer_media (
                media_id INTEGER PRIMARY KEY AUTOINCREMENT,
                telegram_message_id INTEGER NOT NULL,
                telegram_grouped_id INTEGER,
                album_position INTEGER,
                mime_type TEXT NOT NULL,
                original_filename TEXT,
                image_format TEXT NOT NULL,
                content_hash TEXT NOT NULL,
                local_image_path TEXT NOT NULL,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(telegram_message_id, content_hash)
            );
            CREATE TABLE telegram_offer_media_matches (
                match_id INTEGER PRIMARY KEY AUTOINCREMENT,
                media_id INTEGER NOT NULL REFERENCES telegram_offer_media(media_id),
                telegram_offer_id INTEGER NOT NULL REFERENCES telegram_offers(telegram_offer_id),
                matching_method TEXT NOT NULL,
                confidence_score NUMERIC,
                review_status TEXT NOT NULL DEFAULT 'pending',
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(media_id, telegram_offer_id)
            );
        """)

    def tearDown(self):
        self.db.close()

    @staticmethod
    def media(message_id=10, content_hash="a" * 64, **overrides):
        values = {
            "telegram_message_id": message_id,
            "telegram_grouped_id": None,
            "album_position": None,
            "mime_type": "image/jpeg",
            "original_filename": None,
            "image_format": "jpeg",
            "content_hash": content_hash,
            "local_image_path": f"uploads/offers/{content_hash}.jpg",
        }
        values.update(overrides)
        return values

    def test_media_record_insertion_and_duplicate_prevention(self):
        first = save_media_record(self.db, self.media())
        repeated = save_media_record(self.db, self.media(local_image_path="uploads/offers/repaired.jpg"))
        self.assertEqual(first, repeated)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM telegram_offer_media").fetchone()[0], 1)
        self.assertEqual(
            self.db.execute("SELECT local_image_path FROM telegram_offer_media").fetchone()[0],
            "uploads/offers/repaired.jpg",
        )

    def test_multiple_media_items_can_belong_to_one_message(self):
        media_ids = [
            save_media_record(self.db, self.media(content_hash="b" * 64, album_position=0)),
            save_media_record(self.db, self.media(content_hash="c" * 64, album_position=1)),
        ]
        rows = self.db.execute(
            "SELECT telegram_message_id, album_position FROM telegram_offer_media ORDER BY album_position"
        ).fetchall()
        self.assertEqual(len(set(media_ids)), 2)
        self.assertEqual(rows, [(10, 0), (10, 1)])

    def test_album_items_can_share_group_id_across_source_messages(self):
        first = save_media_record(self.db, self.media(20, "d" * 64, telegram_grouped_id=900, album_position=0))
        second = save_media_record(self.db, self.media(21, "e" * 64, telegram_grouped_id=900, album_position=1))
        self.assertNotEqual(first, second)
        self.assertEqual(
            self.db.execute("SELECT COUNT(*) FROM telegram_offer_media WHERE telegram_grouped_id=900").fetchone()[0],
            2,
        )

    def test_multiple_products_from_one_message_can_match_different_media(self):
        self.db.executemany(
            "INSERT INTO telegram_offers (telegram_offer_id, telegram_message_id, offer_index) VALUES (?, ?, ?)",
            [(101, 30, 0), (102, 30, 1)],
        )
        first_media = save_media_record(self.db, self.media(30, "f" * 64, album_position=0))
        second_media = save_media_record(self.db, self.media(30, "1" * 64, album_position=1))
        first_match = save_media_match(
            self.db, media_id=first_media, telegram_offer_id=101, matching_method="manual"
        )
        second_match = save_media_match(
            self.db, media_id=second_media, telegram_offer_id=102, matching_method="manual"
        )
        self.assertNotEqual(first_match, second_match)
        self.assertEqual(
            self.db.execute("SELECT media_id, telegram_offer_id FROM telegram_offer_media_matches ORDER BY telegram_offer_id").fetchall(),
            [(first_media, 101), (second_media, 102)],
        )

    def test_pending_confirmed_and_rejected_statuses(self):
        self.db.executemany(
            "INSERT INTO telegram_offers (telegram_offer_id, telegram_message_id, offer_index) VALUES (?, ?, ?)",
            [(201, 40, 0), (202, 41, 0), (203, 42, 0)],
        )
        statuses = ("pending", "confirmed", "rejected")
        for index, status in enumerate(statuses):
            media_id = save_media_record(self.db, self.media(40 + index, str(index + 2) * 64))
            save_media_match(
                self.db,
                media_id=media_id,
                telegram_offer_id=201 + index,
                matching_method="review",
                confidence_score="0.8750",
                review_status=status,
            )
        self.assertEqual(
            self.db.execute("SELECT review_status FROM telegram_offer_media_matches ORDER BY match_id").fetchall(),
            [(status,) for status in statuses],
        )

    def test_invalid_offer_reference_is_rejected_by_foreign_key(self):
        media_id = save_media_record(self.db, self.media())
        with self.assertRaises(sqlite3.IntegrityError):
            save_media_match(
                self.db, media_id=media_id, telegram_offer_id=9999, matching_method="manual"
            )
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM telegram_offer_media_matches").fetchone()[0], 0)

    def test_invalid_path_confidence_and_status_are_rejected(self):
        invalid_media = self.media(local_image_path="C:/outside/image.jpg")
        with self.assertRaises(ValueError):
            save_media_record(self.db, invalid_media)
        media_id = save_media_record(self.db, self.media())
        with self.assertRaises(ValueError):
            save_media_match(self.db, media_id=media_id, telegram_offer_id=1, matching_method="test", confidence_score=1.1)
        with self.assertRaises(ValueError):
            save_media_match(self.db, media_id=media_id, telegram_offer_id=1, matching_method="test", review_status="auto")


if __name__ == "__main__":
    unittest.main()
