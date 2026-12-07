"""Conservative matching proposals for captured Telegram offer images.

This module never contacts Telegram or changes offer rows. It evaluates only
stored offer/media metadata and writes explicit match-review records when asked.
"""

import re
import sqlite3
import logging
from pathlib import PurePosixPath

from services.telegram_offer_media_storage import save_media_match


logger = logging.getLogger(__name__)
_IMAGE_FORMATS = {"jpg", "jpeg", "png", "webp"}
_WORD_RE = re.compile(r"[a-z0-9]+")
_COLLAGE_RE = re.compile(r"\b(?:collage|product montage|multiple products)\b", re.I)
_CONFIRM_THRESHOLD = 0.90


def _value(item, *names):
    for name in names:
        value = item.get(name) if isinstance(item, dict) else getattr(item, name, None)
        if value is not None:
            return value
    return None


def _words(value):
    return _WORD_RE.findall(str(value or "").lower())


def _phrase_match(product_name, evidence):
    """Return token overlap, phrase occurrence and complete-text equality."""
    product_words = _words(product_name)
    evidence_words = _words(evidence)
    if not product_words or not evidence_words:
        return 0.0, False
    product = " ".join(product_words)
    text = " ".join(evidence_words)
    full_phrase = re.search(r"(?<![a-z0-9])" + re.escape(product) + r"(?![a-z0-9])", text) is not None
    overlap = len(set(product_words) & set(evidence_words)) / len(set(product_words))
    return overlap, full_phrase, product == text


def _evidence_for(media, offer):
    name = _value(offer, "product_name")
    caption = _value(media, "caption", "media_caption")
    associated_text = _value(media, "associated_text", "media_text")
    filename = _value(media, "original_filename")
    evidence = []
    if caption:
        evidence.append(("caption", caption))
    if associated_text:
        evidence.append(("text_reference", associated_text))
    if filename:
        evidence.append(("filename", re.sub(r"\.[^.]+$", "", filename)))

    best_score = 0.0
    best_method = None
    for source, text in evidence:
        overlap, phrase, exact = _phrase_match(name, text)
        if phrase:
            if exact:
                score = 0.99 if source in {"caption", "text_reference"} else 0.95
            else:
                score = 0.96 if source in {"caption", "text_reference"} else 0.92
            method = "caption_exact_match" if source == "caption" else (
                "filename_exact_match" if source == "filename" else "text_reference_match"
            )
        elif overlap >= 0.60 and len(set(_words(name)) & set(_words(text))) >= 2:
            score = min(0.84, 0.55 + overlap * 0.25)
            method = "caption_partial_review" if source != "filename" else "filename_partial_review"
        else:
            continue
        if score > best_score:
            best_score, best_method = score, method
    return best_score, best_method


def _group_key(item, *, is_media):
    grouped_id = _value(item, "telegram_grouped_id", "grouped_id") if is_media else None
    if grouped_id is not None:
        return ("album", grouped_id)
    return ("message", _value(item, "telegram_message_id", "message_id"))


def _valid_media(media):
    image_format = str(_value(media, "image_format") or "").lower().lstrip(".")
    local_path = _value(media, "local_image_path", "image_path")
    media_id = _value(media, "media_id", "id")
    normalized_path = local_path.replace("\\", "/") if isinstance(local_path, str) else ""
    path = PurePosixPath(normalized_path)
    return (
        isinstance(media_id, int) and not isinstance(media_id, bool) and media_id > 0
        and image_format in _IMAGE_FORMATS
        and not path.is_absolute() and ".." not in path.parts
        and len(path.parts) == 3 and path.parts[:2] == ("uploads", "offers")
    )


