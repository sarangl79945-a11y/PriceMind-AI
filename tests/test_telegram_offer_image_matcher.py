import sqlite3
import unittest

from services.telegram_offer_image_matcher import (
    match_stored_media,
    persist_proposals,
    propose_matches,
)
from services.telegram_offer_media_storage import save_media_record


class TelegramOfferImageMatcherTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys = ON")
        self.db.executescript("""
            CREATE TABLE telegram_offers (
                telegram_offer_id INTEGER PRIMARY KEY,
                telegram_message_id INTEGER NOT NULL,
                offer_index INTEGER NOT NULL,
                product_name TEXT,
                original_message TEXT,
                offer_type TEXT,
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

    def offer(self, offer_id, message_id, name, *, kind="product"):
        return {
            "telegram_offer_id": offer_id,
            "telegram_message_id": message_id,
            "product_name": name,
            "offer_type": kind,
        }

    def media(self, media_id, message_id, *, group=None, position=None, name=None, **extra):
        digest = f"{media_id:064x}"
        return {
            "media_id": media_id,
            "telegram_message_id": message_id,
            "telegram_grouped_id": group,
            "album_position": position,
            "original_filename": name,
            "image_format": "jpeg",
            "local_image_path": f"uploads/offers/{digest}.jpg",
            **extra,
        }

    @staticmethod
    def pair(proposals):
        return [(item["media_id"], item["telegram_offer_id"], item["review_status"]) for item in proposals]

    def test_one_product_and_one_image_auto_confirms(self):
        proposals = propose_matches(
            [self.offer(101, 1, "Pixel 9 Pro")], [self.media(1, 1)]
        )
        self.assertEqual(self.pair(proposals), [(1, 101, "confirmed")])
        self.assertEqual(proposals[0]["confidence_score"], 0.99)

    def test_clear_caption_match_confirms(self):
        proposals = propose_matches(
            [self.offer(101, 1, "Pixel 9 Pro"), self.offer(102, 1, "Galaxy S25")],
            [self.media(1, 1, caption="Pixel 9 Pro", group=55), self.media(2, 1, caption="Galaxy S25", group=55)],
        )
        self.assertEqual(self.pair(proposals), [(1, 101, "confirmed"), (2, 102, "confirmed")])
        self.assertEqual(proposals[0]["matching_method"], "caption_exact_match")

    def test_exact_product_name_match_is_stronger_than_similar_name(self):
        proposals = propose_matches(
            [self.offer(101, 1, "Samsung Galaxy S24"), self.offer(102, 1, "Samsung Galaxy S24 Ultra")],
            [self.media(1, 1, group=55, caption="Samsung Galaxy S24 Ultra")],
        )
        self.assertEqual(self.pair(proposals), [(1, 102, "confirmed")])

    def test_similar_but_distinct_products_do_not_get_guessed(self):
        proposals = propose_matches(
            [self.offer(101, 1, "iPhone 15"), self.offer(102, 1, "iPhone 15 Pro")],
            [self.media(1, 1, group=55, caption="iPhone 15 Pro")],
        )
        self.assertEqual(self.pair(proposals), [(1, 102, "confirmed")])

    def test_multiple_products_and_images_use_text_not_album_position(self):
        offers = [self.offer(101, 1, "Pixel 9"), self.offer(102, 2, "Galaxy S25")]
        media = [
            self.media(1, 1, group=77, position=0, caption="Galaxy S25"),
            self.media(2, 2, group=77, position=1, caption="Pixel 9"),
        ]
        self.assertEqual(self.pair(propose_matches(offers, media)), [
            (1, 102, "confirmed"), (2, 101, "confirmed")
        ])

    def test_ambiguous_album_caption_remains_pending_for_review(self):
        offers = [self.offer(101, 1, "Samsung Galaxy S24"), self.offer(102, 1, "Samsung Galaxy S24 Ultra")]
        media = [self.media(1, 1, group=77, position=0, caption="Samsung Galaxy S24 Ultra case")]
        proposals = propose_matches(offers, media)
        self.assertTrue(proposals)
        self.assertTrue(all(item["review_status"] == "pending" for item in proposals))

    def test_collage_is_never_associated(self):
        proposals = propose_matches(
            [self.offer(101, 1, "Pixel 9")],
            [self.media(1, 1, caption="Pixel 9 collage", is_collage=True)],
        )
        self.assertEqual(proposals, [])

    def test_general_discount_message_is_not_a_product_match(self):
        proposals = propose_matches(
            [self.offer(101, 1, "Up to 50% Off", kind="general_discount")],
            [self.media(1, 1, caption="50% Off")],
        )
        self.assertEqual(proposals, [])

    def test_missing_caption_does_not_guess_in_multi_product_message(self):
        proposals = propose_matches(
            [self.offer(101, 1, "Pixel 9"), self.offer(102, 1, "Galaxy S25")],
            [self.media(1, 1)],
        )
        self.assertEqual(proposals, [])

    def _insert_offer(self, offer):
        offer_index = self.db.execute(
            "SELECT COUNT(*) FROM telegram_offers WHERE telegram_message_id=?",
            (offer["telegram_message_id"],),
        ).fetchone()[0]
        self.db.execute(
            "INSERT INTO telegram_offers (telegram_offer_id, telegram_message_id, offer_index, product_name, original_message, offer_type) VALUES (?, ?, ?, ?, '', ?)",
            (offer["telegram_offer_id"], offer["telegram_message_id"], offer_index, offer["product_name"], offer.get("offer_type", "product")),
        )

    def _insert_media(self, media):
        return save_media_record(self.db, {
            "telegram_message_id": media["telegram_message_id"],
            "telegram_grouped_id": media.get("telegram_grouped_id"),
            "album_position": media.get("album_position"),
            "mime_type": "image/jpeg",
            "original_filename": media.get("original_filename"),
            "image_format": media["image_format"],
            "content_hash": f"{media['media_id']:064x}",
            "local_image_path": media["local_image_path"],
        })

    def test_repeated_matching_run_is_idempotent(self):
        offer = self.offer(201, 20, "Pixel 9")
        media = self.media(1, 20)
        self._insert_offer(offer)
        media_id = self._insert_media(media)
        first = match_stored_media(self.db)
        second = match_stored_media(self.db)
        self.assertEqual(first["persisted"], 1)
        self.assertEqual(second["persisted"], 0)
        self.assertEqual(second["skipped"], 1)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM telegram_offer_media_matches").fetchone()[0], 1)
        self.assertEqual(self.db.execute("SELECT media_id FROM telegram_offer_media_matches").fetchone()[0], media_id)

    def test_existing_confirmed_match_is_preserved_and_blocks_reassignment(self):
        first_offer = self.offer(201, 20, "Pixel 9")
        other_offer = self.offer(202, 20, "Galaxy S25")
        media = self.media(1, 20)
        self._insert_offer(first_offer)
        self._insert_offer(other_offer)
        media_id = self._insert_media(media)
        self.db.execute(
            "INSERT INTO telegram_offer_media_matches (media_id, telegram_offer_id, matching_method, confidence_score, review_status) VALUES (?, ?, 'manual', 1, 'confirmed')",
            (media_id, 201),
        )
        proposals = propose_matches([other_offer], [media])
        outcome = persist_proposals(self.db, proposals)
        self.assertEqual(outcome["persisted"], 0)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM telegram_offer_media_matches WHERE media_id=?", (media_id,)).fetchone()[0], 1)
        self.assertEqual(self.db.execute("SELECT review_status FROM telegram_offer_media_matches").fetchone()[0], "confirmed")

    def test_pending_and_rejected_statuses_are_respected(self):
        offer = self.offer(201, 20, "Pixel 9")
        media = self.media(1, 20)
        self._insert_offer(offer)
        media_id = self._insert_media(media)
        pending = propose_matches([offer], [media])
        persist_proposals(self.db, pending)
        self.db.execute("UPDATE telegram_offer_media_matches SET review_status='rejected' WHERE media_id=?", (media_id,))
        outcome = persist_proposals(self.db, pending)
        self.assertEqual(outcome["skipped"], 1)
        self.assertEqual(self.db.execute("SELECT review_status FROM telegram_offer_media_matches").fetchone()[0], "rejected")

    def test_ambiguous_candidates_are_persisted_as_pending(self):
        first = self.offer(201, 20, "Samsung Galaxy S24")
        second = self.offer(202, 20, "Samsung Galaxy S24 Ultra")
        media = self.media(1, 20, caption="Samsung Galaxy S24 Ultra case")
        self._insert_offer(first)
        self._insert_offer(second)
        media_id = self._insert_media(media)
        proposals = propose_matches([first, second], [media])
        result = persist_proposals(self.db, proposals)
        self.assertEqual(result["persisted"], 2)
        rows = self.db.execute(
            "SELECT media_id, review_status FROM telegram_offer_media_matches ORDER BY telegram_offer_id"
        ).fetchall()
        self.assertEqual([tuple(row) for row in rows], [(media_id, "pending"), (media_id, "pending")])
        second_run = persist_proposals(self.db, proposals)
        self.assertEqual(second_run["persisted"], 2)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM telegram_offer_media_matches").fetchone()[0], 2)

    def test_invalid_media_paths_and_formats_are_ignored(self):
        proposals = propose_matches(
            [self.offer(101, 1, "Pixel 9")],
            [self.media(1, 1, local_image_path="C:/private/image.jpg"),
             self.media(2, 1, image_format="pdf")],
        )
        self.assertEqual(proposals, [])


if __name__ == "__main__":
    unittest.main()
