"""Retailer-series ARIMA(1,1,0) price prediction."""

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

import numpy as np

from services import price_forecast_random_forest as feature_builder


SUPPORTED_HORIZONS = (7, 15, 30)
MIN_TRAINING_OBSERVATIONS = {7: 25, 15: 35, 30: 45}
MAX_STATIONARY_PHI = 0.95
_CENT = Decimal("0.01")
_MAX_PRICE = Decimal("99999999.99")


class ARIMAIneligibleError(ValueError):
    """Raised when a series cannot safely produce an ARIMA forecast."""


def minimum_training_observations(horizon_days):
    """Return the minimum ordered daily observations needed for ARIMA(1,1,0)."""
    feature_builder._validate_horizon(horizon_days)
    return MIN_TRAINING_OBSERVATIONS[horizon_days]


def predict_price(training_observations, horizon_days):
    """Fit a stationary ARIMA(1,1,0) model on first differences and forecast."""
    feature_builder._validate_horizon(horizon_days)
    try:
        history = feature_builder._validated_observations(training_observations)
    except (TypeError, ValueError) as error:
        raise ARIMAIneligibleError(str(error)) from error

    required = minimum_training_observations(horizon_days)
    if len(history) < required:
        raise ARIMAIneligibleError(
            f"At least {required} observations are required for ARIMA; "
            f"{len(history)} are available."
        )

    prices = np.array([float(row["price"]) for row in history], dtype=np.float64)
    diffs = np.diff(prices)
    if len(diffs) < 3 or float(np.std(diffs)) < 1e-9:
        raise ARIMAIneligibleError(
            "Price series has insufficient variation for ARIMA."
        )

    x_lag = diffs[:-1]
    y_target = diffs[1:]
    if float(np.std(x_lag)) < 1e-9:
        raise ARIMAIneligibleError(
            "Differenced price series has zero lag variance for ARIMA."
        )

    design = np.column_stack([np.ones(len(x_lag), dtype=np.float64), x_lag])
    try:
        coeffs, _, _, _ = np.linalg.lstsq(design, y_target, rcond=None)
    except np.linalg.LinAlgError as error:
        raise ARIMAIneligibleError("ARIMA parameter estimation failed.") from error

    intercept = float(coeffs[0])
    phi = float(coeffs[1])
    if (
        not np.isfinite(intercept)
        or not np.isfinite(phi)
        or abs(phi) >= MAX_STATIONARY_PHI
    ):
        raise ARIMAIneligibleError(
            "Estimated ARIMA(1,1,0) coefficients are non-stationary."
        )

    level = float(prices[-1])
    prev_diff = float(diffs[-1])
    for _ in range(horizon_days):
        next_diff = intercept + phi * prev_diff
        level += next_diff
        prev_diff = next_diff
        if not np.isfinite(level) or level <= 0:
            raise ARIMAIneligibleError(
                "ARIMA forecast moved outside positive finite bounds."
            )

    return _persistable_prediction(level)


def _persistable_prediction(value):
    try:
        prediction = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError, OverflowError) as error:
        raise ARIMAIneligibleError(
            "ARIMA prediction is not a finite persistable price."
        ) from error
    if not prediction.is_finite() or prediction <= 0 or prediction > _MAX_PRICE:
        raise ARIMAIneligibleError(
            "ARIMA prediction is not a finite persistable price."
        )
    try:
        prediction = prediction.quantize(_CENT, rounding=ROUND_HALF_UP)
    except InvalidOperation as error:
        raise ARIMAIneligibleError(
            "ARIMA prediction cannot be represented as DECIMAL(10,2)."
        ) from error
    if prediction <= 0 or prediction > _MAX_PRICE:
        raise ARIMAIneligibleError(
            "ARIMA prediction cannot be represented as DECIMAL(10,2)."
        )
    return prediction