def propose_matches(offers, media_items):
    """Return conservative match proposals without writing to the database.

    Exact/caption evidence can confirm a unique match. Weak but relevant text
    produces pending review proposals. Album order is deliberately ignored.
    """
    offers = list(offers or [])
    media_items = [item for item in (media_items or []) if _valid_media(item)]
    media_by_group = {}
    offers_by_message = {}
    for item in media_items:
        media_by_group.setdefault(_group_key(item, is_media=True), []).append(item)
    for offer in offers:
        message_id = _value(offer, "telegram_message_id", "message_id")
        if message_id is not None:
            offers_by_message.setdefault(message_id, []).append(offer)

    proposals = []
    for group_key, group_media in media_by_group.items():
        message_ids = {
            _value(item, "telegram_message_id", "message_id") for item in group_media
        }
        group_offers = []
        for message_id in message_ids:
            group_offers.extend(offers_by_message.get(message_id, []))
        products = [
            offer for offer in group_offers
            if _value(offer, "offer_type") != "general_discount"
            and _value(offer, "product_name")
            and _value(offer, "telegram_offer_id", "offer_id") is not None
        ]
        # Preserve input order while collapsing repeated offer IDs.
        products = list({
            _value(offer, "telegram_offer_id", "offer_id"): offer for offer in products
        }.values())
        if not products:
            continue

        for media in group_media:
            media_id = _value(media, "media_id", "id")
            descriptive_text = " ".join(str(_value(media, field) or "") for field in (
                "caption", "media_caption", "associated_text", "media_text", "original_filename"
            ))
            if _value(media, "is_collage") or _COLLAGE_RE.search(descriptive_text):
                logger.info("Skipping collage-like Telegram media %s", media_id)
                continue

            if len(products) == 1 and len(group_media) == 1:
                offer = products[0]
                proposals.append({
                    "media_id": media_id,
                    "telegram_offer_id": _value(offer, "telegram_offer_id", "offer_id"),
                    "matching_method": "single_product_single_image",
                    "confidence_score": 0.99,
                    "review_status": "confirmed",
                    "reason": "one product and one valid image in the message or album group",
                })
                continue

            scored = []
            for offer in products:
                score, method = _evidence_for(media, offer)
                if method:
                    scored.append((score, method, offer))
            if not scored:
                continue
            scored.sort(key=lambda candidate: candidate[0], reverse=True)
            top_score = scored[0][0]
            tied = [entry for entry in scored if top_score - entry[0] < 0.025]
            if top_score >= _CONFIRM_THRESHOLD and len(tied) == 1:
                score, method, offer = tied[0]
                proposals.append({
                    "media_id": media_id,
                    "telegram_offer_id": _value(offer, "telegram_offer_id", "offer_id"),
                    "matching_method": method,
                    "confidence_score": round(score, 4),
                    "review_status": "confirmed",
                    "reason": "unique exact product-name evidence",
                })
            else:
                # Keep only text-supported candidates in review; never guess
                # from album position or fan one image out to every product.
                for score, method, offer in tied:
                    proposals.append({
                        "media_id": media_id,
                        "telegram_offer_id": _value(offer, "telegram_offer_id", "offer_id"),
                        "matching_method": method,
                        "confidence_score": round(score, 4),
                        "review_status": "pending",
                        "reason": "ambiguous or weak product-name evidence requires review",
                    })
    return proposals


def _fetch_rows(connection, query, params=()):
    cursor = connection.cursor()
    try:
        cursor.execute(query, params)
        rows = cursor.fetchall()
        if rows and isinstance(rows[0], dict):
            return rows
        columns = [column[0] for column in cursor.description]
        return [dict(zip(columns, row)) for row in rows]
    finally:
        cursor.close()


def load_matching_inputs(connection):
    """Load existing offer and media metadata; captions are not in current schema."""
    offers = _fetch_rows(connection, """SELECT telegram_offer_id, telegram_message_id,
        product_name, original_message, offer_type FROM telegram_offers""")
    media = _fetch_rows(connection, """SELECT media_id, telegram_message_id,
        telegram_grouped_id, album_position, original_filename, image_format,
        local_image_path FROM telegram_offer_media""")
    return offers, media


def persist_proposals(connection, proposals):
    """Persist safe proposals while preserving confirmed and rejected review state."""
    persisted = skipped = 0
    checked_media = {}
    for proposal in proposals:
        media_id = proposal["media_id"]
        if media_id not in checked_media:
            placeholder = "?" if isinstance(connection, sqlite3.Connection) else "%s"
            rows = _fetch_rows(
                connection,
                f"SELECT telegram_offer_id, review_status FROM telegram_offer_media_matches WHERE media_id={placeholder}",
                (media_id,),
            )
            checked_media[media_id] = rows
        existing = checked_media[media_id]
        if any(row["review_status"] == "confirmed" for row in existing):
            skipped += 1
            continue
        same = next((row for row in existing if row["telegram_offer_id"] == proposal["telegram_offer_id"]), None)
        if same and same["review_status"] == "rejected":
            skipped += 1
            continue
        try:
            save_media_match(
                connection,
                media_id=media_id,
                telegram_offer_id=proposal["telegram_offer_id"],
                matching_method=proposal["matching_method"],
                confidence_score=proposal["confidence_score"],
                review_status=proposal["review_status"],
            )
            persisted += 1
            if same:
                same["review_status"] = proposal["review_status"]
            else:
                existing.append({
                    "telegram_offer_id": proposal["telegram_offer_id"],
                    "review_status": proposal["review_status"],
                })
        except Exception:
            logger.exception("Could not persist media match for media %s and offer %s", media_id, proposal["telegram_offer_id"])
            raise
    return {"persisted": persisted, "skipped": skipped}


def match_stored_media(connection):
    """Evaluate database records and save confirmed or review-needed matches."""
    offers, media_items = load_matching_inputs(connection)
    proposals = propose_matches(offers, media_items)
    outcome = persist_proposals(connection, proposals)
    return {"proposals": proposals, **outcome}
