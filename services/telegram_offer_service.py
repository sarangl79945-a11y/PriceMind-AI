"""Read recent offers from the public LootScanner Telegram channel."""

import asyncio
import hashlib
import getpass
import logging
import mimetypes
import os
import sqlite3
import sys
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent.parent
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

from dotenv import load_dotenv
from telethon import TelegramClient
from telethon.errors import (
    AuthKeyUnregisteredError,
    ChannelInvalidError,
    FloodWaitError,
    PasswordHashInvalidError,
    PhoneCodeExpiredError,
    PhoneCodeInvalidError,
    PhoneNumberInvalidError,
    RPCError,
    SessionPasswordNeededError,
)
from database import get_db_connection
from services.telegram_offer_parser import parse_message, parse_messages
from services.telegram_offer_storage import save_message_offers
from services.offer_image_storage import LocalOfferImageStorage
from services.telegram_offer_parser import URL_RE
from services.retailer_links import unique_retailer_urls
from services.telegram_offer_media_storage import list_media_records, save_media_record


SESSION_PATH = PROJECT_DIR / "telegram_offer_session"
CHANNEL = "@lootscanner"
logger = logging.getLogger(__name__)


def ingest_messages(connection, messages):
    """Parse and idempotently store an already-fetched message collection."""
    parsed_offers = parse_messages(messages)
    offer_counts = {}
    for offer in parsed_offers:
        message_id = offer.get("telegram_message_id")
        offer_counts[message_id] = offer_counts.get(message_id, 0) + 1
    for offer in parsed_offers:
        if offer_counts.get(offer.get("telegram_message_id"), 0) > 1:
            # A message-level collage cannot be attributed to an individual card.
            offer["image_url"] = None
    save_message_offers(connection, parsed_offers)
    return parsed_offers


def _image_content_type(message):
    return _image_media_info(message)


_IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}
_IMAGE_FORMAT_BY_EXTENSION = {".jpg": "jpeg", ".jpeg": "jpeg", ".png": "png", ".webp": "webp"}


def _document_filename(document):
    for attribute in getattr(document, "attributes", None) or []:
        filename = getattr(attribute, "file_name", None)
        if filename:
            return filename
    return None


def _image_media_info(message):
    """Identify one Telegram photo or image document without downloading it."""
    if getattr(message, "photo", None):
        return {"mime_type": "image/jpeg", "original_filename": None}

    document = getattr(message, "document", None)
    if not document:
        return None
    original_filename = _document_filename(document)
    source_mime = (getattr(document, "mime_type", None) or "").strip().lower()
    extension = Path(original_filename or "").suffix.lower()
    filename_identifies_image = extension in _IMAGE_EXTENSIONS
    mime_identifies_image = source_mime.startswith("image/")
    if not filename_identifies_image and not mime_identifies_image:
        logger.info("Skipping non-image Telegram document (MIME type: %s)", source_mime or "unspecified")
        return None

    inferred_mime = mimetypes.guess_type(original_filename or "")[0]
    mime_type = source_mime or inferred_mime or "application/octet-stream"
    return {"mime_type": mime_type, "original_filename": original_filename}


def clear_invalid_image_path(connection, message_id, image_path):
    """Clear only the invalid path value while retaining the offer records."""
    if not image_path:
        return 0
    cursor = connection.cursor()
    try:
        if isinstance(connection, sqlite3.Connection):
            cursor.execute(
                "UPDATE telegram_offers SET image_url = NULL WHERE telegram_message_id = ? AND image_url = ?",
                (message_id, image_path),
            )
        else:
            cursor.execute(
                "UPDATE telegram_offers SET image_url = NULL WHERE telegram_message_id = %s AND image_url = %s",
                (message_id, image_path),
            )
        cleared = cursor.rowcount
        connection.commit()
        if cleared:
            logger.warning("Cleared %s invalid image path record(s) for message %s", cleared, message_id)
        return cleared
    except Exception:
        connection.rollback()
        logger.exception("Could not clear invalid image path for message %s", message_id)
        raise
    finally:
        cursor.close()


