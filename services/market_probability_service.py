"""Explainable market-direction probabilities from observed product prices."""

from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import math
from statistics import median, pstdev

from services.price_forecast_service import MAX_STALENESS_DAYS


HORIZONS = (7, 30)
_CATEGORIES = ("decrease", "increase", "stable")
_MAX_PRICE = Decimal("99999999.99")
_MIN_DIRECTIONAL_CHANGE = Decimal("0.02")
_MAX_CURRENT_AGE_DAYS = MAX_STALENESS_DAYS
_SOURCE_WEIGHTS = {"automatic": 1.0, "manual": 0.8, "legacy": 0.6}
_MOMENTUM_WINDOWS = (7, 14, 30)
_MOMENTUM_CUTOFF_GRACE_DAYS = 2
_MIN_VOLATILITY_OBSERVATIONS = 5
_VOLATILITY_WINDOW_DAYS = 30
_VOLATILITY_MIN_SPAN_DAYS = 14
_MIN_SUDDEN_MOVEMENT_OBSERVATIONS = 6
_SUDDEN_MIN_ABSOLUTE_PERCENTAGE = Decimal("5.0")
_SUDDEN_MAD_MULTIPLIER = Decimal("2.5")


def build_market_probability_outlook(product_id, offers, histories, *, as_of=None):
    """Build read-only 7/30-day outlooks for one exact saved product.

    A retailer contributes at most one recent movement per horizon. Separate
    product IDs and retailer histories are never merged. Current price spread
    informs confidence only; it is not treated as directional evidence.
    """
    product_id = _required_id(product_id, "product_id")
    now = _timestamp(as_of) if as_of is not None else datetime.now(timezone.utc)
    if now is None:
        raise ValueError("as_of must be a date or datetime")
    now = _utc_naive(now)

    current_by_store = _current_prices(product_id, offers, now)
    history_by_store = _histories(product_id, histories, now)
    store_ids = set(current_by_store) | set(history_by_store)
    series_by_store = {}
    for store_id in store_ids:
        history = history_by_store.get(store_id, [])
        points = {
            point["recorded_at"]: point
            for point in history
            if point["recorded_at"] <= now
        }
        current = current_by_store.get(store_id)
        if current:
            points[current["recorded_at"]] = current
        series_by_store[store_id] = sorted(
            points.values(), key=lambda point: point["recorded_at"]
        )

    outlooks = {
        horizon: _horizon_outlook(
            horizon,
            now,
            current_by_store,
            history_by_store,
            series_by_store,
        )
        for horizon in HORIZONS
    }
    all_history_points = [
        point
        for points in history_by_store.values()
        for point in points
    ]
    latest_observation_at = max(
        (point["recorded_at"] for point in all_history_points),
        default=None,
    )
    freshness_days = (
        round(max(0.0, (now - latest_observation_at).total_seconds() / 86400), 2)
        if latest_observation_at is not None
        else None
    )
    return {
        "product_id": product_id,
        "horizons": outlooks,
        "available": any(item["available"] for item in outlooks.values()),
        "indicators": _market_indicators(history_by_store, now),
        "data_summary": {
            "total_observation_count": len(all_history_points),
            "retailer_count": len(current_by_store),
            "history_retailer_count": len(history_by_store),
            "latest_observation_at": (
                latest_observation_at.strftime("%Y-%m-%d %H:%M")
                if latest_observation_at is not None
                else None
            ),
            "freshness_days": freshness_days,
            "is_fresh": freshness_days is not None and freshness_days <= _MAX_CURRENT_AGE_DAYS,
        },
        "disclaimer": (
            "Market probabilities are statistical estimates based on recent retailer price "
            "movements and historical backtest calibration, not guaranteed outcomes."
        ),
    }


