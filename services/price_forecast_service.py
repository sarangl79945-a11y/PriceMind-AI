"""Conservative, retailer-specific price forecasts from collected history.

Forecasts are experimental estimates. This module uses only validated automatic
observations with completed collection-run metadata; it never fills missing
dates or combines products or retailers.
"""

import logging
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from database import get_db_connection

logger = logging.getLogger(__name__)

HORIZONS = (7, 30)
MIN_OBSERVATIONS = {7: 30, 30: 90}
COVERAGE_DAYS = {7: 35, 30: 105}
MIN_TRAINING = {7: 14, 30: 30}
MIN_BACKTEST_ORIGINS = 5
MAX_COLLECTION_GAP_DAYS = 3
MAX_STALENESS_DAYS = 2
INTERVAL_LEVEL = Decimal("80.00")
MODEL_ALPHA = Decimal("0.30")
MIN_RELATIVE_IMPROVEMENT = Decimal("0.05")
_CENT = Decimal("0.01")


class PriceForecastService:
    """Generate and persist forecasts without coupling them to Flask."""

    def __init__(self, connection_factory=None):
        self.connection_factory = connection_factory or get_db_connection

    def generate(self, as_of=None):
        """Evaluate every saved product/retailer pair and persist eligible forecasts.

        ``as_of`` is injectable for deterministic tests. A unique database key
        on product, retailer, horizon, and origin date makes retries idempotent.
        """
        as_of = _as_date(as_of) if as_of is not None else datetime.now(timezone.utc).date()
        connection = self.connection_factory()
        cursor = None
        summary = {"pairs": 0, "generated": 0, "existing": 0, "skipped": 0, "errors": 0}
        try:
            connection.autocommit = False
            cursor = connection.cursor(dictionary=True)
            cursor.execute(
                """SELECT DISTINCT p.product_id, p.product_name, pp.store_id, s.store_name
                   FROM product_prices pp
                   INNER JOIN products p ON p.product_id = pp.product_id
                   INNER JOIN stores s ON s.store_id = pp.store_id
                   ORDER BY p.product_id, pp.store_id"""
            )
            pairs = cursor.fetchall() or []
            summary["pairs"] = len(pairs)
            for pair in pairs:
                product_id, store_id = pair["product_id"], pair["store_id"]
                try:
                    observations = self._load_observations(cursor, product_id, store_id)
                    for horizon in HORIZONS:
                        outcome = forecast_series(observations, horizon, as_of=as_of)
                        if not outcome["eligible"]:
                            summary["skipped"] += 1
                            logger.info(
                                "Forecast skipped product_id=%s store_id=%s horizon=%s: %s",
                                product_id, store_id, horizon, outcome["reason"],
                            )
                            continue
                        inserted = self._save_forecast(cursor, product_id, store_id, horizon, outcome)
                        if inserted:
                            summary["generated"] += 1
                        else:
                            summary["existing"] += 1
                except Exception:
                    summary["errors"] += 1
                    logger.exception(
                        "Forecast processing failed product_id=%s store_id=%s",
                        product_id, store_id,
                    )
                    raise
            connection.commit()
            return summary
        except Exception:
            connection.rollback()
            logger.exception("Price forecast generation failed")
            raise
        finally:
            if cursor is not None:
                cursor.close()
            connection.close()

    @staticmethod
    def _load_observations(cursor, product_id, store_id):
        cursor.execute(
            """SELECT ph.history_id, ph.product_id, ph.store_id, ph.price,
                      ph.recorded_at, ph.tracking_source, ph.collection_run_id,
                      pcr.completed_at AS collection_completed_at, pcr.status AS collection_status
               FROM price_history ph
               INNER JOIN price_collection_runs pcr
                 ON pcr.collection_run_id = ph.collection_run_id
               WHERE ph.product_id = %s AND ph.store_id = %s
                 AND ph.tracking_source = 'automatic'
                 AND ph.collection_run_id IS NOT NULL
               ORDER BY ph.recorded_at, ph.history_id""",
            (product_id, store_id),
        )
        return cursor.fetchall() or []

    @staticmethod
    def _save_forecast(cursor, product_id, store_id, horizon, outcome):
        forecast = outcome["forecast"]
        cursor.execute(
            """INSERT INTO price_predictions
                 (product_id, store_id, horizon_days, forecast_origin_date,
                  predicted_price, prediction_date, lower_bound, upper_bound,
                  prediction_interval_level, model_name, training_observation_count,
                  backtest_mae, baseline_model_name, baseline_mae, backtest_origin_count)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
               ON DUPLICATE KEY UPDATE prediction_id = prediction_id""",
            (
                product_id, store_id, horizon, forecast["origin_date"],
                str(forecast["predicted_price"]), forecast["prediction_date"],
                str(forecast["lower_bound"]), str(forecast["upper_bound"]),
                str(INTERVAL_LEVEL), forecast["model_name"],
                forecast["training_observation_count"], str(forecast["backtest_mae"]),
                forecast["baseline_model_name"], str(forecast["baseline_mae"]),
                forecast["backtest_origin_count"],
            ),
        )
        return cursor.rowcount == 1