def repair_stored_offer_image_paths(connection, image_storage):
    """Canonicalize valid paths and clear only image paths whose files fail validation."""
    cursor = connection.cursor()
    repaired = cleared = 0
    try:
        cursor.execute("SELECT telegram_offer_id, image_url FROM telegram_offers WHERE image_url IS NOT NULL")
        records = cursor.fetchall()
        for record in records:
            if isinstance(record, dict):
                offer_id, old_path = record["telegram_offer_id"], record["image_url"]
            else:
                offer_id, old_path = record
            new_path = image_storage.existing_public_path(old_path)
            if new_path == old_path:
                continue
            placeholder = "?" if isinstance(connection, sqlite3.Connection) else "%s"
            cursor.execute(
                f"UPDATE telegram_offers SET image_url = {placeholder} WHERE telegram_offer_id = {placeholder}",
                (new_path, offer_id),
            )
            if new_path:
                repaired += 1
            else:
                cleared += 1
        connection.commit()
    except Exception:
        connection.rollback()
        logger.exception("Could not repair stored offer image paths")
        raise
    finally:
        cursor.close()
    if repaired or cleared:
        logger.info("Repaired %s offer image paths and cleared %s invalid paths", repaired, cleared)
    return {"repaired": repaired, "cleared": cleared}


async def _download_offer_image(client, message, image_storage):
    """Download and persist a Telegram photo or image document, with diagnostics."""
    media_info = _image_media_info(message)
    if not media_info:
        return None
    try:
        image_bytes = await client.download_media(message, file=bytes)
        image_path = image_storage.save_bytes(image_bytes, content_type=media_info["mime_type"])
        if image_path:
            logger.info("Stored offer image for message %s at %s", message.id, image_path)
        else:
            logger.warning("No usable image bytes were stored for message %s", message.id)
        return image_path
    except Exception:
        logger.exception("Could not download or store offer image for message %s", message.id)
        return None


def _album_positions(messages):
    """Assign zero-based positions in the fetched sequence within each album."""
    next_position = {}
    positions = {}
    for message in messages:
        grouped_id = getattr(message, "grouped_id", None)
        if grouped_id is None:
            positions[id(message)] = None
            continue
        positions[id(message)] = next_position.get(grouped_id, 0)
        next_position[grouped_id] = positions[id(message)] + 1
    return positions


def _stored_image_metadata(image_storage, image_path):
    """Read hash and format only after the storage service validates a path."""
    canonical_path = image_storage.existing_public_path(image_path)
    if not canonical_path:
        return None
    filename = Path(canonical_path).name
    try:
        image_bytes = (image_storage.upload_dir / filename).read_bytes()
    except OSError:
        logger.exception("Could not read a previously stored Telegram image")
        return None
    extension = Path(filename).suffix.lower()
    image_format = _IMAGE_FORMAT_BY_EXTENSION.get(extension)
    if not image_format or not image_bytes:
        logger.error("Previously stored Telegram image has an unsupported format or is empty")
        return None
    return {
        "local_image_path": canonical_path,
        "content_hash": hashlib.sha256(image_bytes).hexdigest(),
        "image_format": image_format,
    }


def _select_reusable_record(records, grouped_id, album_position):
    if not records:
        return None
    exact = [
        record for record in records
        if record.get("telegram_grouped_id") == grouped_id
        and record.get("album_position") == album_position
    ]
    if exact:
        return exact[0]
    # Telethon's Message model has one media object. If old or manually seeded
    # rows contain more than one candidate for it, prefer a valid stored file
    # over downloading and duplicating the same immutable message media.
    return records[0]


