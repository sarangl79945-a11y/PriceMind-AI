"""Read-only, retailer-specific analysis of recorded product prices."""

import logging
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from database import get_db_connection

logger = logging.getLogger(__name__)

_HISTORY_SQL = """
    SELECT
        ph.history_id,
        ph.product_id,
        ph.store_id,
        p.product_name,
        s.store_name,
        ph.price,
        ph.original_price,
        ph.recorded_at,
        ph.tracking_source,
        ph.collection_run_id,
        pcr.completed_at AS collection_completed_at
    FROM price_history AS ph
    INNER JOIN products AS p ON p.product_id = ph.product_id
    INNER JOIN stores AS s ON s.store_id = ph.store_id
    LEFT JOIN price_collection_runs AS pcr
        ON pcr.collection_run_id = ph.collection_run_id
    WHERE ph.product_id = %s
      AND (%s IS NULL OR ph.store_id = %s)
    ORDER BY ph.recorded_at ASC, ph.history_id ASC
"""

_TRACKING_SOURCES = {"legacy", "manual", "automatic"}
_CENT = Decimal("0.01")
MIN_DISCOUNT_HISTORY_FOR_ANOMALY = 5


def calculate_discount_percentage(selling_price, original_price):
    """Calculate verified discount percentage or return None if invalid.

    Formula: ((original_price - selling_price) / original_price) * 100
    Requires finite positive values with original_price > selling_price.
    """
    try:
        selling = _as_decimal(selling_price)
        original = _as_decimal(original_price)
    except (InvalidOperation, TypeError, ValueError):
        return None
    if original <= selling:
        return None
    discount = ((original - selling) / original) * Decimal("100")
    return discount.quantize(_CENT, rounding=ROUND_HALF_UP)


def analyze_price_history(product_id, store_id=None):
    """Analyze observed prices for one product, optionally one retailer.

    Duplicate timestamps within a retailer are represented by the latest
    ``history_id`` at that timestamp. Invalid or non-positive prices and rows
    without a usable timestamp are excluded and counted in ``data_quality``.
    No observations are interpolated or synthesized.
    """
    product_id = _validate_id(product_id, "product_id")
    if store_id is not None:
        store_id = _validate_id(store_id, "store_id")

    connection = None
    cursor = None
    try:
        connection = get_db_connection()
        cursor = connection.cursor(dictionary=True)
        cursor.execute(_HISTORY_SQL, (product_id, store_id, store_id))
        rows = cursor.fetchall()
    except Exception:
        logger.exception(
            "Could not read price history for product_id=%s store_id=%s",
            product_id,
            store_id,
        )
        result = _empty_result(product_id, store_id)
        result["error"] = "Price history is temporarily unavailable."
        return result
    finally:
        if cursor is not None:
            cursor.close()
        if connection is not None:
            connection.close()

    normalized = []
    invalid_count = 0
    missing_timestamp_count = 0
    invalid_original_price_count = 0
    for sequence, row in enumerate(rows or []):
        recorded_at = _as_timestamp(row.get("recorded_at"))
        if recorded_at is None:
            invalid_count += 1
            missing_timestamp_count += 1
            continue
        try:
            price = _as_decimal(row.get("price"))
            if price <= 0:
                raise InvalidOperation("Price must be greater than zero")
        except (InvalidOperation, TypeError, ValueError):
            invalid_count += 1
            continue

        raw_original = row.get("original_price")
        original_price = None
        discount_percentage = None
        if raw_original is not None:
            try:
                candidate_original = _as_decimal(raw_original)
            except (InvalidOperation, TypeError, ValueError):
                invalid_original_price_count += 1
            else:
                if candidate_original > price:
                    original_price = candidate_original
                    discount_percentage = calculate_discount_percentage(
                        price, original_price
                    )
                else:
                    invalid_original_price_count += 1

        source = str(row.get("tracking_source") or "legacy").strip().casefold()
        if source not in _TRACKING_SOURCES:
            source = "legacy"
        completed_at = _as_timestamp(row.get("collection_completed_at"))
        history_id = row.get("history_id")
        try:
            history_order = int(history_id) if history_id is not None else sequence
        except (TypeError, ValueError, OverflowError):
            history_order = sequence
        normalized.append({
            "history_id": history_id,
            "_history_order": history_order,
            "product_id": row.get("product_id", product_id),
            "store_id": row.get("store_id", store_id),
            "product_name": row.get("product_name"),
            "store_name": row.get("store_name"),
            "price": price,
            "original_price": original_price,
            "discount_percentage": discount_percentage,
            "recorded_at": recorded_at,
            "tracking_source": source,
            "collection_run_id": row.get("collection_run_id"),
            "collection_completed_at": completed_at,
        })

    normalized.sort(key=lambda item: (item["recorded_at"], item["_history_order"]))
    # One retailer cannot have two distinct price points at the same instant
    # in a time series. Keep the latest stored row without altering its price.
    by_timestamp = {}
    duplicate_count = 0
    for observation in normalized:
        key = (observation["store_id"], observation["recorded_at"])
        if key in by_timestamp:
            duplicate_count += 1
        by_timestamp[key] = observation
    observations = sorted(
        by_timestamp.values(),
        key=lambda item: (item["recorded_at"], item["_history_order"]),
    )
    for observation in observations:
        observation.pop("_history_order", None)

    quality = {
        "invalid_observation_count": invalid_count,
        "missing_timestamp_count": missing_timestamp_count,
        "duplicate_timestamp_count": duplicate_count,
        "invalid_original_price_count": invalid_original_price_count,
    }
    return _summarize(product_id, store_id, observations, quality)


