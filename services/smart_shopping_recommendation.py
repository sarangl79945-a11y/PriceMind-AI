"""Conservative shopping guidance from saved prices, history, and forecasts."""

from collections.abc import Mapping
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

from services.price_forecast_service import MAX_STALENESS_DAYS


FORECAST_CHANGE_THRESHOLD = Decimal("0.05")
GOOD_DEAL_DISCOUNT_THRESHOLD = Decimal("0.10")
MIN_HISTORICAL_OBSERVATIONS = 5
MIN_HISTORICAL_SPAN_DAYS = 14
MAX_HISTORICAL_AGE_DAYS = 30
_MAX_PRICE = Decimal("99999999.99")
_CENT = Decimal("0.01")


def build_recommendation(
    current_price,
    current_price_updated_at,
    history,
    forecasts,
    *,
    as_of=None,
    market_outlook=None,
):
    """Recommend only when current and historical/forecast evidence is adequate.

    Forecast decisions require a 5% point-estimate movement and a prediction
    interval wholly beyond the current price. A good-deal decision requires a
    10% discount to at least five observations spanning 14 days; its newest
    observation must be no more than 30 days old.
    """
    today = _as_date(as_of) if as_of is not None else datetime.now(timezone.utc).date()
    current = _valid_price(current_price)
    average = _valid_price(history.get("average_price")) if isinstance(history, Mapping) else None
    recommendation = _base_result(current, average)

    if current is None:
        recommendation["reason"] = "A valid current retailer price is not available."
        return recommendation

    current_updated = _as_date(current_price_updated_at)
    if (
        current_updated is None
        or current_updated > today
        or (today - current_updated).days > MAX_STALENESS_DAYS
    ):
        recommendation["reason"] = "The current retailer price is missing or stale."
        return recommendation

    benchmark = _reliable_historical_average(history, today)
    validated_forecasts = {
        horizon: _validated_forecast(
            forecasts.get(horizon) if isinstance(forecasts, Mapping) else None,
            horizon,
            history,
            today,
        )
        for horizon in (7, 30)
    }
    for horizon, forecast in validated_forecasts.items():
        if forecast is not None:
            recommendation[f"predicted_{horizon}_day"] = forecast["predicted_price"]

    signals = {
        horizon: _forecast_direction(forecast, current)
        for horizon, forecast in validated_forecasts.items()
        if forecast is not None
    }
    directions = set(signals.values()) - {"neutral"}
    if directions == {"up", "down"}:
        recommendation["reason"] = (
            "The valid 7-day and 30-day forecasts point in materially different "
            "directions, so a buy-or-wait recommendation would be inconclusive."
        )
        return recommendation

    if directions == {"up"}:
        horizon = next(h for h in (7, 30) if signals.get(h) == "up")
        if _strong_market_conflict(market_outlook, horizon, "up"):
            recommendation["reason"] = (
                "The saved price forecast and high-confidence market outlook point "
                "in opposite directions, so no buy-or-wait recommendation is shown."
            )
            return recommendation
        forecast_price = validated_forecasts[horizon]["predicted_price"]
        recommendation.update({
            "label": "BUY NOW",
            "tone": "success",
            "reason": (
                f"The {horizon}-day forecast range is at least 5% above the current "
                "price. Buying now may avoid a potential increase; forecasts are estimates."
            ),
            "difference_amount": (forecast_price - current).quantize(_CENT),
            "difference_label": f"Estimated increase versus the {horizon}-day forecast",
        })
        return recommendation

    if directions == {"down"}:
        horizon = next(h for h in (7, 30) if signals.get(h) == "down")
        if _strong_market_conflict(market_outlook, horizon, "down"):
            recommendation["reason"] = (
                "The saved price forecast and high-confidence market outlook point "
                "in opposite directions, so no buy-or-wait recommendation is shown."
            )
            return recommendation
        forecast_price = validated_forecasts[horizon]["predicted_price"]
        recommendation.update({
            "label": "WAIT",
            "tone": "warning",
            "reason": (
                f"The {horizon}-day forecast range is at least 5% below the current "
                "price. Waiting may help, but the forecast is not guaranteed."
            ),
            "difference_amount": (current - forecast_price).quantize(_CENT),
            "difference_label": f"Possible savings versus the {horizon}-day forecast",
        })
        return recommendation

    if benchmark is not None and current <= benchmark * (
        Decimal("1") - GOOD_DEAL_DISCOUNT_THRESHOLD
    ):
        recommendation.update({
            "label": "GOOD DEAL",
            "tone": "success",
            "reason": (
                "The current price is at least 10% below a recent, sufficiently "
                "observed historical average for this retailer."
            ),
            "difference_amount": (benchmark - current).quantize(_CENT),
            "difference_label": "Below the historical average by",
        })
        return recommendation

    recommendation["reason"] = (
        "There is not enough recent, consistent evidence to suggest buying now "
        "or waiting for a lower price."
    )
    return recommendation