def _horizon_outlook(horizon, now, current_by_store, history_by_store, series_by_store):
    votes = []
    for store_id, points in series_by_store.items():
        cutoff = now - timedelta(days=horizon)
        recent = [point for point in points if cutoff <= point["recorded_at"] <= now]
        if len(recent) < 2:
            continue
        first, last = recent[0], recent[-1]
        if (last["recorded_at"] - first["recorded_at"]).total_seconds() < 86400:
            continue

        change = (last["price"] - first["price"]) / first["price"]
        if change <= -_MIN_DIRECTIONAL_CHANGE:
            category = "decrease"
        elif change >= _MIN_DIRECTIONAL_CHANGE:
            category = "increase"
        else:
            category = "stable"

        source_points = [
            point for point in recent if point.get("tracking_source") in _SOURCE_WEIGHTS
        ]
        source_weight = (
            sum(_SOURCE_WEIGHTS[point["tracking_source"]] for point in source_points)
            / len(source_points)
            if source_points
            else 1.0
        )
        age_days = max(0, (now - last["recorded_at"]).total_seconds() / 86400)
        freshness_weight = max(0.25, 1.0 - age_days / 60.0)
        sample_weight = min(1.5, 0.8 + max(0, len(recent) - 2) * 0.1)
        volatility_pct = _volatility_percentage(recent)
        volatility_weight = max(0.5, 1.0 / (1.0 + volatility_pct / 100.0))
        votes.append({
            "store_id": store_id,
            "category": category,
            "weight": source_weight * freshness_weight * sample_weight * volatility_weight,
            "last_updated": last["recorded_at"],
            "volatility_pct": volatility_pct,
            "source_quality": source_weight,
        })

    retailer_agreement = _retailer_agreement(votes, series_by_store)
    history_labels = []
    for store_id, observations in history_by_store.items():
        history_labels.extend(
            _future_labels(observations, horizon, store_id)
        )
    history_labels.sort(key=lambda item: (item[0], item[1]))
    calibration = _chronological_calibration(history_labels)

    current_count = len(current_by_store)
    has_market_movement = bool(votes)
    can_use_calibration = calibration["applied"] and current_count > 0
    usable = has_market_movement or can_use_calibration
    if not usable:
        reason = (
            "No recent observed price movement or sufficiently backtested calibration "
            "is available. Current prices alone cannot establish a direction."
        )
        return {
            "available": False,
            "probabilities": None,
            "confidence": "low",
            "confidence_label": "Low confidence",
            "confidence_reason": reason,
            "factors": [],
            "last_updated": None,
            "method": None,
            "retailer_movement_count": 0,
            "retailer_count": current_count,
            "agreement": None,
            "price_dispersion_pct": _price_dispersion(current_by_store),
            "calibration": calibration,
            "retailer_agreement": retailer_agreement,
            "reason": reason,
        }

    if can_use_calibration:
        base = calibration["probabilities"]
        prior_strength = min(3.0, 1.0 + math.sqrt(calibration["sample_count"]) / 5.0)
        scores = {category: base[category] * prior_strength for category in _CATEGORIES}
    else:
        scores = {category: 1.0 for category in _CATEGORIES}
    for vote in votes:
        scores[vote["category"]] += vote["weight"]

    category_weights = defaultdict(float)
    for vote in votes:
        category_weights[vote["category"]] += vote["weight"]
    total_vote_weight = sum(category_weights.values())
    agreement = (
        max(category_weights.values()) / total_vote_weight
        if total_vote_weight
        else max(calibration["probabilities"].values())
        if can_use_calibration
        else 0.0
    )
    probabilities = _rounded_percentages(scores)
    confidence = _confidence(
        len(votes),
        current_count,
        agreement,
        _price_dispersion(current_by_store),
        votes,
        now,
    )
    factors = _supporting_factors(
        votes,
        current_by_store,
        current_count,
        agreement,
        calibration,
        confidence,
    )
    evidence_times = [vote["last_updated"] for vote in votes]
    evidence_times.extend(
        current["recorded_at"] for current in current_by_store.values()
    )
    last_updated = max(evidence_times) if evidence_times else None
    sample_observation_count = sum(
        len([
            p for p in points
            if (now - timedelta(days=horizon)) <= p["recorded_at"] <= now
        ])
        for points in series_by_store.values()
    )
    return {
        "available": True,
        "probabilities": probabilities,
        "confidence": confidence,
        "confidence_label": f"{confidence.title()} confidence",
        "confidence_reason": _confidence_reason(
            confidence, len(votes), agreement
        ),
        "factors": factors,
        "last_updated": last_updated.strftime("%Y-%m-%d %H:%M") if last_updated else None,
        "sample_size": sample_observation_count,
        "freshness_days": (
            round(max(0.0, (now - last_updated).total_seconds() / 86400), 2)
            if last_updated
            else None
        ),
        "explanation": (
            "Calculated by weighting each retailer's recent directional movement by "
            "tracking source quality, recency, sample count, and volatility, combined "
            "with a chronologically calibrated historical prior (never guaranteed outcomes)."
        ),
        "method": (
            "Chronologically backtested market-signal estimate"
            if can_use_calibration
            else "Limited-evidence market-signal estimate"
        ),
        "retailer_movement_count": len(votes),
        "retailer_count": current_count,
        "agreement": round(agreement, 3),
        "price_dispersion_pct": _price_dispersion(current_by_store),
        "calibration": calibration,
        "retailer_agreement": retailer_agreement,
        "reason": None,
    }