def _summarize(product_id, store_id, observations, data_quality=None):
    """Calculate current, historical, discount, volatility, and calendar summaries."""
    result = _empty_result(product_id, store_id)
    result["data_quality"] = data_quality or result["data_quality"]
    result["observations"] = observations
    result["observation_count"] = len(observations)
    counts = {source: 0 for source in _TRACKING_SOURCES}
    for observation in observations:
        counts[observation["tracking_source"]] += 1
    result["source_counts"] = counts

    if not observations:
        return result

    prices = [item["price"] for item in observations]
    result.update({
        "product_name": observations[-1].get("product_name"),
        "store_name": observations[-1].get("store_name") if store_id is not None else None,
        "current_price": prices[-1],
        "highest_price": max(prices),
        "lowest_price": min(prices),
        "average_price": sum(prices, Decimal("0")) / Decimal(len(prices)),
        "latest_tracking_source": observations[-1]["tracking_source"],
        "last_automatic_observation_at": _latest_timestamp(
            item["recorded_at"] for item in observations
            if item["tracking_source"] == "automatic"
        ),
        "last_collection_at": _latest_timestamp(
            item["collection_completed_at"] or item["recorded_at"]
            for item in observations
            if item["tracking_source"] == "automatic"
        ),
        "discount_summary": _summarize_discounts(observations),
    })

    if len(observations) < 2:
        return result

    previous, current = prices[-2], prices[-1]
    change = current - previous
    result["previous_price"] = previous
    result["price_change"] = change
    result["price_change_percentage"] = (change / previous) * Decimal("100")
    if current > previous:
        result["trend"] = "Increasing"
    elif current < previous:
        result["trend"] = "Decreasing"
    else:
        result["trend"] = "Stable"

    result["price_volatility"] = _population_stddev(prices)
    if result["average_price"] > 0:
        result["price_volatility_percentage"] = (
            result["price_volatility"] / result["average_price"] * Decimal("100")
        )

    result["weekly_trends"] = _period_summaries(observations, _week_key)
    result["monthly_trends"] = _period_summaries(observations, _month_key)
    result["weekly_trend_available"] = len(result["weekly_trends"]) >= 2
    result["monthly_trend_available"] = len(result["monthly_trends"]) >= 2
    return result