def _legacy_image_path(connection, message_id):
    """Read a single legacy message image path for reuse; never update offers."""
    cursor = connection.cursor()
    try:
        placeholder = "?" if isinstance(connection, sqlite3.Connection) else "%s"
        cursor.execute(
            f"SELECT DISTINCT image_url FROM telegram_offers WHERE telegram_message_id={placeholder} AND image_url IS NOT NULL",
            (message_id,),
        )
        rows = cursor.fetchall()
        paths = [row.get("image_url") if isinstance(row, dict) else row[0] for row in rows]
        paths = list(dict.fromkeys(path for path in paths if path))
        return paths[0] if len(paths) == 1 else None
    except Exception:
        logger.exception("Could not inspect a legacy image path for message %s", message_id)
        return None
    finally:
        cursor.close()


async def capture_telegram_media(connection, client, messages, image_storage=None):
    """Download or reuse individual Telegram images and store only media metadata.

    This function does not create product-image matches or write image paths to
    telegram_offers. Each Telegram Message contributes at most its one media
    object; album members arrive as separate messages with a shared grouped_id.
    """
    image_storage = image_storage or LocalOfferImageStorage()
    positions = _album_positions(messages)
    captured = []
    for message in messages:
        try:
            media_info = _image_media_info(message)
            if not media_info:
                continue
            grouped_id = getattr(message, "grouped_id", None)
            album_position = positions[id(message)]
            records = list_media_records(connection, message.id)
            reusable = _select_reusable_record(records, grouped_id, album_position)
            stored = _stored_image_metadata(image_storage, reusable.get("local_image_path")) if reusable else None

            if stored is None and not records:
                legacy_path = _legacy_image_path(connection, message.id)
                if legacy_path:
                    stored = _stored_image_metadata(image_storage, legacy_path)

            if stored is None:
                try:
                    image_bytes = await client.download_media(message, file=bytes)
                except Exception:
                    logger.exception("Telegram image download failed for message %s", message.id)
                    continue
                if not image_bytes:
                    logger.error("Telegram returned no image data for message %s", message.id)
                    continue
                try:
                    local_path = image_storage.save_bytes(image_bytes, content_type=media_info["mime_type"])
                except Exception:
                    logger.exception("Image storage failed for Telegram message %s", message.id)
                    continue
                if not local_path:
                    logger.error("Image validation or storage rejected media from message %s", message.id)
                    continue
                extension = Path(local_path).suffix.lower()
                image_format = _IMAGE_FORMAT_BY_EXTENSION.get(extension)
                if not image_format:
                    logger.error("Stored media from message %s has unsupported image format %s", message.id, extension)
                    continue
                stored = {
                    "local_image_path": local_path,
                    "content_hash": hashlib.sha256(image_bytes).hexdigest(),
                    "image_format": image_format,
                }

            record_data = {
                "telegram_message_id": message.id,
                "telegram_grouped_id": grouped_id,
                "album_position": album_position,
                "mime_type": media_info["mime_type"],
                "original_filename": media_info["original_filename"],
                **stored,
            }
            try:
                media_id = save_media_record(connection, record_data)
            except Exception:
                logger.exception("Could not save media metadata for Telegram message %s", message.id)
                continue
            captured.append({"media_id": media_id, **record_data})
        except Exception:
            logger.exception("Could not process Telegram media for message %s", getattr(message, "id", "unknown"))
            continue
    return captured


def _message_links(message):
    """Return visible URLs and URLs embedded in Telegram text entities."""
    links = list(URL_RE.findall(message.message or ""))
    for entity in message.entities or []:
        url = getattr(entity, "url", None)
        if url:
            links.append(url)
    return unique_retailer_urls(links)


