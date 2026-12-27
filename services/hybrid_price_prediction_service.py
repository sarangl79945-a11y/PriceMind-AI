"""Hybrid Price Prediction Engine combining historical ML forecasts and AI market intelligence."""

from decimal import Decimal, ROUND_HALF_UP

_CENT = Decimal("0.01")


def _to_decimal(val):
    if val is None:
        return None
    return Decimal(str(val)).quantize(_CENT, rounding=ROUND_HALF_UP)


def generate_hybrid_predictions(
    product_id,
    current_price,
    historical_forecasts=None,
    market_analysis=None,
    records_count=0,
):
    """Generate 7-day, 15-day, and 30-day predictions without fabricating historical data.

    - Uses 'historical_ml' or 'hybrid' when verified historical forecasts exist.
    - Uses 'market_estimate' when historical data is insufficient but current_price
      and market_analysis have sufficient evidence (confidence_score >= 0.45, records >= 2).
    - Otherwise returns 'insufficient' with 'INSUFFICIENT DATA'.
    """
    curr = _to_decimal(current_price)
    hist = historical_forecasts or {}
    analysis = market_analysis or {}
    direction = analysis.get("predicted_direction", "insufficient")
    conf_score = float(analysis.get("confidence_score", 0.0) or 0.0)
    factors = analysis.get("influencing_factors") or []

    has_history = bool(hist.get(7) or hist.get(30))
    has_market_evidence = curr is not None and curr > 0 and records_count >= 2 and conf_score >= 0.45

    predictions = []
    for horizon in (7, 15, 30):
        hist_entry = hist.get(horizon)
        if has_history and hist_entry and hist_entry.get("predicted_price") is not None:
            pred = _to_decimal(hist_entry["predicted_price"])
            lower = _to_decimal(hist_entry.get("lower_bound")) or (pred * Decimal("0.96")).quantize(_CENT)
            upper = _to_decimal(hist_entry.get("upper_bound")) or (pred * Decimal("1.04")).quantize(_CENT)
            origin = "hybrid" if has_market_evidence else "historical_ml"
            conf_level = "high" if (has_market_evidence and conf_score >= 0.7) else "medium"
        elif has_market_evidence:
            shift = Decimal("0.00")
            if direction == "decrease":
                shift = Decimal("-0.03") if horizon == 7 else (Decimal("-0.05") if horizon == 15 else Decimal("-0.07"))
            elif direction == "increase":
                shift = Decimal("0.02") if horizon == 7 else (Decimal("0.04") if horizon == 15 else Decimal("0.05"))
            pred = (curr * (Decimal("1.00") + shift)).quantize(_CENT, rounding=ROUND_HALF_UP)
            spread = Decimal("0.03") if horizon == 7 else Decimal("0.05")
            lower = (pred * (Decimal("1.00") - spread)).quantize(_CENT, rounding=ROUND_HALF_UP)
            upper = (pred * (Decimal("1.00") + spread)).quantize(_CENT, rounding=ROUND_HALF_UP)
            origin = "market_estimate"
            conf_level = "medium" if conf_score >= 0.65 else "low"
        else:
            predictions.append({
                "product_id": product_id,
                "horizon_days": horizon,
                "prediction_origin": "insufficient",
                "current_price": curr,
                "predicted_price": None,
                "lower_bound": None,
                "upper_bound": None,
                "confidence_level": "insufficient",
                "recommendation": "INSUFFICIENT DATA",
                "reasoning": "Insufficient verified price history and external market evidence.",
            })
            continue

        if curr is not None and pred < curr * Decimal("0.97"):
            rec = "WAIT"
            reason = f"Expected {horizon}-day price (₹{pred}) is lower than current price (₹{curr})."
        elif curr is not None and pred > curr * Decimal("1.02"):
            rec = "BUY NOW"
            reason = f"Expected {horizon}-day price (₹{pred}) may rise above current price (₹{curr})."
        else:
            rec = "BUY NOW" if direction == "increase" else "INSUFFICIENT DATA"
            reason = f"Market signals indicate {direction} trend." if factors else "Price expected to remain stable."

        predictions.append({
            "product_id": product_id,
            "horizon_days": horizon,
            "prediction_origin": origin,
            "current_price": curr,
            "predicted_price": pred,
            "lower_bound": lower,
            "upper_bound": upper,
            "confidence_level": conf_level,
            "recommendation": rec,
            "reasoning": reason,
        })

    return predictions
