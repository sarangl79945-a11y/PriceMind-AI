from io import BytesIO
import tempfile
import unittest
from pathlib import Path

from PIL import Image

from services.offer_image_storage import LocalOfferImageStorage


def _image_bytes(image_format):
    output = BytesIO()
    Image.new("RGB", (2, 2), color="red").save(output, format=image_format)
    return output.getvalue()


class OfferImageStorageTests(unittest.TestCase):
    def test_saves_locally_and_deduplicates_content(self):
        with tempfile.TemporaryDirectory() as directory:
            storage = LocalOfferImageStorage(directory)
            payload = _image_bytes("PNG")
            first = storage.save_bytes(payload, content_type="image/png")
            second = storage.save_bytes(payload, content_type="image/png")
            self.assertEqual(first, second)
            self.assertTrue(first.startswith("uploads/offers/"))
            self.assertEqual(list(Path(directory).iterdir()), [Path(directory) / first.split("/")[-1]])
            self.assertEqual((Path(directory) / first.split("/")[-1]).read_bytes(), payload)

    def test_empty_image_is_not_written(self):
        with tempfile.TemporaryDirectory() as directory:
            self.assertIsNone(LocalOfferImageStorage(directory).save_bytes(None))
            self.assertEqual(list(Path(directory).iterdir()), [])

    def test_common_image_signatures_get_matching_extensions(self):
        images = {"JPEG": ".jpg", "PNG": ".png", "WEBP": ".webp"}
        with tempfile.TemporaryDirectory() as directory:
            storage = LocalOfferImageStorage(directory)
            for image_format, extension in images.items():
                with self.subTest(extension=extension):
                    payload = _image_bytes(image_format)
                    path = storage.save_bytes(payload)
                    self.assertTrue(path.endswith(extension))
                    self.assertTrue((Path(directory) / Path(path).name).is_file())

    def test_existing_paths_are_safe_and_repairable(self):
        with tempfile.TemporaryDirectory() as directory:
            storage = LocalOfferImageStorage(directory)
            path = storage.save_bytes(_image_bytes("JPEG"))
            filename = Path(path).name
            absolute = str(Path(directory) / filename)
            self.assertEqual(storage.existing_public_path(absolute), path)
            self.assertIsNone(storage.existing_public_path("uploads/offers/../secret.jpg"))
            self.assertIsNone(storage.existing_public_path("uploads/offers/" + "b" * 64 + ".jpeg"))

    def test_incorrect_extension_is_repaired_without_deleting_original(self):
        with tempfile.TemporaryDirectory() as directory:
            storage = LocalOfferImageStorage(directory)
            payload = _image_bytes("PNG")
            digest = __import__("hashlib").sha256(payload).hexdigest()
            incorrect = Path(directory) / f"{digest}.jpg"
            incorrect.write_bytes(payload)
            corrected = storage.existing_public_path(f"uploads/offers/{incorrect.name}")
            self.assertEqual(corrected, f"uploads/offers/{digest}.png")
            self.assertTrue(incorrect.is_file())
            self.assertTrue((Path(directory) / f"{digest}.png").is_file())

    def test_corrupt_image_bytes_are_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            self.assertIsNone(LocalOfferImageStorage(directory).save_bytes(b"not an image", content_type="image/jpeg"))
            self.assertEqual(list(Path(directory).iterdir()), [])


if __name__ == "__main__":
    unittest.main()