def _current_prices(product_id, offers, now):
    grouped = defaultdict(list)
    for offer in offers if isinstance(offers, (list, tuple)) else ():
        if not isinstance(offer, dict) or _optional_id(offer.get("product_id")) != product_id:
            continue
        store_id = _optional_id(offer.get("store_id"))
        price = _price(offer.get("price"))
        updated = _timestamp(offer.get("last_updated"))
        if (
            store_id is None
            or price is None
            or updated is None
            or updated > now
            or (now - updated).total_seconds() > _MAX_CURRENT_AGE_DAYS * 86400
        ):
            continue
        grouped[store_id].append({
            "recorded_at": _utc_naive(updated),
            "price": price,
            "tracking_source": None,
            "kind": "current",
        })

    selected = {}
    for store_id, candidates in grouped.items():
        newest = max(item["recorded_at"] for item in candidates)
        newest_prices = {
            item["price"] for item in candidates if item["recorded_at"] == newest
        }
        if len(newest_prices) == 1:
            selected[store_id] = {
                "recorded_at": newest,
                "price": next(iter(newest_prices)),
                "tracking_source": None,
                "kind": "current",
            }
    return selected


def _histories(product_id, histories, now):
    normalized = {}
    if not isinstance(histories, dict):
        return normalized
    for raw_store_id, history in histories.items():
        store_id = _optional_id(raw_store_id)
        if store_id is None or not isinstance(history, dict):
            continue
        history_product_id = history.get("product_id")
        history_store_id = history.get("store_id")
        if (
            history_product_id is not None
            and _optional_id(history_product_id) != product_id
        ) or (
            history_store_id is not None
            and _optional_id(history_store_id) != store_id
        ):
            continue
        observations = []
        for observation in history.get("observations", ()):
            if not isinstance(observation, dict):
                continue
            observation_product_id = observation.get("product_id")
            observation_store_id = observation.get("store_id")
            if (
                observation_product_id is not None
                and _optional_id(observation_product_id) != product_id
            ) or (
                observation_store_id is not None
                and _optional_id(observation_store_id) != store_id
            ):
                continue
            recorded_at = _timestamp(observation.get("recorded_at"))
            price = _price(observation.get("price"))
            if recorded_at is None or price is None or _utc_naive(recorded_at) > now:
                continue
            observations.append({
                "recorded_at": _utc_naive(recorded_at),
                "price": price,
                "tracking_source": _normalized_source(
                    observation.get("tracking_source") or "legacy"
                ),
                "kind": "history",
            })
        by_timestamp = {}
        for observation in observations:
            by_timestamp[observation["recorded_at"]] = observation
        normalized[store_id] = sorted(
            by_timestamp.values(), key=lambda item: item["recorded_at"]
        )
    return normalized


def _future_labels(observations, horizon, store_id):
    """Return non-overlapping, same-retailer historical outcomes."""
    points = sorted(
        (item for item in observations if item["kind"] == "history"),
        key=lambda item: item["recorded_at"],
    )
    grace_days = max(2, int(horizon * 0.25))
    labels = []
    next_origin = None
    target_index = 0
    for origin in points:
        origin_time = origin["recorded_at"]
        if next_origin is not None and origin_time < next_origin:
            continue
        target_start = origin_time + timedelta(days=horizon)
        target_end = target_start + timedelta(days=grace_days)
        while (
            target_index < len(points)
            and points[target_index]["recorded_at"] < target_start
        ):
            target_index += 1
        if target_index >= len(points):
            break
        target = points[target_index]
        if target["recorded_at"] > target_end:
            continue
        change = (target["price"] - origin["price"]) / origin["price"]
        if change <= -_MIN_DIRECTIONAL_CHANGE:
            label = "decrease"
        elif change >= _MIN_DIRECTIONAL_CHANGE:
            label = "increase"
        else:
            label = "stable"
        labels.append((origin_time, store_id, label))
        next_origin = target["recorded_at"]
    return labels