def load_dashboard_forecasts(product_id, store_ids, as_of=None, connection_factory=None):
    """Load current saved forecasts and honest ineligibility reasons per retailer.

    Eligibility is rechecked against current automatic observations so an old
    forecast is not shown after new data arrives or collection becomes stale.
    This read-only operation does not persist or present an unscheduled forecast.
    """
    as_of = _as_date(as_of) if as_of is not None else datetime.now(timezone.utc).date()
    stores = list(dict.fromkeys(store_ids))
    panel = {store_id: {} for store_id in stores}
    if not stores:
        return panel
    connection = None
    cursor = None
    try:
        connection = (connection_factory or get_db_connection)()
        cursor = connection.cursor(dictionary=True)
        store_placeholders = ", ".join(["%s"] * len(stores))
        cursor.execute(
            f"""SELECT store_id, horizon_days, forecast_origin_date, predicted_price,
                      prediction_date, lower_bound, upper_bound,
                      prediction_interval_level, model_name, training_observation_count,
                      backtest_mae, baseline_model_name, baseline_mae,
                      backtest_origin_count, created_at
               FROM price_predictions
               WHERE product_id = %s AND store_id IN ({store_placeholders})
                 AND horizon_days IN (7, 30) AND forecast_origin_date IS NOT NULL
               ORDER BY forecast_origin_date DESC, created_at DESC""",
            (product_id, *stores),
        )
        saved = {}
        for row in cursor.fetchall() or []:
            key = (row["store_id"], int(row["horizon_days"]))
            saved.setdefault(key, row)

        for store_id in stores:
            rows = PriceForecastService._load_observations(cursor, product_id, store_id)
            cleaned, _ = _clean_automatic_observations(rows)
            latest_date = cleaned[-1]["date"] if cleaned else None
            for horizon in HORIZONS:
                status = forecast_series(rows, horizon, as_of=as_of)
                row = saved.get((store_id, horizon))
                if not status["eligible"]:
                    panel[store_id][horizon] = {"available": False, "reason": status["reason"]}
                elif row is None:
                    panel[store_id][horizon] = {
                        "available": False,
                        "reason": "Automatic history is eligible; waiting for the scheduled forecast-generation run.",
                    }
                elif _as_date(row.get("forecast_origin_date")) != latest_date:
                    panel[store_id][horizon] = {
                        "available": False,
                        "reason": "Newer automatic price history is available; waiting for a refreshed forecast.",
                    }
                else:
                    panel[store_id][horizon] = {"available": True, "reason": None, "forecast": row}
        return panel
    except Exception:
        logger.exception("Could not load product forecasts for product_id=%s", product_id)
        return {
            store_id: {
                horizon: {
                    "available": False,
                    "reason": "Forecast storage is unavailable; verify the Stage 4 database migration.",
                }
                for horizon in HORIZONS
            }
            for store_id in stores
        }
    finally:
        if cursor is not None:
            cursor.close()
        if connection is not None:
            connection.close()


