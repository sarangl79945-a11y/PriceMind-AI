"""Deterministic fingerprints for raw automatic price-history observations."""

import hashlib
import json
from collections.abc import Mapping
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation


FINGERPRINT_FORMAT_VERSION = 2
_FINGERPRINT_DOMAIN = "pricemind-ai:automatic-price-history"
_OBSERVATION_FIELDS = (
    "history_id",
    "product_id",
    "store_id",
    "price",
    "recorded_at",
    "tracking_source",
    "collection_run_id",
)
_COLLECTION_RUN_FIELDS = ("collection_run_id", "status", "completed_at")
_TRACKING_SOURCES = {"automatic", "manual", "legacy"}


def fingerprint_automatic_history(
    observations,
    collection_runs=None,
    *,
    format_version=FINGERPRINT_FORMAT_VERSION,
):
    """Return a domain-separated SHA-256 digest for automatic history.

    ``observations`` and ``collection_runs`` are iterables of already-retrieved
    mapping rows. Observations use the fields ``history_id``, ``product_id``,
    ``store_id``, ``price``, ``recorded_at``, ``tracking_source``, and
    ``collection_run_id``. Runs use ``collection_run_id``, ``status``, and
    ``completed_at``. Invalid automatic observations are included; only manual
    and legacy rows are excluded. Missing required keys and unsupported row
    types raise ``ValueError`` and ``TypeError``, respectively. Float prices
    raise ``TypeError`` because they cannot guarantee exact decimal input.

    The returned digest remains a 64-character hexadecimal string. Callers
    persisting it must store ``FINGERPRINT_FORMAT_VERSION`` separately; the
    version is included in the hash input but cannot be recovered from the
    digest.
    """
    if (
        isinstance(format_version, bool)
        or not isinstance(format_version, int)
        or format_version < 1
    ):
        raise ValueError("format_version must be a positive integer")

    runs_by_id = _index_collection_runs(
        collection_runs if collection_runs is not None else ()
    )
    encoded_rows = []
    for row in _iter_rows(observations, "observations"):
        if not isinstance(row, Mapping):
            raise TypeError("Each observation must be a mapping")
        _require_fields(row, _OBSERVATION_FIELDS, "observation")
        source = row["tracking_source"]
        if not isinstance(source, str) or source.casefold() not in _TRACKING_SOURCES:
            raise ValueError(
                "tracking_source must be 'automatic', 'manual', or 'legacy'"
            )
        if source.casefold() != "automatic":
            continue

        run_id = row["collection_run_id"]
        run_metadata = runs_by_id.get(_identifier_key(run_id))
        record = [
            ["history_id", _canonical_identifier(row["history_id"])],
            ["product_id", _canonical_identifier(row["product_id"])],
            ["store_id", _canonical_identifier(row["store_id"])],
            ["price", _canonical_decimal(row["price"])],
            ["recorded_at", _canonical_timestamp(row["recorded_at"])],
            ["tracking_source", "automatic"],
            ["collection_run_id", _canonical_identifier(run_id)],
            [
                "collection_status",
                _canonical_status(
                    run_metadata["status"] if run_metadata is not None else _MISSING
                ),
            ],
            [
                "collection_completed_at",
                _canonical_timestamp(
                    run_metadata["completed_at"]
                    if run_metadata is not None else _MISSING
                ),
            ],
        ]
        encoded_rows.append(
            json.dumps(
                record,
                ensure_ascii=False,
                separators=(",", ":"),
                allow_nan=False,
            ).encode("utf-8")
        )

    encoded_rows.sort()
    digest = hashlib.sha256()
    digest.update(f"{_FINGERPRINT_DOMAIN}:v{format_version}\n".encode("ascii"))
    for encoded_row in encoded_rows:
        digest.update(len(encoded_row).to_bytes(8, byteorder="big"))
        digest.update(encoded_row)
    return digest.hexdigest()


class _MissingValue:
    """Sentinel for source metadata absent from a row or matching run."""


_MISSING = _MissingValue()


def _require_fields(row, required_fields, row_type):
    missing = [field for field in required_fields if field not in row]
    if missing:
        raise ValueError(
            f"{row_type} is missing required field(s): {', '.join(missing)}"
        )