def _chronological_calibration(labels):
    sample_count = len(labels)
    result = {
        "sample_count": sample_count,
        "applied": False,
        "probabilities": {category: 1 / 3 for category in _CATEGORIES},
        "backtest_brier_score": None,
        "uniform_brier_score": None,
    }
    if sample_count < 20:
        return result

    training_counts = {category: 1 for category in _CATEGORIES}
    for item in labels[:10]:
        training_counts[item[2]] += 1
    scores = []
    for index in range(10, sample_count):
        total = sum(training_counts.values())
        predicted = {
            category: training_counts[category] / total
            for category in _CATEGORIES
        }
        scores.append(_brier_score(predicted, labels[index][2]))
        training_counts[labels[index][2]] += 1
    if not scores:
        return result
    backtest_score = sum(scores) / len(scores)
    uniform_score = 2 / 3
    result["backtest_brier_score"] = round(backtest_score, 5)
    result["uniform_brier_score"] = round(uniform_score, 5)
    if backtest_score < uniform_score:
        result["applied"] = True
        result["probabilities"] = _smoothed_distribution(
            [item[2] for item in labels]
        )
    return result


def _market_indicators(history_by_store, now):
    """Calculate conservative market features only from valid historical points."""
    momentum = {}
    for window in _MOMENTUM_WINDOWS:
        retailers = {}
        for store_id, points in sorted(history_by_store.items()):
            retailers[store_id] = _price_momentum(
                points,
                now,
                window,
            )
        available_count = sum(
            1 for indicator in retailers.values()
            if indicator["available"]
        )
        momentum[f"{window}_day"] = {
            "available": available_count > 0,
            "retailer_count": available_count,
            "formula": "(latest observed price - reference observed price) / reference observed price * 100",
            "retailers": retailers,
        }

    volatility_retailers = {}
    for store_id, points in sorted(history_by_store.items()):
        volatility_retailers[store_id] = _recent_price_volatility(points, now)
    volatility_available_count = sum(
        1 for indicator in volatility_retailers.values()
        if indicator["available"]
    )

    sudden_retailers = {}
    for store_id, points in sorted(history_by_store.items()):
        sudden_retailers[store_id] = _sudden_price_movement(points)
    sudden_available_count = sum(
        1 for indicator in sudden_retailers.values()
        if indicator["available"]
    )

    return {
        "momentum": momentum,
        "volatility": {
            "available": volatility_available_count > 0,
            "retailer_count": volatility_available_count,
            "window_days": _VOLATILITY_WINDOW_DAYS,
            "retailers": volatility_retailers,
        },
        "sudden_movements": {
            "available": sudden_available_count > 0,
            "retailer_count": sudden_available_count,
            "retailers": sudden_retailers,
        },
    }


def _historical_points(points):
    return [
        point for point in (points if isinstance(points, (list, tuple)) else ())
        if isinstance(point, dict)
        and point.get("kind") == "history"
        and isinstance(point.get("recorded_at"), datetime)
        and point.get("price") is not None
    ]