def forecast_series(rows, horizon_days, as_of=None):
    """Validate one product/retailer series and forecast a horizon or explain why not."""
    if horizon_days not in HORIZONS:
        raise ValueError("horizon_days must be 7 or 30")
    as_of = _as_date(as_of) if as_of is not None else datetime.now(timezone.utc).date()
    observations, rejected = _clean_automatic_observations(rows or [])
    identities = {(item["product_id"], item["store_id"]) for item in observations}
    if len(identities) > 1:
        return _ineligible("History contains more than one product or retailer; separate series are required.", observations, rejected)
    reason = _eligibility_reason(observations, rejected, horizon_days, as_of)
    if reason:
        return {"eligible": False, "reason": reason, "forecast": None,
                "observation_count": len(observations), "rejected_count": rejected}

    backtest = _backtest(observations, horizon_days)
    if len(backtest["errors"]) < MIN_BACKTEST_ORIGINS:
        return _ineligible("Not enough chronological backtesting results for a reliable range.", observations, rejected)

    baseline_name = min(backtest["baseline_mae"], key=backtest["baseline_mae"].get)
    baseline_mae = backtest["baseline_mae"][baseline_name]
    model_mae = backtest["model_mae"]
    if baseline_mae <= 0 or model_mae > baseline_mae * (Decimal("1") - MIN_RELATIVE_IMPROVEMENT):
        return _ineligible("Exponential smoothing did not outperform the baseline by at least 5% in backtesting.", observations, rejected)

    prices = [item["price"] for item in observations]
    predicted = simple_exponential_smoothing(prices, MODEL_ALPHA).quantize(_CENT, rounding=ROUND_HALF_UP)
    errors = backtest["errors"]
    low_error = _quantile(errors, Decimal("0.10"))
    high_error = _quantile(errors, Decimal("0.90"))
    lower = max(_CENT, predicted + low_error).quantize(_CENT, rounding=ROUND_HALF_UP)
    upper = max(lower, predicted + high_error).quantize(_CENT, rounding=ROUND_HALF_UP)
    latest = observations[-1]
    model_name = f"simple_exponential_smoothing_alpha_{MODEL_ALPHA}"
    return {
        "eligible": True,
        "reason": None,
        "observation_count": len(observations),
        "rejected_count": rejected,
        "forecast": {
            "horizon_days": horizon_days,
            "origin_date": latest["date"],
            "prediction_date": latest["date"] + timedelta(days=horizon_days),
            "predicted_price": predicted,
            "lower_bound": lower,
            "upper_bound": upper,
            "interval_level": INTERVAL_LEVEL,
            "model_name": model_name,
            "training_observation_count": len(observations),
            "backtest_mae": model_mae.quantize(_CENT, rounding=ROUND_HALF_UP),
            "baseline_model_name": baseline_name,
            "baseline_mae": baseline_mae.quantize(_CENT, rounding=ROUND_HALF_UP),
            "backtest_origin_count": len(errors),
        },
    }


def last_observed_baseline(prices):
    """Forecast the most recent price unchanged."""
    values = _valid_price_list(prices)
    if not values:
        raise ValueError("At least one valid price is required")
    return values[-1]


def moving_average_baseline(prices, window=7):
    """Return a trailing observation moving-average baseline."""
    values = _valid_price_list(prices)
    if not values:
        raise ValueError("At least one valid price is required")
    if isinstance(window, bool) or not isinstance(window, int) or window < 1:
        raise ValueError("window must be a positive integer")
    selected = values[-window:]
    return sum(selected, Decimal("0")) / Decimal(len(selected))


def simple_exponential_smoothing(prices, alpha=MODEL_ALPHA):
    """Compute a constant-level exponential smoothing forecast."""
    values = _valid_price_list(prices)
    if not values:
        raise ValueError("At least one valid price is required")
    alpha = Decimal(str(alpha))
    if not Decimal("0") < alpha <= Decimal("1"):
        raise ValueError("alpha must be greater than 0 and no greater than 1")
    level = values[0]
    for value in values[1:]:
        level = alpha * value + (Decimal("1") - alpha) * level
    return level


def _clean_automatic_observations(rows):
    valid = []
    rejected = 0
    for sequence, row in enumerate(rows):
        if not isinstance(row, dict):
            rejected += 1
            continue
        if str(row.get("tracking_source") or "").casefold() != "automatic":
            continue
        try:
            run_id = int(row.get("collection_run_id"))
        except (TypeError, ValueError, OverflowError):
            rejected += 1
            continue
        completed = _as_datetime(row.get("collection_completed_at"))
        status = str(row.get("collection_status") or "").casefold()
        timestamp = _as_datetime(row.get("recorded_at"))
        try:
            product_id = int(row.get("product_id"))
            store_id = int(row.get("store_id"))
            if product_id <= 0 or store_id <= 0:
                raise ValueError
        except (TypeError, ValueError, OverflowError):
            rejected += 1
            continue
        try:
            price = Decimal(str(row.get("price")))
            if not price.is_finite() or price <= 0 or price > Decimal("99999999.99"):
                raise InvalidOperation
        except (InvalidOperation, ValueError, TypeError):
            rejected += 1
            continue
        if run_id <= 0 or completed is None or status not in {"completed", "partial"} or timestamp is None:
            rejected += 1
            continue
        if completed < timestamp:
            rejected += 1
            continue
        history_id = row.get("history_id")
        try:
            order = int(history_id) if history_id is not None else sequence
        except (TypeError, ValueError, OverflowError):
            order = sequence
        valid.append({
            "product_id": product_id,
            "store_id": store_id,
            "price": price,
            "timestamp": timestamp,
            "date": timestamp.date(),
            "history_id": history_id,
            "order": order,
            "collection_run_id": run_id,
        })

    valid.sort(key=lambda item: (item["date"], item["timestamp"], item["order"]))
    by_date = {}
    for item in valid:
        # The last stored observation on a calendar date represents that day.
        by_date[(item["product_id"], item["store_id"], item["date"])] = item
    result = sorted(by_date.values(), key=lambda item: (item["date"], item["timestamp"], item["order"]))
    return result, rejected + len(valid) - len(result)