def _period_summaries(observations, period_key):
    periods = {}
    for observation in observations:
        periods.setdefault(period_key(observation["recorded_at"]), []).append(observation)
    # A trend between a single calendar period and itself is not meaningful.
    if len(periods) < 2:
        return []

    summaries = []
    for period, values in sorted(periods.items()):
        prices = [item["price"] for item in values]
        start_price, current_price = prices[0], prices[-1]
        if len(prices) < 2:
            trend = "Insufficient data"
            previous_price = None
            price_change = None
            price_change_percentage = None
        else:
            previous_price = prices[-2]
            price_change = current_price - previous_price
            price_change_percentage = (price_change / previous_price) * Decimal("100")
            trend = _direction(previous_price, current_price)
        summaries.append({
            "period": period,
            "observation_count": len(values),
            "start_price": start_price,
            "current_price": current_price,
            "previous_price": previous_price,
            "price_change": price_change,
            "price_change_percentage": price_change_percentage,
            "highest_price": max(prices),
            "lowest_price": min(prices),
            "average_price": sum(prices, Decimal("0")) / Decimal(len(prices)),
            "trend": trend,
        })
    return summaries


def _week_key(value):
    iso = value.isocalendar()
    return f"{iso.year}-W{iso.week:02d}"


def _month_key(value):
    return value.strftime("%Y-%m")


def _direction(previous, current):
    if current > previous:
        return "Increasing"
    if current < previous:
        return "Decreasing"
    return "Stable"


def _population_stddev(prices):
    average = sum(prices, Decimal("0")) / Decimal(len(prices))
    variance = sum(((price - average) ** 2 for price in prices), Decimal("0")) / Decimal(len(prices))
    return variance.sqrt()


def _latest_timestamp(values):
    values = [value for value in values if value is not None]
    return max(values) if values else None


def _empty_discount_summary():
    return {
        "verified_discount_count": 0,
        "current_original_price": None,
        "current_discount_percentage": None,
        "average_discount_percentage": None,
        "highest_discount_percentage": None,
        "lowest_discount_percentage": None,
        "discount_trend": "Insufficient data",
        "discount_change_pp": None,
        "comparison_to_average_pp": None,
        "comparison_label": None,
        "is_unusually_high": False,
        "unusually_high_available": False,
        "unusually_high_threshold": None,
        "unusually_high_reason": (
            f"At least {MIN_DISCOUNT_HISTORY_FOR_ANOMALY} verified discount observations "
            "are required to identify unusually high discounts."
        ),
    }