def _price_momentum(points, now, window_days):
    points = _historical_points(points)
    if len(points) < 2:
        return {
            "available": False,
            "reason": "At least two timestamped observations are required.",
            "percentage": None,
            "from_timestamp": None,
            "to_timestamp": None,
        }

    points = sorted(points, key=lambda point: point["recorded_at"])
    latest = points[-1]
    if (now - latest["recorded_at"]).total_seconds() > _MAX_CURRENT_AGE_DAYS * 86400:
        return {
            "available": False,
            "reason": "The latest historical observation is stale.",
            "percentage": None,
            "from_timestamp": None,
            "to_timestamp": None,
        }
    if latest["recorded_at"] > now:
        return {
            "available": False,
            "reason": "The latest historical observation is dated in the future.",
            "percentage": None,
            "from_timestamp": None,
            "to_timestamp": None,
        }

    cutoff = now - timedelta(days=window_days)
    candidates = [
        point for point in points
        if abs((point["recorded_at"] - cutoff).total_seconds()) <=
        _MOMENTUM_CUTOFF_GRACE_DAYS * 86400
    ]
    if not candidates:
        return {
            "available": False,
            "reason": (
                f"No timestamped observation is available near the "
                f"{window_days}-day cutoff."
            ),
            "percentage": None,
            "from_timestamp": None,
            "to_timestamp": None,
        }

    reference = min(
        candidates,
        key=lambda point: (
            abs((point["recorded_at"] - cutoff).total_seconds()),
            point["recorded_at"],
        ),
    )
    elapsed_days = (latest["recorded_at"] - reference["recorded_at"]).total_seconds() / 86400
    if (
        reference["recorded_at"] >= latest["recorded_at"]
        or elapsed_days < window_days - _MOMENTUM_CUTOFF_GRACE_DAYS
    ):
        return {
            "available": False,
            "reason": "The available observations do not cover the required window.",
            "percentage": None,
            "from_timestamp": None,
            "to_timestamp": None,
        }

    reference_price = reference["price"]
    latest_price = latest["price"]
    if reference_price <= 0:
        return {
            "available": False,
            "reason": "The reference price is not positive.",
            "percentage": None,
            "from_timestamp": None,
            "to_timestamp": None,
        }
    percentage = float(
        (latest_price - reference_price) / reference_price * Decimal("100")
    )
    return {
        "available": True,
        "reason": None,
        "percentage": round(percentage, 2),
        "from_timestamp": reference["recorded_at"].strftime("%Y-%m-%d %H:%M"),
        "to_timestamp": latest["recorded_at"].strftime("%Y-%m-%d %H:%M"),
    }


def _recent_price_volatility(points, now):
    points = _historical_points(points)
    cutoff = now - timedelta(days=_VOLATILITY_WINDOW_DAYS)
    recent = [
        point for point in points
        if cutoff <= point["recorded_at"] <= now
    ]
    recent = sorted(recent, key=lambda point: point["recorded_at"])
    if len(recent) < _MIN_VOLATILITY_OBSERVATIONS:
        return {
            "available": False,
            "reason": (
                f"At least {_MIN_VOLATILITY_OBSERVATIONS} timestamped observations "
                f"within {_VOLATILITY_WINDOW_DAYS} days are required."
            ),
            "absolute": None,
            "relative_percentage": None,
            "label": None,
            "observation_count": len(recent),
        }
    span_days = (
        recent[-1]["recorded_at"] - recent[0]["recorded_at"]
    ).total_seconds() / 86400
    if span_days < _VOLATILITY_MIN_SPAN_DAYS:
        return {
            "available": False,
            "reason": (
                f"Observations must span at least "
                f"{_VOLATILITY_MIN_SPAN_DAYS} days."
            ),
            "absolute": None,
            "relative_percentage": None,
            "label": None,
            "observation_count": len(recent),
        }

    prices = [float(point["price"]) for point in recent]
    average = sum(prices) / len(prices)
    if average <= 0:
        return {
            "available": False,
            "reason": "The observed prices do not permit a valid volatility calculation.",
            "absolute": None,
            "relative_percentage": None,
            "label": None,
            "observation_count": len(recent),
        }
    absolute = pstdev(prices)
    relative = absolute / average * 100
    if relative < 5:
        label = "Low"
    elif relative < 15:
        label = "Moderate"
    else:
        label = "High"
    return {
        "available": True,
        "reason": None,
        "absolute": round(absolute, 2),
        "relative_percentage": round(relative, 2),
        "label": label,
        "observation_count": len(recent),
    }


