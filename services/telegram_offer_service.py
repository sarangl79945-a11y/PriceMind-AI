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
TELEGRAM_DEAL_CHANNELS = (
    "@lootscanner",
    "@tech24deals",
    "@dealdost",
    "@techfactsdeals",
    "@ind_loot_deals",
    "@powerloot",
)
logger = logging.getLogger(__name__)


async def audit_channel_accessibility(client, channels=TELEGRAM_DEAL_CHANNELS):
    """Check accessibility, newest/oldest message dates, and total count for each channel."""
    results = []
    for ch in channels:
        try:
            entity = await client.get_entity(ch)
            newest = await client.get_messages(entity, limit=1)
            total = getattr(newest, "total", None)
            newest_date = newest[0].date.isoformat() if newest else None
            oldest = await client.get_messages(entity, limit=1, reverse=True)
            oldest_date = oldest[0].date.isoformat() if oldest else None
            results.append({
                "channel": ch,
                "accessible": True,
                "total_messages": total,
                "oldest_date": oldest_date,
                "newest_date": newest_date,
            })
        except Exception as exc:
            results.append({
                "channel": ch,
                "accessible": False,
                "error": type(exc).__name__,
            })
    return results


def _load_candidate_products(connection):
    """Load (product_id, product_name) candidates for offer matching, if available."""
    if connection is None:
        return []
    cursor = None
    try:
        cursor = connection.cursor()
        cursor.execute("SELECT product_id, product_name FROM products")
        rows = cursor.fetchall()
        candidates = []
        for row in rows:
            if isinstance(row, dict):
                candidates.append(row)
            else:
                candidates.append({"product_id": row[0], "product_name": row[1]})
        return candidates
    except Exception:
        return []
    finally:
        if cursor is not None:
            cursor.close()


def get_last_ingested_message_id(connection):
    """Return the highest telegram_message_id stored in telegram_offers, or 0."""
    if connection is None:
        return 0
    cursor = None
    try:
        cursor = connection.cursor()
        cursor.execute("SELECT COALESCE(MAX(telegram_message_id), 0) FROM telegram_offers")
        row = cursor.fetchone()
        if not row:
            return 0
        return int(row[0] if not isinstance(row, dict) else next(iter(row.values())) or 0)
    except Exception:
        return 0
    finally:
        if cursor is not None:
            cursor.close()


async def fetch_historical_messages(
    client,
    channel,
    connection,
    *,
    batch_size=50,
    max_messages=200,
    min_id=0,
    max_id=0,
    max_flood_wait=60,
):
    """Fetch and ingest Telegram messages in bounded, idempotent batches."""
    batch_size = max(1, int(batch_size))
    max_messages = max(1, int(max_messages))
    current_max_id = int(max_id or 0)
    min_id = int(min_id or 0)

    batches = 0
    messages_fetched = 0
    offers_ingested = 0
    last_message_id = None

    while messages_fetched < max_messages:
        limit = min(batch_size, max_messages - messages_fetched)
        kwargs = {"limit": limit}
        if current_max_id > 0:
            kwargs["max_id"] = current_max_id
        if min_id > 0:
            kwargs["min_id"] = min_id

        try:
            messages = await client.get_messages(channel, **kwargs)
        except FloodWaitError as exc:
            wait_seconds = int(getattr(exc, "seconds", 0) or 0)
            if wait_seconds > max_flood_wait:
                logger.warning("Stopping collection: FloodWaitError (%ss) exceeds cap.", wait_seconds)
                break
            await asyncio.sleep(wait_seconds + 1)
            continue

        if not messages:
            break

        batches += 1
        messages_fetched += len(messages)
        enriched_messages = [
            {
                "id": msg.id,
                "message": getattr(msg, "message", None),
                "date": getattr(msg, "date", None),
                "photo": bool(_image_media_info(msg)),
                "entities": getattr(msg, "entities", None) or [],
            }
            for msg in messages
        ]
        parsed_offers = ingest_messages(connection, enriched_messages)
        offers_ingested += len(parsed_offers)

        oldest_id = min(msg.id for msg in messages)
        last_message_id = oldest_id if last_message_id is None else min(last_message_id, oldest_id)
        if len(messages) < limit or oldest_id <= 1:
            break
        current_max_id = oldest_id

    return {
        "batches": batches,
        "messages_fetched": messages_fetched,
        "offers_ingested": offers_ingested,
        "last_message_id": last_message_id,
    }