async def fetch_latest_offers():
    load_dotenv(PROJECT_DIR / ".env")
    api_id = os.getenv("TELEGRAM_API_ID", "").strip()
    api_hash = os.getenv("TELEGRAM_API_HASH", "").strip()

    if not api_id or not api_hash:
        print("Telegram credentials are missing. Set TELEGRAM_API_ID and TELEGRAM_API_HASH in the project .env file.")
        return
    try:
        api_id = int(api_id)
    except ValueError:
        print("TELEGRAM_API_ID must be a number. Check the project .env file.")
        return

    client = TelegramClient(str(SESSION_PATH), api_id, api_hash)
    try:
        await client.connect()

        # Telethon stores authorization in SESSION_PATH, so later runs reuse it.
        if not await client.is_user_authorized():
            print("Sign in to Telegram to authorize this local session.")
            print("At the phone number prompt, enter your number with its country code.")
            phone = input("Telegram phone number: ").strip()

            await client.send_code_request(phone)
            print("Telegram sent a verification code to your account.")
            print("Enter the latest code below. The code is used only to sign in.")
            code = input("Telegram verification code: ").strip()

            try:
                await client.sign_in(phone=phone, code=code)
            except SessionPasswordNeededError:
                print("Two-step verification is enabled for this Telegram account.")
                print("Enter your Telegram password; it will not be displayed.")
                password = getpass.getpass("Telegram 2-step verification password: ")
                await client.sign_in(password=password)

        if not await client.is_user_authorized():
            print("Telegram authorization did not complete. Please try again.")
            return

        channel = await client.get_entity(CHANNEL)
        messages = await client.get_messages(channel, limit=10)

        if not messages:
            print(f"No messages were returned from {CHANNEL}.")
            return

        connection = get_db_connection()
        try:
            image_storage = LocalOfferImageStorage()
            captured_media = await capture_telegram_media(connection, client, messages, image_storage)
            logger.info("Captured %s Telegram media record(s)", len(captured_media))
            enriched_messages = [
                {
                    "id": message.id,
                    "message": message.message,
                    "date": message.date,
                    "photo": bool(_image_media_info(message)),
                    "entities": getattr(message, "entities", None) or [],
                }
                for message in messages
            ]
            parsed_offers = ingest_messages(connection, enriched_messages)
            print(f"Stored or updated {len(parsed_offers)} Telegram offer(s).")
        finally:
            connection.close()

        for message in messages:
            print(f"Message ID: {message.id}")
            print(f"Message date: {message.date}")
            print(f"Offer message:\n{message.message or '[No text]'}")
            print(f"Contains product image: {'Yes' if _image_media_info(message) else 'No'}")
            links = _message_links(message)
            print("Available message links:")
            if links:
                for link in links:
                    print(f"  {link}")
            else:
                print("  None")
            print("-" * 60)
    except AuthKeyUnregisteredError:
        print("Telegram rejected the saved session. Sign in again to create a new authorized session.")
    except PhoneNumberInvalidError:
        print("Telegram rejected the phone number. Include the country code and try again.")
    except PhoneCodeInvalidError:
        print("Telegram rejected the verification code. Run the script again and enter the latest code.")
    except PhoneCodeExpiredError:
        print("The Telegram verification code expired. Run the script again to request a new code.")
    except (SessionPasswordNeededError, PasswordHashInvalidError):
        print("Telegram two-step verification failed. Check the password and try again.")
    except FloodWaitError as exc:
        print(f"Telegram rate limited the request. Retry after {exc.seconds} seconds.")
    except (ChannelInvalidError, ValueError) as exc:
        print(f"Could not access {CHANNEL} ({type(exc).__name__}).")
    except RPCError as exc:
        print(f"Telegram API error ({type(exc).__name__}). Check channel access and try again.")
    except OSError as exc:
        print(f"Could not connect to Telegram ({type(exc).__name__}).")
    except (EOFError, KeyboardInterrupt):
        print("Telegram sign-in was cancelled before it completed.")
    except Exception as exc:
        print(f"Unexpected Telegram connection error ({type(exc).__name__}).")
    finally:
        if client.is_connected():
            await client.disconnect()


if __name__ == "__main__":
    asyncio.run(fetch_latest_offers())