def _sudden_price_movement(points):
    points = _historical_points(points)
    points = sorted(points, key=lambda point: point["recorded_at"])
    if len(points) < _MIN_SUDDEN_MOVEMENT_OBSERVATIONS:
        return {
            "available": False,
            "reason": (
                f"At least {_MIN_SUDDEN_MOVEMENT_OBSERVATIONS} timestamped "
                "observations are required."
            ),
            "detected": False,
            "percentage": None,
            "timestamp": None,
            "direction": None,
            "threshold_percentage": None,
            "observation_count": len(points),
        }

    movements = []
    for previous, current in zip(points, points[1:]):
        if previous["price"] <= 0:
            continue
        percentage = float(
            (current["price"] - previous["price"])
            / previous["price"]
            * Decimal("100")
        )
        movements.append({
            "percentage": percentage,
            "timestamp": current["recorded_at"],
            "direction": (
                "increase" if percentage > 0
                else "decrease" if percentage < 0
                else "stable"
            ),
        })
    if len(movements) < 5:
        return {
            "available": False,
            "reason": "At least five valid consecutive movements are required.",
            "detected": False,
            "percentage": None,
            "timestamp": None,
            "direction": None,
            "threshold_percentage": None,
            "observation_count": len(points),
        }

    absolute_movements = [abs(item["percentage"]) for item in movements]
    median_absolute = median(absolute_movements)
    mad = median(
        abs(value - median_absolute) for value in absolute_movements
    )
    threshold = max(
        float(_SUDDEN_MIN_ABSOLUTE_PERCENTAGE),
        median_absolute + float(_SUDDEN_MAD_MULTIPLIER) * mad,
    )
    candidates = [
        item for item in movements
        if abs(item["percentage"]) >= threshold
    ]
    if not candidates:
        return {
            "available": True,
            "reason": None,
            "detected": False,
            "percentage": None,
            "timestamp": None,
            "direction": None,
            "threshold_percentage": round(threshold, 2),
            "observation_count": len(points),
        }

    detected = max(candidates, key=lambda item: abs(item["percentage"]))
    return {
        "available": True,
        "reason": None,
        "detected": True,
        "percentage": round(detected["percentage"], 2),
        "timestamp": detected["timestamp"].strftime("%Y-%m-%d %H:%M"),
        "direction": detected["direction"],
        "threshold_percentage": round(threshold, 2),
        "observation_count": len(points),
    }


def _retailer_agreement(votes, series_by_store):
    directions = {
        vote["store_id"]: vote["category"]
        for vote in votes
    }
    counts = defaultdict(int)
    for direction in directions.values():
        counts[direction] += 1
    missing_retailer_count = len(set(series_by_store) - set(directions))
    available_retailer_count = len(directions)
    if not available_retailer_count:
        return {
            "available": False,
            "reason": "No retailer-level movement is available.",
            "available_retailer_count": 0,
            "missing_retailer_count": missing_retailer_count,
            "agreeing_retailers": 0,
            "disagreeing_retailers": 0,
            "agreement_ratio": None,
            "dominant_direction": None,
            "directions": directions,
        }
    dominant_direction = max(
        _CATEGORIES,
        key=lambda category: (counts[category], -_CATEGORIES.index(category)),
    )
    agreeing_retailers = counts[dominant_direction]
    disagreeing_retailers = available_retailer_count - agreeing_retailers
    return {
        "available": available_retailer_count >= 2,
        "reason": (
            None if available_retailer_count >= 2
            else "At least two retailer movements are required."
        ),
        "available_retailer_count": available_retailer_count,
        "missing_retailer_count": missing_retailer_count,
        "agreeing_retailers": agreeing_retailers,
        "disagreeing_retailers": disagreeing_retailers,
        "agreement_ratio": round(
            agreeing_retailers / available_retailer_count,
            3,
        ),
        "dominant_direction": dominant_direction,
        "directions": directions,
    }


def _smoothed_distribution(labels):
    counts = {category: 1 for category in _CATEGORIES}
    for label in labels:
        counts[label] += 1
    denominator = sum(counts.values())
    return {category: counts[category] / denominator for category in _CATEGORIES}


def _brier_score(probabilities, actual):
    return sum(
        (probabilities[category] - (1.0 if category == actual else 0.0)) ** 2
        for category in _CATEGORIES
    )


def _confidence(vote_count, current_count, agreement, dispersion, votes, now):
    movement_ages = [
        (now - vote["last_updated"]).total_seconds() / 86400 for vote in votes
    ]
    newest_movement_age = max(movement_ages) if movement_ages else float("inf")
    source_quality = (
        sum(vote["source_quality"] for vote in votes) / vote_count
        if vote_count
        else 0
    )
    volatility_pct = max(
        (vote["volatility_pct"] for vote in votes), default=0.0
    )
    if (
        vote_count >= 5
        and current_count >= 3
        and agreement >= 0.8
        and newest_movement_age <= MAX_STALENESS_DAYS
        and source_quality >= 0.9
        and volatility_pct <= 15
        and (dispersion is None or dispersion <= 10)
    ):
        return "high"
    if (
        vote_count >= 2
        and current_count >= 2
        and agreement >= 0.65
        and newest_movement_age <= MAX_STALENESS_DAYS
        and source_quality >= 0.75
        and volatility_pct <= 30
        and (dispersion is None or dispersion <= 20)
    ):
        return "medium"
    return "low"


