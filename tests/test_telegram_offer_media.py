from io import BytesIO
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from PIL import Image
from services.offer_image_storage import LocalOfferImageStorage
from services.telegram_offer_service import (
    _download_offer_image,
    clear_invalid_image_path,
    repair_stored_offer_image_paths,
)


class FakeTelegramClient:
    def __init__(self, payload):
        self.payload = payload
        self.calls = []

    async def download_media(self, message, file):
        self.calls.append((message.id, file))
        return self.payload


class FailedTelegramClient:
    async def download_media(self, message, file):
        raise OSError("simulated Telegram media request failure")


class TelegramOfferMediaTests(unittest.IsolatedAsyncioTestCase):
    async def test_image_document_downloads_and_saves_under_upload_directory(self):
        output = BytesIO()
        Image.new("RGB", (2, 2), color="blue").save(output, format="PNG")
        payload = output.getvalue()
        client = FakeTelegramClient(payload)
        message = SimpleNamespace(id=301, photo=None, document=SimpleNamespace(mime_type="image/png"))
        with tempfile.TemporaryDirectory() as directory:
            storage = LocalOfferImageStorage(directory)
            saved = await _download_offer_image(client, message, storage)
            self.assertEqual(client.calls, [(301, bytes)])
            self.assertEqual(saved, "uploads/offers/" + Path(saved).name)
            self.assertTrue((Path(directory) / Path(saved).name).is_file())
            self.assertEqual((Path(directory) / Path(saved).name).read_bytes(), payload)

    async def test_failed_telegram_download_is_logged_and_not_saved(self):
        message = SimpleNamespace(id=302, photo=True, document=None)
        with tempfile.TemporaryDirectory() as directory:
            with self.assertLogs("services.telegram_offer_service", level="ERROR") as captured:
                saved = await _download_offer_image(
                    FailedTelegramClient(), message, LocalOfferImageStorage(directory)
                )
            self.assertIsNone(saved)
            self.assertTrue(any("simulated Telegram media request failure" in line for line in captured.output))
            self.assertEqual(list(Path(directory).iterdir()), [])

    async def test_invalid_image_path_is_cleared_without_deleting_offer_rows(self):
        connection = sqlite3.connect(":memory:")
        connection.execute("CREATE TABLE telegram_offers (telegram_message_id INTEGER, product_name TEXT, image_url TEXT)")
        connection.executemany(
            "INSERT INTO telegram_offers VALUES (?, ?, ?)",
            [(303, "Offer A", "missing.jpg"), (303, "Offer B", "uploads/offers/valid.jpg")],
        )
        cleared = clear_invalid_image_path(connection, 303, "missing.jpg")
        rows = connection.execute("SELECT product_name, image_url FROM telegram_offers ORDER BY product_name").fetchall()
        connection.close()
        self.assertEqual(cleared, 1)
        self.assertEqual(rows, [("Offer A", None), ("Offer B", "uploads/offers/valid.jpg")])

    async def test_bulk_repair_clears_missing_paths_and_preserves_valid_files_and_offers(self):
        output = BytesIO()
        Image.new("RGB", (2, 2), color="yellow").save(output, format="JPEG")
        with tempfile.TemporaryDirectory() as directory:
            storage = LocalOfferImageStorage(directory)
            valid_path = storage.save_bytes(output.getvalue())
            connection = sqlite3.connect(":memory:")
            connection.execute("CREATE TABLE telegram_offers (telegram_offer_id INTEGER PRIMARY KEY, product_name TEXT, image_url TEXT)")
            connection.executemany(
                "INSERT INTO telegram_offers (product_name, image_url) VALUES (?, ?)",
                [("Offer A", valid_path), ("Offer B", "uploads/offers/" + "f" * 64 + ".jpg")],
            )
            result = repair_stored_offer_image_paths(connection, storage)
            rows = connection.execute("SELECT product_name, image_url FROM telegram_offers ORDER BY product_name").fetchall()
            connection.close()
        self.assertEqual(result, {"repaired": 0, "cleared": 1})
        self.assertEqual(rows, [("Offer A", valid_path), ("Offer B", None)])


if __name__ == "__main__":
    unittest.main()
