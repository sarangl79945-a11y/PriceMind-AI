"""Persistence for Telegram media metadata and explicit offer-image matches.

This module stores metadata and review state only. It does not contact Telegram,
read or write image files, or choose matches automatically.
"""

import re
import sqlite3
from decimal import Decimal, InvalidOperation
from pathlib import PurePosixPath


_CONTENT_HASH_RE = re.compile(r"^[a-fA-F0-9]{64}$")
_IMAGE_FORMATS = {"jpg", "jpeg", "png", "webp", "gif"}
_REVIEW_STATUSES = {"pending", "confirmed", "rejected"}


def _positive_int(value, field):
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{field} must be a positive integer")
    return value


def _safe_relative_image_path(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("local_image_path is required")
    normalized = value.strip().replace("\\", "/")
    path = PurePosixPath(normalized)
    if (
        path.is_absolute() or len(path.parts) < 3 or len(normalized) > 500
        or ".." in path.parts or path.parts[:2] != ("uploads", "offers")
    ):
        raise ValueError("local_image_path must stay under uploads/offers/")
    return path.as_posix()


def _normalize_media(media):
    message_id = _positive_int(media.get("telegram_message_id"), "telegram_message_id")
    grouped_id = media.get("telegram_grouped_id")
    if grouped_id is not None and (isinstance(grouped_id, bool) or not isinstance(grouped_id, int)):
        raise ValueError("telegram_grouped_id must be an integer or None")
    album_position = media.get("album_position")
    if album_position is not None and (
        isinstance(album_position, bool) or not isinstance(album_position, int) or album_position < 0
    ):
        raise ValueError("album_position must be a non-negative integer or None")

    mime_type = media.get("mime_type")
    if not isinstance(mime_type, str) or not mime_type.strip() or len(mime_type.strip()) > 100:
        raise ValueError("mime_type must contain 1 to 100 characters")
    image_format = media.get("image_format")
    if not isinstance(image_format, str) or image_format.strip().lower() not in _IMAGE_FORMATS:
        raise ValueError("image_format must be JPG, JPEG, PNG, WEBP or GIF")
    content_hash = media.get("content_hash")
    if not isinstance(content_hash, str) or not _CONTENT_HASH_RE.fullmatch(content_hash):
        raise ValueError("content_hash must be a 64-character hexadecimal SHA-256 hash")
    original_filename = media.get("original_filename")
    if original_filename is not None and (not isinstance(original_filename, str) or len(original_filename) > 255):
        raise ValueError("original_filename must be text of at most 255 characters or None")

    return (
        message_id, grouped_id, album_position, mime_type.strip().lower(), original_filename,
        image_format.strip().lower(), content_hash.lower(),
        _safe_relative_image_path(media.get("local_image_path")),
    )


_MEDIA_COLUMNS = (
    "media_id", "telegram_message_id", "telegram_grouped_id", "album_position",
    "mime_type", "original_filename", "image_format", "content_hash",
    "local_image_path", "created_at",
)


def list_media_records(connection, telegram_message_id):
    """Return stored media metadata for a source message, without touching files."""
    telegram_message_id = _positive_int(telegram_message_id, "telegram_message_id")
    cursor = connection.cursor()
    try:
        placeholder = "?" if isinstance(connection, sqlite3.Connection) else "%s"
        cursor.execute(
            f"SELECT {', '.join(_MEDIA_COLUMNS)} FROM telegram_offer_media WHERE telegram_message_id={placeholder} ORDER BY album_position, media_id",
            (telegram_message_id,),
        )
        rows = cursor.fetchall()
        return [
            dict(row) if isinstance(row, dict) else dict(zip(_MEDIA_COLUMNS, row))
            for row in rows
        ]
    finally:
        cursor.close()


def save_media_record(connection, media):
    """Insert or refresh one source-message/content-hash media record."""
    values = _normalize_media(media)
    message_id, _, _, _, _, _, content_hash, _ = values
    cursor = connection.cursor()
    try:
        if isinstance(connection, sqlite3.Connection):
            cursor.execute(
                """INSERT INTO telegram_offer_media
                   (telegram_message_id, telegram_grouped_id, album_position, mime_type,
                    original_filename, image_format, content_hash, local_image_path)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(telegram_message_id, content_hash) DO UPDATE SET
                    telegram_grouped_id=excluded.telegram_grouped_id,
                    album_position=excluded.album_position, mime_type=excluded.mime_type,
                    original_filename=excluded.original_filename, image_format=excluded.image_format,
                    local_image_path=excluded.local_image_path""",
                values,
            )
            cursor.execute(
                "SELECT media_id FROM telegram_offer_media WHERE telegram_message_id=? AND content_hash=?",
                (message_id, content_hash),
            )
        else:
            cursor.execute(
                """INSERT INTO telegram_offer_media
                   (telegram_message_id, telegram_grouped_id, album_position, mime_type,
                    original_filename, image_format, content_hash, local_image_path)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                   ON DUPLICATE KEY UPDATE
                    telegram_grouped_id=VALUES(telegram_grouped_id),
                    album_position=VALUES(album_position), mime_type=VALUES(mime_type),
                    original_filename=VALUES(original_filename), image_format=VALUES(image_format),
                    local_image_path=VALUES(local_image_path)""",
                values,
            )
            cursor.execute(
                "SELECT media_id FROM telegram_offer_media WHERE telegram_message_id=%s AND content_hash=%s",
                (message_id, content_hash),
            )
        row = cursor.fetchone()
        if row is None:
            raise RuntimeError("Media record was not available after insert")
        media_id = row.get("media_id") if isinstance(row, dict) else row[0]
        connection.commit()
        return media_id
    except Exception:
        connection.rollback()
        raise
    finally:
        cursor.close()


def _confidence_value(value):
    if value is None:
        return None
    try:
        confidence = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise ValueError("confidence_score must be a number between 0 and 1 or None") from None
    if not confidence.is_finite() or not Decimal("0") <= confidence <= Decimal("1"):
        raise ValueError("confidence_score must be between 0 and 1")
    return confidence


def save_media_match(
    connection,
    *,
    media_id,
    telegram_offer_id,
    matching_method,
    confidence_score=None,
    review_status="pending",
):
    """Insert or update an explicit media-to-offer match; no matching is inferred."""
    media_id = _positive_int(media_id, "media_id")
    telegram_offer_id = _positive_int(telegram_offer_id, "telegram_offer_id")
    if not isinstance(matching_method, str) or not matching_method.strip() or len(matching_method.strip()) > 50:
        raise ValueError("matching_method must contain 1 to 50 characters")
    if review_status not in _REVIEW_STATUSES:
        raise ValueError("review_status must be pending, confirmed or rejected")
    confidence_score = _confidence_value(confidence_score)
    if isinstance(connection, sqlite3.Connection) and confidence_score is not None:
        confidence_score = str(confidence_score)
    values = (media_id, telegram_offer_id, matching_method.strip(), confidence_score, review_status)
    cursor = connection.cursor()
    try:
        if isinstance(connection, sqlite3.Connection):
            cursor.execute(
                """INSERT INTO telegram_offer_media_matches
                   (media_id, telegram_offer_id, matching_method, confidence_score, review_status)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(media_id, telegram_offer_id) DO UPDATE SET
                    matching_method=excluded.matching_method,
                    confidence_score=excluded.confidence_score, review_status=excluded.review_status""",
                values,
            )
            cursor.execute(
                "SELECT match_id FROM telegram_offer_media_matches WHERE media_id=? AND telegram_offer_id=?",
                (media_id, telegram_offer_id),
            )
        else:
            cursor.execute(
                """INSERT INTO telegram_offer_media_matches
                   (media_id, telegram_offer_id, matching_method, confidence_score, review_status)
                   VALUES (%s, %s, %s, %s, %s)
                   ON DUPLICATE KEY UPDATE
                    matching_method=VALUES(matching_method), confidence_score=VALUES(confidence_score),
                    review_status=VALUES(review_status)""",
                values,
            )
            cursor.execute(
                "SELECT match_id FROM telegram_offer_media_matches WHERE media_id=%s AND telegram_offer_id=%s",
                (media_id, telegram_offer_id),
            )
        row = cursor.fetchone()
        if row is None:
            raise RuntimeError("Media match was not available after insert")
        match_id = row.get("match_id") if isinstance(row, dict) else row[0]
        connection.commit()
        return match_id
    except Exception:
        connection.rollback()
        raise
    finally:
        cursor.close()