def _supporting_factors(votes, current_prices, current_count, agreement, calibration, confidence):
    factors = []
    if votes:
        counts = defaultdict(int)
        for vote in votes:
            counts[vote["category"]] += 1
        top_category = max(
            _CATEGORIES,
            key=lambda category: (counts[category], -_CATEGORIES.index(category)),
        )
        factors.append(
            f"{counts[top_category]} of {len(votes)} recent retailer price movements "
            f"indicate {top_category} prices."
        )
        if agreement < 0.65:
            factors.append("Retailer movements conflict, reducing confidence.")
        elif agreement >= 0.8:
            factors.append("Recent retailer price movements are broadly aligned.")
    if current_count:
        factors.append(
            f"Fresh current prices are available from {current_count} retailer(s)."
        )
    if current_count >= 2:
        dispersion = _price_dispersion(current_prices)
        if dispersion is not None:
            factors.append(
                f"Current retailer prices differ by about {dispersion:.1f}% "
                "(used for confidence, not direction)."
            )
    if calibration["sample_count"] >= 20:
        if calibration["applied"]:
            factors.append(
                f"Historical outcomes improved on a chronological backtest "
                f"({calibration['sample_count']} labelled examples)."
            )
        else:
            factors.append(
                "Historical labels did not outperform a neutral baseline in "
                "chronological backtesting."
            )
    elif confidence == "low":
        factors.append(
            "The historical labelled sample is too small for calibrated probabilities."
        )
    return factors[:4]


def _confidence_reason(confidence, vote_count, agreement):
    if confidence == "high":
        return (
            "Several fresh retailer movements agree, with multiple current prices "
            "and limited price dispersion."
        )
    if confidence == "medium":
        return (
            "More than one retailer series supports the outlook, but sample size, "
            "agreement, or price spread limits confidence."
        )
    if vote_count == 0:
        return (
            "The outlook relies on historical calibration and current prices; recent "
            "retailer movements are not available."
        )
    if agreement < 0.65:
        return "Retailer price movements conflict, so the probability estimate is uncertain."
    return (
        "Only limited recent retailer movement evidence is available; treat these "
        "probabilities as a low-confidence market signal."
    )


def _price_dispersion(current_prices):
    prices = [item["price"] for item in current_prices.values()]
    if len(prices) < 2:
        return None
    center = sum(prices, Decimal("0")) / len(prices)
    if center <= 0:
        return None
    return float((max(prices) - min(prices)) / center * Decimal("100"))


def _volatility_percentage(points):
    prices = [float(point["price"]) for point in points]
    if len(prices) < 2:
        return 0.0
    average = sum(prices) / len(prices)
    return pstdev(prices) / average * 100 if average > 0 else 0.0


def _rounded_percentages(scores):
    total = sum(scores.values())
    exact = {category: scores[category] / total * 100 for category in _CATEGORIES}
    rounded = {category: math.floor(exact[category]) for category in _CATEGORIES}
    remainder = 100 - sum(rounded.values())
    priority = sorted(
        _CATEGORIES,
        key=lambda category: (exact[category] - rounded[category], -_CATEGORIES.index(category)),
        reverse=True,
    )
    for category in priority[:remainder]:
        rounded[category] += 1
    return rounded


def _required_id(value, name):
    result = _optional_id(value)
    if result is None:
        raise ValueError(f"{name} must be a positive integer")
    return result


def _optional_id(value):
    if isinstance(value, bool):
        return None
    try:
        result = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if result <= 0 or str(value).strip() not in {str(result), f"{result}.0"}:
        return None
    return result


def _price(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        price = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError, OverflowError):
        return None
    if not price.is_finite() or price <= 0 or price > _MAX_PRICE:
        return None
    return price


def _normalized_source(value):
    source = str(value).strip().casefold()
    return source if source in _SOURCE_WEIGHTS else "legacy"


def _timestamp(value):
    if isinstance(value, datetime):
        return value
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day)
    if isinstance(value, str) and value.strip():
        try:
            return datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    return None


def _utc_naive(value):
    if value.utcoffset() is not None:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value