def _summarize_discounts(observations):
    summary = _empty_discount_summary()
    if not observations:
        return summary

    verified = [
        item for item in observations
        if item.get("discount_percentage") is not None
    ]
    latest = observations[-1]
    current_original = latest.get("original_price")
    current_discount = latest.get("discount_percentage")
    summary["verified_discount_count"] = len(verified)
    summary["current_original_price"] = current_original
    summary["current_discount_percentage"] = current_discount

    if not verified:
        return summary

    discounts = [item["discount_percentage"] for item in verified]
    average = (
        sum(discounts, Decimal("0")) / Decimal(len(discounts))
    ).quantize(_CENT, rounding=ROUND_HALF_UP)
    summary["average_discount_percentage"] = average
    summary["highest_discount_percentage"] = max(discounts)
    summary["lowest_discount_percentage"] = min(discounts)

    if current_discount is not None:
        diff_avg = (current_discount - average).quantize(_CENT, rounding=ROUND_HALF_UP)
        summary["comparison_to_average_pp"] = diff_avg
        if diff_avg >= Decimal("2.00"):
            summary["comparison_label"] = "Above historical average"
        elif diff_avg <= Decimal("-2.00"):
            summary["comparison_label"] = "Below historical average"
        else:
            summary["comparison_label"] = "In line with historical average"

        if len(discounts) >= 2 and verified[-1] is latest:
            prev_discount = discounts[-2]
            change_pp = (current_discount - prev_discount).quantize(
                _CENT, rounding=ROUND_HALF_UP
            )
            summary["discount_change_pp"] = change_pp
            if abs(change_pp) < Decimal("0.50"):
                summary["discount_trend"] = "Stable"
            elif change_pp > 0:
                summary["discount_trend"] = "Increasing"
            else:
                summary["discount_trend"] = "Decreasing"

    if len(discounts) >= MIN_DISCOUNT_HISTORY_FOR_ANOMALY and current_discount is not None and verified[-1] is latest:
        baseline = discounts[:-1]
        baseline_avg = sum(baseline, Decimal("0")) / Decimal(len(baseline))
        baseline_std = _population_stddev(baseline)
        threshold = (
            baseline_avg + max(Decimal("5.00"), Decimal("1.5") * baseline_std)
        ).quantize(_CENT, rounding=ROUND_HALF_UP)
        summary["unusually_high_available"] = True
        summary["unusually_high_threshold"] = threshold
        if current_discount >= threshold:
            summary["is_unusually_high"] = True
            summary["unusually_high_reason"] = (
                f"Current verified discount ({current_discount}%) exceeds the historical "
                f"anomaly threshold ({threshold}%) based on {len(baseline)} prior observations."
            )
        else:
            summary["unusually_high_reason"] = (
                f"Current verified discount ({current_discount}%) is within the typical "
                f"historical range (threshold {threshold}%)."
            )
    elif len(discounts) >= MIN_DISCOUNT_HISTORY_FOR_ANOMALY and current_discount is None:
        summary["unusually_high_reason"] = (
            "The latest observation has no verified original price, so the current "
            "discount cannot be compared as unusually high."
        )

    return summary


def _empty_result(product_id, store_id):
    """Build defaults shared by empty, insufficient, and database-error cases."""
    return {
        "product_id": product_id,
        "store_id": store_id,
        "product_name": None,
        "store_name": None,
        "observations": [],
        "observation_count": 0,
        "current_price": None,
        "previous_price": None,
        "highest_price": None,
        "lowest_price": None,
        "average_price": None,
        "price_change": None,
        "price_change_percentage": None,
        "price_volatility": None,
        "price_volatility_percentage": None,
        "trend": "Insufficient data",
        "weekly_trends": [],
        "monthly_trends": [],
        "weekly_trend_available": False,
        "monthly_trend_available": False,
        "discount_summary": _empty_discount_summary(),
        "source_counts": {source: 0 for source in _TRACKING_SOURCES},
        "latest_tracking_source": None,
        "last_automatic_observation_at": None,
        "last_collection_at": None,
        "data_quality": {
            "invalid_observation_count": 0,
            "missing_timestamp_count": 0,
            "duplicate_timestamp_count": 0,
            "invalid_original_price_count": 0,
        },
    }


def _validate_id(value, name):
    """Require a positive integer identifier and reject booleans."""
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a positive integer.")
    try:
        parsed = int(value)
    except (TypeError, ValueError, OverflowError) as error:
        raise ValueError(f"{name} must be a positive integer.") from error
    if parsed <= 0 or str(value).strip() not in {str(parsed), f"+{parsed}"}:
        raise ValueError(f"{name} must be a positive integer.")
    return parsed


def _as_decimal(value):
    """Convert a database numeric value to a finite positive Decimal."""
    if isinstance(value, bool) or value is None:
        raise InvalidOperation("Price is missing or invalid")
    amount = value if isinstance(value, Decimal) else Decimal(str(value))
    if not amount.is_finite() or amount <= 0:
        raise InvalidOperation("Price must be finite and greater than zero")
    return amount


def _as_timestamp(value):
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).replace(tzinfo=None) if value.utcoffset() is not None else value
    if isinstance(value, date):
        return datetime.combine(value, datetime.min.time())
    if isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
            return parsed.astimezone(timezone.utc).replace(tzinfo=None) if parsed.utcoffset() is not None else parsed
        except ValueError:
            return None
    return None