def get_channel_checkpoint(connection, channel_identity):
    """Return the last processed message ID for channel_identity, falling back to telegram_offers."""
    if connection is None:
        return 0
    cursor = None
    try:
        cursor = connection.cursor()
        placeholder = "?" if isinstance(connection, sqlite3.Connection) else "%s"
        cursor.execute(
            f"SELECT last_message_id FROM telegram_ingestion_checkpoints WHERE channel_identity = {placeholder}",
            (str(channel_identity),),
        )
        row = cursor.fetchone()
        if row:
            return int(row[0] if not isinstance(row, dict) else row["last_message_id"] or 0)
    except Exception:
        pass
    finally:
        if cursor is not None:
            cursor.close()
    return get_last_ingested_message_id(connection)


def update_channel_checkpoint(connection, channel_identity, last_message_id):
    """Advance the channel-scoped checkpoint only if last_message_id is greater."""
    if connection is None or not last_message_id:
        return False
    cursor = None
    try:
        cursor = connection.cursor()
        if isinstance(connection, sqlite3.Connection):
            cursor.execute(
                """INSERT INTO telegram_ingestion_checkpoints (channel_identity, last_message_id)
                   VALUES (?, ?)
                   ON CONFLICT(channel_identity) DO UPDATE SET
                   last_message_id = MAX(telegram_ingestion_checkpoints.last_message_id, excluded.last_message_id)""",
                (str(channel_identity), int(last_message_id)),
            )
        else:
            cursor.execute(
                """INSERT INTO telegram_ingestion_checkpoints (channel_identity, last_message_id)
                   VALUES (%s, %s)
                   ON DUPLICATE KEY UPDATE
                   last_message_id = GREATEST(last_message_id, VALUES(last_message_id))""",
                (str(channel_identity), int(last_message_id)),
            )
        connection.commit()
        return True
    except Exception:
        return False
    finally:
        if cursor is not None:
            cursor.close()


async def dry_run_historical_collection(
    client,
    channel,
    connection,
    *,
    batch_size=50,
    max_messages=200,
    max_flood_wait=60,
):
    """Inspect historical messages and report counts without writing to the database."""
    from services.telegram_product_matcher import match_offer_to_product

    batch_size = max(1, int(batch_size))
    max_messages = max(1, int(max_messages))
    candidates = _load_candidate_products(connection)
    current_max_id = 0
    messages_fetched = 0
    valid_offers = 0
    messages_with_offers = 0
    matched = 0
    review = 0
    unmatched = 0
    skipped_no_offer = 0

    while messages_fetched < max_messages:
        limit = min(batch_size, max_messages - messages_fetched)
        kwargs = {"limit": limit}
        if current_max_id > 0:
            kwargs["max_id"] = current_max_id
        try:
            messages = await client.get_messages(channel, **kwargs)
        except FloodWaitError as exc:
            wait_seconds = int(getattr(exc, "seconds", 0) or 0)
            if wait_seconds > max_flood_wait:
                break
            await asyncio.sleep(wait_seconds + 1)
            continue

        if not messages:
            break

        messages_fetched += len(messages)
        enriched = [
            {
                "id": msg.id,
                "message": getattr(msg, "message", None),
                "date": getattr(msg, "date", None),
                "photo": bool(_image_media_info(msg)),
                "entities": getattr(msg, "entities", None) or [],
            }
            for msg in messages
        ]
        parsed = parse_messages(enriched)
        valid_msg_ids = set()
        for offer in parsed:
            if offer.get("product_name") and offer.get("price") is not None:
                valid_offers += 1
                valid_msg_ids.add(offer.get("telegram_message_id"))
                res = match_offer_to_product(offer.get("product_name"), candidates)
                if res["match_status"] == "matched":
                    matched += 1
                elif res["match_status"] == "review":
                    review += 1
                else:
                    unmatched += 1
        messages_with_offers += len(valid_msg_ids)
        skipped_no_offer += sum(1 for m in messages if m.id not in valid_msg_ids)

        oldest_id = min(msg.id for msg in messages)
        if len(messages) < limit or oldest_id <= 1:
            break
        current_max_id = oldest_id

    return {
        "messages_fetched": messages_fetched,
        "messages_with_offers": messages_with_offers,
        "valid_offers": valid_offers,
        "matched": matched,
        "review": review,
        "unmatched": unmatched,
        "skipped_no_offer": skipped_no_offer,
    }
