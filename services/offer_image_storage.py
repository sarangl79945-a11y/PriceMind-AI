"""Local image storage for offers, isolated behind a replaceable service."""

import hashlib
from io import BytesIO
import logging
import os
import re
from pathlib import Path
import tempfile

from PIL import Image, UnidentifiedImageError


logger = logging.getLogger(__name__)


class LocalOfferImageStorage:
    """Store image bytes under Flask's static directory and return a URL path."""

    def __init__(self, upload_dir=None):
        self.upload_dir = Path(upload_dir or Path(__file__).resolve().parent.parent / "static" / "uploads" / "offers")

    def save_bytes(self, image_bytes, *, content_type=None):
        if not image_bytes:
            logger.warning("Telegram returned an empty product image")
            return None
        extension = self._image_extension(image_bytes, content_type)
        if extension is None:
            return None
        digest = hashlib.sha256(image_bytes).hexdigest()
        filename = f"{digest}{extension}"
        try:
            self.upload_dir.mkdir(parents=True, exist_ok=True)
            destination = self.upload_dir / filename
            if destination.exists():
                current_bytes = destination.read_bytes()
                if current_bytes == image_bytes and self._is_valid_image_file(destination):
                    return f"uploads/offers/{filename}"
                if self._is_valid_image_file(destination):
                    logger.error("Refusing to overwrite a valid image with a mismatched content hash: %s", filename)
                    return None
                logger.warning("Replacing invalid image file %s with a validated download", filename)

            temporary_path = None
            try:
                with tempfile.NamedTemporaryFile(dir=self.upload_dir, prefix=f".{digest}.", suffix=".tmp", delete=False) as temporary:
                    temporary_path = Path(temporary.name)
                    temporary.write(image_bytes)
                    temporary.flush()
                    os.fsync(temporary.fileno())
                if temporary_path.stat().st_size == 0 or temporary_path.read_bytes() != image_bytes:
                    logger.error("Image write verification failed for %s", filename)
                    return None
                if not self._is_valid_image_file(temporary_path):
                    logger.error("Saved temporary image cannot be opened as a valid image: %s", filename)
                    return None
                os.replace(temporary_path, destination)
                temporary_path = None
            finally:
                if temporary_path is not None:
                    temporary_path.unlink(missing_ok=True)

            if destination.stat().st_size != len(image_bytes) or not self._is_valid_image_file(destination):
                logger.error("Saved image failed post-write verification: %s", filename)
                return None
        except OSError:
            logger.exception("Could not write offer image to %s", self.upload_dir)
            raise
        return f"uploads/offers/{filename}"

    @staticmethod
    def _image_extension(image_bytes, content_type=None):
        try:
            with Image.open(BytesIO(image_bytes)) as image:
                image_format = image.format
                image.load()
            with Image.open(BytesIO(image_bytes)) as image:
                image.verify()
        except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError) as error:
            logger.warning("Rejected invalid or corrupt offer image data: %s", error)
            return None
        extension = {"JPEG": ".jpg", "PNG": ".png", "WEBP": ".webp", "GIF": ".gif"}.get(image_format)
        if extension is None:
            logger.warning("Rejected unsupported offer image format: %s", image_format)
        declared_type = (content_type or "").split(";", 1)[0].strip().lower()
        declared_extension = {"image/jpeg": ".jpg", "image/jpg": ".jpg", "image/png": ".png", "image/webp": ".webp", "image/gif": ".gif"}.get(declared_type)
        if extension and declared_extension and extension != declared_extension:
            logger.warning("Telegram MIME type %s does not match image data format %s; using detected format", declared_type, image_format)
        return extension

    def existing_public_path(self, value):
        """Return a safe static path for an existing stored image, if any."""
        if not isinstance(value, str) or not value.strip():
            if value is not None:
                logger.warning("Rejected empty or non-text database image path")
            return None
        raw = value.strip().replace("\\", "/")
        path = Path(raw)
        upload_root = self.upload_dir.resolve()
        if path.is_absolute():
            candidate = path.resolve()
            try:
                candidate.relative_to(upload_root)
            except ValueError:
                logger.warning("Rejected database image path outside the local offers directory")
                return None
        else:
            parts = [part for part in raw.split("/") if part and part != "."]
            if parts[:2] == ["static", "uploads"] and len(parts) == 4 and parts[2] == "offers":
                parts = parts[1:]
            if parts[:2] == ["uploads", "offers"] and len(parts) == 3:
                filename = parts[2]
            elif len(parts) == 1:
                filename = parts[0]
            else:
                logger.warning("Rejected malformed database image path")
                return None
            if not re.fullmatch(r"[a-f0-9]{64}\.(?:jpg|jpeg|png|webp|gif)", filename):
                logger.warning("Rejected database image filename with an invalid name or extension")
                return None
            candidate = (upload_root / filename).resolve()
            try:
                candidate.relative_to(upload_root)
            except ValueError:
                logger.warning("Rejected database image path escaping the local offers directory")
                return None
        if not candidate.is_file() or not self._is_valid_image_file(candidate):
            logger.warning("Database image path is missing or points to invalid image data")
            return None
        try:
            image_bytes = candidate.read_bytes()
        except OSError:
            logger.exception("Could not read stored offer image %s", candidate.name)
            return None
        extension = self._image_extension(image_bytes)
        if extension is None:
            return None
        digest = hashlib.sha256(image_bytes).hexdigest()
        canonical_name = f"{digest}{extension}"
        if candidate.name != canonical_name:
            logger.warning("Repairing stored offer image filename or extension for %s", candidate.name)
            return self.save_bytes(image_bytes)
        return f"uploads/offers/{canonical_name}"

    @staticmethod
    def _is_valid_image_file(path):
        try:
            with Image.open(path) as image:
                image_format = image.format
                image.load()
            with Image.open(path) as image:
                image.verify()
            return image_format in {"JPEG", "PNG", "WEBP", "GIF"}
        except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError) as error:
            logger.warning("Stored image failed validation: %s (%s)", Path(path).name, error)
            return False