def _eligibility_reason(observations, rejected, horizon, as_of):
    minimum = MIN_OBSERVATIONS[horizon]
    if len(observations) < minimum:
        return f"Collect at least {minimum} valid automatic observations for this retailer; {len(observations)} are available."
    latest = observations[-1]["date"]
    if latest > as_of:
        return "The latest automatic observation is dated in the future."
    if (as_of - latest).days > MAX_STALENESS_DAYS:
        return "The latest automatic observation is stale; a recent collection is required."

    coverage_days = COVERAGE_DAYS[horizon]
    start = latest - timedelta(days=coverage_days - 1)
    recent = [item for item in observations if start <= item["date"] <= latest]
    if len(recent) < minimum:
        return f"This horizon needs at least {minimum} observations within its {coverage_days}-day coverage window."
    if Decimal(len(recent)) / Decimal(coverage_days) < Decimal("0.80"):
        return "Automatic price collection covers less than 80% of the required daily window."
    gaps = [(b["date"] - a["date"]).days for a, b in zip(recent, recent[1:])]
    if gaps and max(gaps) > MAX_COLLECTION_GAP_DAYS:
        return f"A collection gap of {max(gaps)} days is too long for this forecast."
    return None


def _backtest(observations, horizon):
    minimum_train = MIN_TRAINING[horizon]
    origin_step_days = max(1, horizon // 4)
    possible = []
    for index in range(minimum_train - 1, len(observations) - 1):
        origin = observations[index]
        target_date = origin["date"] + timedelta(days=horizon)
        if (origin["date"] - observations[0]["date"]).days % origin_step_days:
            continue
        future = observations[index + 1:]
        if not future:
            continue
        actual = min(future, key=lambda item: abs((item["date"] - target_date).days))
        if abs((actual["date"] - target_date).days) > 1:
            continue
        if (actual["date"] - origin["date"]).days < horizon - 1:
            continue
        train = [item["price"] for item in observations[:index + 1]]
        actual_price = actual["price"]
        possible.append({
            "model_error": abs(actual_price - simple_exponential_smoothing(train, MODEL_ALPHA)),
            "last_error": abs(actual_price - last_observed_baseline(train)),
            "moving_error": abs(actual_price - moving_average_baseline(train)),
            "signed_error": actual_price - simple_exponential_smoothing(train, MODEL_ALPHA),
        })
    # Recent, chronological forecast origins are the most relevant validation set.
    possible = possible[-12:]
    if not possible:
        return {"errors": [], "model_mae": Decimal("Infinity"), "baseline_mae": {}}
    count = Decimal(len(possible))
    model_mae = sum((item["model_error"] for item in possible), Decimal("0")) / count
    baseline_mae = {
        "last_observed_price": sum((item["last_error"] for item in possible), Decimal("0")) / count,
        "moving_average_7_observations": sum((item["moving_error"] for item in possible), Decimal("0")) / count,
    }
    return {
        "errors": [item["signed_error"] for item in possible],
        "model_mae": model_mae,
        "baseline_mae": baseline_mae,
    }


def _ineligible(reason, observations, rejected):
    return {"eligible": False, "reason": reason, "forecast": None,
            "observation_count": len(observations), "rejected_count": rejected}


def _valid_price_list(prices):
    values = []
    for value in prices:
        try:
            price = value if isinstance(value, Decimal) else Decimal(str(value))
        except (InvalidOperation, ValueError, TypeError):
            raise ValueError("Prices must be finite positive numbers")
        if not price.is_finite() or price <= 0:
            raise ValueError("Prices must be finite positive numbers")
        values.append(price)
    return values


def _quantile(values, quantile):
    ordered = sorted(values)
    if not ordered:
        raise ValueError("At least one backtesting error is required")
    position = (len(ordered) - 1) * float(quantile)
    lower_index = int(position)
    upper_index = min(lower_index + 1, len(ordered) - 1)
    fraction = Decimal(str(position - lower_index))
    return ordered[lower_index] * (Decimal("1") - fraction) + ordered[upper_index] * fraction


def _as_date(value):
    if isinstance(value, datetime):
        return _as_datetime(value).date()
    if isinstance(value, date):
        return value
    raise ValueError("as_of must be a date or datetime")


def _as_datetime(value):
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