async def dry_run_date_range_collection(
    client,
    channels,
    connection,
    *,
    start_date,
    end_date,
    batch_size=100,
    max_flood_wait=60,
    request_timeout=90,
    max_retries=3,
):
    """Run a read-only date-bounded dry run across multiple Telegram channels."""
    from datetime import timezone
    from services.telegram_product_matcher import match_offer_to_product

    def _to_utc(dt):
        if dt is None:
            return None
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)

    start_dt = _to_utc(start_date)
    end_dt = _to_utc(end_date)
    if start_dt is None or end_dt is None:
        raise ValueError("start_date and end_date are required")
    if start_dt > end_dt:
        raise ValueError("start_date must be earlier than or equal to end_date")

    batch_size = max(1, int(batch_size))
    request_timeout = max(1, int(request_timeout))
    max_retries = max(1, int(max_retries))
    candidates = _load_candidate_products(connection)

    per_channel = []
    totals = {
        "messages_examined": 0,
        "messages_with_offers": 0,
        "valid_offers": 0,
        "matched": 0,
        "review": 0,
        "unmatched": 0,
        "skipped_no_offer": 0,
        "parsing_failures": 0,
    }

    print("\nStarting read-only Telegram historical dry run...", flush=True)
    print(f"Date range: {start_dt.isoformat()} to {end_dt.isoformat()}", flush=True)

    for channel_index, ch in enumerate(channels, start=1):
        ch_stats = {
            "channel": ch,
            "messages_examined": 0,
            "messages_with_offers": 0,
            "valid_offers": 0,
            "matched": 0,
            "review": 0,
            "unmatched": 0,
            "skipped_no_offer": 0,
            "parsing_failures": 0,
            "batches": 0,
            "oldest_date": None,
            "newest_date": None,
            "error": None,
        }

        print(f"\n[{channel_index}/{len(channels)}] Starting channel: {ch}", flush=True)
        current_max_id = 0
        reached_start = False

        try:
            while not reached_start:
                kwargs = {"limit": batch_size}
                if current_max_id > 0:
                    kwargs["max_id"] = current_max_id

                retry_count = 0
                while True:
                    try:
                        messages = await asyncio.wait_for(
                            client.get_messages(ch, **kwargs),
                            timeout=request_timeout,
                        )
                        break
                    except FloodWaitError as exc:
                        wait_seconds = int(getattr(exc, "seconds", 0) or 0)
                        if wait_seconds > max_flood_wait:
                            ch_stats["error"] = f"FloodWaitError({wait_seconds}s) exceeds limit"
                            messages = None
                            break
                        print(f"FloodWait: pausing {wait_seconds + 1}s for {ch}", flush=True)
                        await asyncio.sleep(wait_seconds + 1)
                    except asyncio.TimeoutError:
                        retry_count += 1
                        if retry_count >= max_retries:
                            ch_stats["error"] = f"Request timed out after {max_retries} attempts"
                            messages = None
                            break
                        print(f"Request timeout for {ch}; retry {retry_count}/{max_retries}", flush=True)
                        await asyncio.sleep(3 * retry_count)
                    except Exception as exc:
                        error_name = type(exc).__name__
                        if error_name not in {"PersistentTimestampOutdatedError", "ServerError"}:
                            raise
                        retry_count += 1
                        if retry_count >= max_retries:
                            ch_stats["error"] = f"{error_name} after {max_retries} attempts: {exc}"
                            messages = None
                            break
                        print(f"Temporary Telegram error {error_name}; retry {retry_count}/{max_retries}", flush=True)
                        await asyncio.sleep(5 * retry_count)

                if messages is None:
                    break
                if not messages:
                    print(f"No more messages returned for {ch}.", flush=True)
                    break

                ch_stats["batches"] += 1
                in_range = []
                for msg in messages:
                    msg_dt = _to_utc(getattr(msg, "date", None))
                    if msg_dt is None:
                        continue
                    if msg_dt > end_dt:
                        continue
                    if msg_dt < start_dt:
                        reached_start = True
                        continue
                    in_range.append(msg)
                    iso = msg_dt.isoformat()
                    if ch_stats["newest_date"] is None or iso > ch_stats["newest_date"]:
                        ch_stats["newest_date"] = iso
                    if ch_stats["oldest_date"] is None or iso < ch_stats["oldest_date"]:
                        ch_stats["oldest_date"] = iso

                if in_range:
                    ch_stats["messages_examined"] += len(in_range)
                    enriched = [
                        {
                            "id": m.id,
                            "message": getattr(m, "message", None),
                            "date": getattr(m, "date", None),
                            "photo": bool(_image_media_info(m)),
                            "entities": getattr(m, "entities", None) or [],
                        }
                        for m in in_range
                    ]
                    try:
                        parsed = parse_messages(enriched)
                    except Exception as exc:
                        print(f"Parsing error in {ch}: {type(exc).__name__}: {exc}", flush=True)
                        ch_stats["parsing_failures"] += len(in_range)
                        parsed = []

                    valid_msg_ids = set()
                    for offer in parsed:
                        if offer.get("product_name") and offer.get("price") is not None:
                            ch_stats["valid_offers"] += 1
                            valid_msg_ids.add(offer.get("telegram_message_id"))
                            res = match_offer_to_product(offer.get("product_name"), candidates)
                            if res["match_status"] == "matched":
                                ch_stats["matched"] += 1
                            elif res["match_status"] == "review":
                                ch_stats["review"] += 1
                            else:
                                ch_stats["unmatched"] += 1

                    ch_stats["messages_with_offers"] += len(valid_msg_ids)
                    ch_stats["skipped_no_offer"] += sum(
                        1 for m in in_range if m.id not in valid_msg_ids
                    )

                print(
                    f"  Batch {ch_stats['batches']}: fetched={len(messages)}, "
                    f"in_range={len(in_range)}, offers={ch_stats['valid_offers']}, "
                    f"matched={ch_stats['matched']}",
                    flush=True,
                )

                oldest_id = min(m.id for m in messages)
                if len(messages) < batch_size or oldest_id <= 1:
                    break
                current_max_id = oldest_id

        except Exception as exc:
            ch_stats["error"] = f"{type(exc).__name__}: {exc}"
            print(f"Channel error for {ch}: {ch_stats['error']}", flush=True)

        per_channel.append(ch_stats)
        for key in totals:
            totals[key] += ch_stats[key]

        print(
            f"Finished {ch}: examined={ch_stats['messages_examined']}, "
            f"valid_offers={ch_stats['valid_offers']}, error={ch_stats['error']}",
            flush=True,
        )

    print("\nHistorical dry run finished. No offers were imported.", flush=True)
    return {"channels": per_channel, "totals": totals}


async def collect_incremental_messages(
    client,
    channel,
    connection,
    *,
    batch_size=50,
    max_messages=200,
):
    """Fetch only messages newer than the channel's last processed checkpoint."""
    last_id = get_channel_checkpoint(connection, channel)
    summary = await fetch_historical_messages(
        client,
        channel,
        connection,
        batch_size=batch_size,
        max_messages=max_messages,
        min_id=last_id,
    )
    if summary["messages_fetched"] > 0:
        newest_id = max(last_id, summary.get("last_message_id") or 0)
        if newest_id > last_id:
            update_channel_checkpoint(connection, channel, newest_id)
    return summary


def ingest_messages(connection, messages, candidate_products=None):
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
    if candidate_products is None:
        candidate_products = _load_candidate_products(connection)
    save_message_offers(connection, parsed_offers, candidate_products=candidate_products)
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