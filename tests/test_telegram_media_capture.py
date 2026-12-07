from collections import Counter
from io import BytesIO
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from PIL import Image

from services.offer_image_storage import LocalOfferImageStorage
from services.telegram_offer_service import capture_telegram_media


def make_image(image_format, color):
    output = BytesIO()
    Image.new("RGB", (8, 6), color=color).save(output, format=image_format)
    return output.getvalue()


def make_message(message_id, *, photo=None, document=None, grouped_id=None):
    return SimpleNamespace(
        id=message_id,
        photo=photo,
        document=document,
        grouped_id=grouped_id,
        message="",
        date=None,
        entities=[],
    )


def make_document(mime_type, filename=None):
    attrs = [SimpleNamespace(file_name=filename)] if filename else []
    return SimpleNamespace(mime_type=mime_type, attributes=attrs)


class FakeTelegramClient:
    def __init__(self, payloads=None, failures=None):
        self.payloads = payloads or {}
        self.failures = failures or {}
        self.calls = Counter()

    async def download_media(self, message, file):
        self.calls[message.id] += 1
        if message.id in self.failures:
            raise self.failures[message.id]
        return self.payloads.get(message.id)


class TelegramMediaCaptureTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.execute("PRAGMA foreign_keys = ON")
        self.db.executescript("""
            CREATE TABLE telegram_offers (
                telegram_offer_id INTEGER PRIMARY KEY,
                telegram_message_id INTEGER NOT NULL,
                offer_index INTEGER NOT NULL,
                image_url TEXT,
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
        self.temp_dir = tempfile.TemporaryDirectory()
        self.storage = LocalOfferImageStorage(self.temp_dir.name)

    def tearDown(self):
        self.db.close()
        self.temp_dir.cleanup()

    async def test_single_telegram_photo_is_downloaded_and_recorded(self):
        payload = make_image("JPEG", "red")
        message = make_message(1, photo=object())
        client = FakeTelegramClient({1: payload})
        records = await capture_telegram_media(self.db, client, [message], self.storage)
        row = self.db.execute(
            "SELECT telegram_message_id, telegram_grouped_id, album_position, mime_type, image_format, content_hash, local_image_path FROM telegram_offer_media"
        ).fetchone()
        self.assertEqual(client.calls[1], 1)
        self.assertEqual(len(records), 1)
        self.assertEqual(row[:5], (1, None, None, "image/jpeg", "jpeg"))
        self.assertEqual(row[5], records[0]["content_hash"])
        self.assertTrue((Path(self.temp_dir.name) / Path(row[6]).name).is_file())
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM telegram_offer_media_matches").fetchone()[0], 0)

    async def test_image_document_uses_mime_type_and_original_filename(self):
        payload = make_image("PNG", "blue")
        message = make_message(2, document=make_document("image/png", "front-view.png"))
        records = await capture_telegram_media(self.db, FakeTelegramClient({2: payload}), [message], self.storage)
        row = self.db.execute(
            "SELECT mime_type, original_filename, image_format FROM telegram_offer_media"
        ).fetchone()
        self.assertEqual(row, ("image/png", "front-view.png", "png"))
        self.assertEqual(len(records), 1)

    async def test_generic_mime_with_supported_image_filename_is_captured(self):
        payload = make_image("WEBP", "purple")
        message = make_message(3, document=make_document("application/octet-stream", "item.webp"))
        await capture_telegram_media(self.db, FakeTelegramClient({3: payload}), [message], self.storage)
        row = self.db.execute("SELECT mime_type, image_format FROM telegram_offer_media").fetchone()
        self.assertEqual(row, ("application/octet-stream", "webp"))

    async def test_album_members_are_separate_images_with_group_and_sequence_positions(self):
        first = make_message(10, photo=object(), grouped_id=777)
        second = make_message(11, photo=object(), grouped_id=777)
        client = FakeTelegramClient({10: make_image("JPEG", "red"), 11: make_image("PNG", "green")})
        records = await capture_telegram_media(self.db, client, [first, second], self.storage)
        rows = self.db.execute(
            "SELECT telegram_message_id, telegram_grouped_id, album_position, local_image_path FROM telegram_offer_media ORDER BY album_position"
        ).fetchall()
        self.assertEqual(len(records), 2)
        self.assertEqual([(r[0], r[1], r[2]) for r in rows], [(10, 777, 0), (11, 777, 1)])
        self.assertNotEqual(rows[0][3], rows[1][3])
        self.assertEqual(len(list(Path(self.temp_dir.name).glob("*"))), 2)

    async def test_single_message_model_contributes_one_media_item(self):
        # A Telethon Message has one photo or one document; album members are
        # separate messages with a shared grouped_id (covered above).
        message = make_message(12, photo=object())
        client = FakeTelegramClient({12: make_image("JPEG", "orange")})
        records = await capture_telegram_media(self.db, client, [message], self.storage)
        self.assertEqual(len(records), 1)
        self.assertEqual(client.calls[12], 1)

    async def test_missing_media_and_non_image_documents_are_skipped(self):
        no_media = make_message(20)
        ordinary_doc = make_message(21, document=make_document("application/pdf", "guide.pdf"))
        client = FakeTelegramClient()
        records = await capture_telegram_media(self.db, client, [no_media, ordinary_doc], self.storage)
        self.assertEqual(records, [])
        self.assertEqual(client.calls, Counter())
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM telegram_offer_media").fetchone()[0], 0)

    async def test_corrupted_download_is_rejected_without_metadata_or_file(self):
        message = make_message(30, photo=object())
        records = await capture_telegram_media(self.db, FakeTelegramClient({30: b"not image data"}), [message], self.storage)
        self.assertEqual(records, [])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM telegram_offer_media").fetchone()[0], 0)
        self.assertEqual(list(Path(self.temp_dir.name).glob("*")), [])

    async def test_repeat_capture_reuses_valid_path_without_redownload_or_duplication(self):
        message = make_message(40, photo=object())
        client = FakeTelegramClient({40: make_image("JPEG", "yellow")})
        first = await capture_telegram_media(self.db, client, [message], self.storage)
        second = await capture_telegram_media(self.db, client, [message], self.storage)
        self.assertEqual(len(first), 1)
        self.assertEqual(len(second), 1)
        self.assertEqual(client.calls[40], 1)
        self.assertEqual(first[0]["media_id"], second[0]["media_id"])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM telegram_offer_media").fetchone()[0], 1)
        self.assertEqual(len(list(Path(self.temp_dir.name).glob("*"))), 1)

    async def test_missing_saved_file_triggers_valid_redownload_and_reuses_record(self):
        message = make_message(41, photo=object())
        client = FakeTelegramClient({41: make_image("JPEG", "cyan")})
        first = await capture_telegram_media(self.db, client, [message], self.storage)
        old_path = Path(self.temp_dir.name) / Path(first[0]["local_image_path"]).name
        old_path.unlink()
        second = await capture_telegram_media(self.db, client, [message], self.storage)
        self.assertEqual(client.calls[41], 2)
        self.assertEqual(first[0]["media_id"], second[0]["media_id"])
        self.assertTrue(old_path.is_file())
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM telegram_offer_media").fetchone()[0], 1)

    async def test_download_failure_is_logged_and_does_not_stop_later_media(self):
        failed = make_message(50, photo=object())
        good = make_message(51, photo=object())
        client = FakeTelegramClient(
            {51: make_image("PNG", "black")},
            failures={50: OSError("simulated media download failure")},
        )
        with self.assertLogs("services.telegram_offer_service", level="ERROR") as captured:
            records = await capture_telegram_media(self.db, client, [failed, good], self.storage)
        self.assertTrue(any("simulated media download failure" in item for item in captured.output))
        self.assertEqual(len(records), 1)
        self.assertEqual(client.calls[50], 1)
        self.assertEqual(client.calls[51], 1)

    async def test_storage_failure_is_logged_and_does_not_stop_later_media(self):
        class IntermittentStorage(LocalOfferImageStorage):
            def __init__(self, upload_dir):
                super().__init__(upload_dir)
                self.attempts = 0

            def save_bytes(self, image_bytes, *, content_type=None):
                self.attempts += 1
                if self.attempts == 1:
                    raise OSError("simulated local storage failure")
                return super().save_bytes(image_bytes, content_type=content_type)

        storage = IntermittentStorage(self.temp_dir.name)
        messages = [make_message(60, photo=object()), make_message(61, photo=object())]
        client = FakeTelegramClient({
            60: make_image("JPEG", "pink"),
            61: make_image("PNG", "white"),
        })
        with self.assertLogs("services.telegram_offer_service", level="ERROR") as captured:
            records = await capture_telegram_media(self.db, client, messages, storage)
        self.assertTrue(any("simulated local storage failure" in item for item in captured.output))
        self.assertEqual(len(records), 1)
        self.assertEqual(client.calls[60], 1)
        self.assertEqual(client.calls[61], 1)


if __name__ == "__main__":
    unittest.main()