def _strong_market_conflict(market_outlook, horizon, forecast_direction):
    if not isinstance(market_outlook, Mapping):
        return False
    horizons = market_outlook.get("horizons")
    if not isinstance(horizons, Mapping):
        return False
    outlook = horizons.get(horizon, horizons.get(str(horizon)))
    if (
        not isinstance(outlook, Mapping)
        or outlook.get("available") is not True
        or outlook.get("confidence") != "high"
    ):
        return False
    probabilities = outlook.get("probabilities")
    if not isinstance(probabilities, Mapping):
        return False
    opposing = "decrease" if forecast_direction == "up" else "increase"
    values = {}
    for category in ("decrease", "increase", "stable"):
        value = probabilities.get(category)
        if isinstance(value, bool):
            return False
        try:
            probability = Decimal(str(value))
        except (InvalidOperation, TypeError, ValueError, OverflowError):
            return False
        if not probability.is_finite() or probability < 0 or probability > 100:
            return False
        values[category] = probability
    return (
        values[opposing] >= Decimal("75")
        and values[opposing] == max(values.values())
    )


def _base_result(current, average):
    return {
        "label": "INSUFFICIENT DATA",
        "tone": "secondary",
        "reason": "",
        "current_price": current,
        "historical_average": average,
        "predicted_7_day": None,
        "predicted_30_day": None,
        "difference_amount": None,
        "difference_label": None,
    }


def _reliable_historical_average(history, today):
    if not isinstance(history, Mapping) or history.get("error"):
        return None
    quality = history.get("data_quality")
    if isinstance(quality, Mapping) and any(
        _nonnegative_count(quality.get(key)) > 0
        for key in ("invalid_observation_count", "missing_timestamp_count")
    ):
        return None
    observations = history.get("observations")
    if not isinstance(observations, (list, tuple)):
        return None

    dated_prices = []
    for observation in observations:
        if not isinstance(observation, Mapping):
            return None
        price = _valid_price(observation.get("price"))
        observed_date = _as_date(observation.get("recorded_at"))
        if price is None or observed_date is None or observed_date > today:
            return None
        dated_prices.append((observed_date, price))

    count = history.get("observation_count")
    if (
        isinstance(count, bool)
        or not isinstance(count, int)
        or count < MIN_HISTORICAL_OBSERVATIONS
        or len(dated_prices) != count
    ):
        return None
    dates = [item[0] for item in dated_prices]
    if (
        (max(dates) - min(dates)).days < MIN_HISTORICAL_SPAN_DAYS
        or (today - max(dates)).days > MAX_HISTORICAL_AGE_DAYS
    ):
        return None

    average = _valid_price(history.get("average_price"))
    calculated_average = sum((item[1] for item in dated_prices), Decimal("0")) / count
    if average is None or abs(average - calculated_average) > _CENT:
        return None
    return average


def _validated_forecast(status, horizon, history, today):
    if not isinstance(status, Mapping) or status.get("available") is not True:
        return None
    estimate = status.get("forecast")
    if not isinstance(estimate, Mapping):
        return None
    if estimate.get("horizon_days", horizon) != horizon:
        return None

    predicted = _valid_price(estimate.get("predicted_price"))
    lower = _valid_price(estimate.get("lower_bound"))
    upper = _valid_price(estimate.get("upper_bound"))
    origin = _as_date(estimate.get("forecast_origin_date", estimate.get("origin_date")))
    created = _as_date(estimate.get("created_at"))
    prediction_date = _as_date(estimate.get("prediction_date"))
    if (
        predicted is None
        or lower is None
        or upper is None
        or lower > upper
        or origin is None
        or created is None
        or prediction_date != origin + timedelta(days=horizon)
        or origin > today
        or created > today
        or (today - origin).days > MAX_STALENESS_DAYS
        or (today - created).days > MAX_STALENESS_DAYS
    ):
        return None

    automatic_dates = []
    observations = history.get("observations") if isinstance(history, Mapping) else None
    if isinstance(observations, (list, tuple)):
        for observation in observations:
            if (
                isinstance(observation, Mapping)
                and str(observation.get("tracking_source") or "").casefold() == "automatic"
            ):
                observed_date = _as_date(observation.get("recorded_at"))
                if observed_date is not None:
                    automatic_dates.append(observed_date)
    if not automatic_dates or origin != max(automatic_dates):
        return None

    return {
        "predicted_price": predicted,
        "lower_bound": lower,
        "upper_bound": upper,
    }


def _forecast_direction(forecast, current):
    increase_threshold = current * (
        Decimal("1") + FORECAST_CHANGE_THRESHOLD
    )
    decrease_threshold = current * (
        Decimal("1") - FORECAST_CHANGE_THRESHOLD
    )
    if (
        forecast["predicted_price"] >= increase_threshold
        and forecast["lower_bound"] >= increase_threshold
    ):
        return "up"
    if (
        forecast["predicted_price"] <= decrease_threshold
        and forecast["upper_bound"] <= decrease_threshold
    ):
        return "down"
    return "neutral"


def _valid_price(value):
    if isinstance(value, bool) or value is None:
        return None
    try:
        price = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError, OverflowError):
        return None
    if not price.is_finite() or price <= 0 or price > _MAX_PRICE:
        return None
    return price


def _nonnegative_count(value):
    if isinstance(value, bool):
        return 0
    try:
        count = int(value)
    except (TypeError, ValueError, OverflowError):
        return 0
    return max(0, count)


def _as_date(value):
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).date() if value.utcoffset() else value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str) and value.strip():
        try:
            return date.fromisoformat(value.strip()[:10])
        except ValueError:
            return None
    return None