def _iter_rows(rows, argument_name):
    if rows is None:
        return iter(())
    if isinstance(rows, (Mapping, str, bytes)):
        raise TypeError(f"{argument_name} must be an iterable of mapping rows")
    try:
        return iter(rows)
    except TypeError as error:
        raise TypeError(
            f"{argument_name} must be an iterable of mapping rows"
        ) from error


def _index_collection_runs(collection_runs):
    runs_by_id = {}
    for run in _iter_rows(collection_runs, "collection_runs"):
        if not isinstance(run, Mapping):
            raise TypeError("Each collection run must be a mapping")
        _require_fields(run, _COLLECTION_RUN_FIELDS, "collection run")
        run_id = _identifier_key(run["collection_run_id"])
        if run_id is None or run_id <= 0:
            raise ValueError("collection_run_id must be a positive integer")
        _canonical_status(run["status"])
        _canonical_timestamp(run["completed_at"])
        if run_id in runs_by_id:
            raise ValueError("Collection run IDs must be unique")
        runs_by_id[run_id] = run
    return runs_by_id


def _identifier_key(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            return int(value.strip(), 10)
        except ValueError:
            return None
    return None


def _canonical_identifier(value):
    if value is None:
        return ["null"]
    if isinstance(value, bool):
        return ["boolean", "true" if value else "false"]
    if isinstance(value, int):
        return ["integer", str(value)]
    if isinstance(value, str):
        try:
            return ["integer", str(int(value.strip(), 10))]
        except ValueError:
            return ["invalid-text", value]
    if isinstance(value, float):
        raise TypeError("Float identifiers are unsupported")
    if isinstance(value, Decimal):
        return ["invalid-number", _canonical_decimal(value)]
    raise TypeError("Unsupported identifier value type")


def _canonical_decimal(value):
    if value is None:
        return ["null"]
    if isinstance(value, bool):
        return ["invalid-boolean", "true" if value else "false"]
    if isinstance(value, float):
        raise TypeError("Float prices are unsupported; pass an exact Decimal or string")
    if isinstance(value, Decimal):
        decimal_value = value
    elif isinstance(value, (int, str)):
        try:
            decimal_value = Decimal(str(value).strip())
        except InvalidOperation:
            return ["invalid-text", value] if isinstance(value, str) else [
                "invalid-number",
                str(value),
            ]
    else:
        raise TypeError("Unsupported price value type")

    if not decimal_value.is_finite():
        return ["special-decimal", str(decimal_value).casefold()]

    parts = decimal_value.as_tuple()
    digits = list(parts.digits)
    exponent = parts.exponent
    if not any(digits):
        return ["decimal", "0", "0", "0"]
    while len(digits) > 1 and digits[-1] == 0:
        digits.pop()
        exponent += 1
    return [
        "decimal",
        str(parts.sign),
        "".join(str(digit) for digit in digits),
        str(exponent),
    ]


def _canonical_timestamp(value):
    """Normalize aware timestamps to UTC and preserve naive wall-clock values."""
    if value is _MISSING:
        return ["missing"]
    if value is None:
        return ["null"]
    if isinstance(value, datetime):
        if value.utcoffset() is not None:
            value = value.astimezone(timezone.utc).replace(tzinfo=None)
        return ["timestamp", value.isoformat(timespec="microseconds")]
    if isinstance(value, date):
        return _canonical_timestamp(datetime.combine(value, datetime.min.time()))
    if isinstance(value, str):
        text = value.strip()
        if text:
            if text.endswith(("Z", "z")):
                text = text[:-1] + "+00:00"
            try:
                return _canonical_timestamp(datetime.fromisoformat(text))
            except ValueError:
                pass
        return ["invalid-text", value]
    raise TypeError("Unsupported timestamp value type")


def _canonical_status(value):
    if value is _MISSING:
        return ["missing"]
    if value is None:
        return ["null"]
    if isinstance(value, str):
        return ["text", value.casefold()]
    if isinstance(value, bool):
        return ["boolean", "true" if value else "false"]
    if isinstance(value, int):
        return ["integer", str(value)]
    raise TypeError("Unsupported collection status value type")
