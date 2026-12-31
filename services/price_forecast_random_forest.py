"""Retailer-series Random Forest price prediction."""

import math
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from statistics import pstdev

from sklearn.ensemble import RandomForestRegressor


SUPPORTED_HORIZONS = (7, 15, 30)
MIN_FEATURE_OBSERVATIONS = 15
MIN_SUPERVISED_EXAMPLES = 20
RANDOM_STATE = 42
N_ESTIMATORS = 100
MAX_DEPTH = 8
MIN_SAMPLES_LEAF = 2
_CENT = Decimal("0.01")
_MAX_PRICE = Decimal("99999999.99")
_FEATURE_LAGS = (0, 1, 2, 3, 7, 14)
_CHANGE_LAGS = (1, 3, 7)
_ROLLING_WINDOWS = (3, 7, 14)

FEATURE_NAMES = (
    *(f"price_lag_{lag}" for lag in _FEATURE_LAGS),
    *(f"price_change_{lag}" for lag in _CHANGE_LAGS),
    *(f"relative_change_{lag}" for lag in _CHANGE_LAGS),
    *(
        name
        for window in _ROLLING_WINDOWS
        for name in (
            f"rolling_mean_{window}",
            f"rolling_std_{window}",
            f"rolling_min_{window}",
            f"rolling_max_{window}",
        )
    ),
)


class RandomForestIneligibleError(ValueError):
    """Raised when a series cannot safely produce a Random Forest forecast."""


def minimum_training_observations(horizon_days):
    """Return a conservative daily-history lower bound for fitting this horizon."""
    _validate_horizon(horizon_days)
    return MIN_FEATURE_OBSERVATIONS + horizon_days + MIN_SUPERVISED_EXAMPLES


def build_features(observations, end_index):
    """Return fixed-order features using only observations through ``end_index``."""
    if isinstance(end_index, bool) or not isinstance(end_index, int):
        raise TypeError("end_index must be an integer")
    if end_index < 0 or end_index >= len(observations):
        raise IndexError("end_index is outside observations")

    history = _validated_observations(observations[:end_index + 1])
    if len(history) < MIN_FEATURE_OBSERVATIONS:
        raise RandomForestIneligibleError(
            f"At least {MIN_FEATURE_OBSERVATIONS} observations are required for features."
        )

    prices = [row["price"] for row in history]
    latest = prices[-1]
    values = [float(prices[-1 - lag]) for lag in _FEATURE_LAGS]
    for lag in _CHANGE_LAGS:
        values.append(float(latest - prices[-1 - lag]))
    for lag in _CHANGE_LAGS:
        values.append(float((latest - prices[-1 - lag]) / prices[-1 - lag]))
    for window in _ROLLING_WINDOWS:
        sample = [float(price) for price in prices[-window:]]
        values.extend((
            sum(sample) / window,
            pstdev(sample),
            min(sample),
            max(sample),
        ))

    if len(values) != len(FEATURE_NAMES) or not all(math.isfinite(value) for value in values):
        raise ValueError("Feature generation produced an invalid feature vector")
    return tuple(values)


def build_supervised_examples(observations, horizon_days):
    """Build ordered feature/target pairs whose labels are present in the input."""
    _validate_horizon(horizon_days)
    history = _validated_observations(observations)
    features = []
    targets = []

    for index in range(MIN_FEATURE_OBSERVATIONS - 1, len(history) - 1):
        origin = history[index]
        target_date = origin["date"] + timedelta(days=horizon_days)
        actual = min(
            history[index + 1:],
            key=lambda row: abs((row["date"] - target_date).days),
        )
        elapsed_days = (actual["date"] - origin["date"]).days
        if (
            abs((actual["date"] - target_date).days) > 1
            or elapsed_days < horizon_days - 1
        ):
            continue

        features.append(build_features(history, index))
        targets.append(actual["price"])

    return features, targets


def predict_price(training_observations, horizon_days):
    """Fit a bounded direct-horizon model and return a persistable Decimal price."""
    _validate_horizon(horizon_days)
    try:
        features, targets = build_supervised_examples(
            training_observations, horizon_days
        )
    except (TypeError, ValueError) as error:
        raise RandomForestIneligibleError(str(error)) from error
    if len(targets) < MIN_SUPERVISED_EXAMPLES:
        raise RandomForestIneligibleError(
            f"At least {MIN_SUPERVISED_EXAMPLES} supervised examples are required; "
            f"{len(targets)} are available."
        )

    estimator = RandomForestRegressor(
        n_estimators=N_ESTIMATORS,
        max_depth=MAX_DEPTH,
        min_samples_leaf=MIN_SAMPLES_LEAF,
        random_state=RANDOM_STATE,
        n_jobs=1,
    )
    estimator.fit(features, [float(target) for target in targets])
    predictions = estimator.predict([build_features(
        training_observations, len(training_observations) - 1
    )])
    if len(predictions) != 1:
        raise ValueError("Random Forest returned an unexpected prediction count")
    return _persistable_prediction(predictions[0])


def _persistable_prediction(value):
    try:
        prediction = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError, OverflowError) as error:
        raise RandomForestIneligibleError(
            "Random Forest prediction is not a finite persistable price."
        ) from error
    if not prediction.is_finite() or prediction <= 0 or prediction > _MAX_PRICE:
        raise RandomForestIneligibleError(
            "Random Forest prediction is not a finite persistable price."
        )
    try:
        prediction = prediction.quantize(_CENT, rounding=ROUND_HALF_UP)
    except InvalidOperation as error:
        raise RandomForestIneligibleError(
            "Random Forest prediction cannot be represented as DECIMAL(10,2)."
        ) from error
    if prediction <= 0 or prediction > _MAX_PRICE:
        raise RandomForestIneligibleError(
            "Random Forest prediction cannot be represented as DECIMAL(10,2)."
        )
    return prediction


def _validated_observations(observations):
    try:
        rows = tuple(observations)
    except TypeError as error:
        raise TypeError("observations must be an iterable of cleaned rows") from error

    result = []
    previous_date = None
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("Observations must be cleaned row dictionaries")
        observed_date = row.get("date")
        if isinstance(observed_date, datetime):
            observed_date = observed_date.date()
        if not isinstance(observed_date, date):
            raise ValueError("Each observation must have a valid date")
        if previous_date is not None and observed_date <= previous_date:
            raise ValueError("Observations must be ordered with unique dates")

        try:
            price = Decimal(str(row.get("price")))
        except (InvalidOperation, ValueError, TypeError, OverflowError) as error:
            raise ValueError("Observation prices must be finite positive values") from error
        if not price.is_finite() or price <= 0 or price > _MAX_PRICE:
            raise ValueError("Observation prices must be finite positive values")

        result.append({"date": observed_date, "price": price})
        previous_date = observed_date
    return tuple(result)


def _validate_horizon(horizon_days):
    if (
        isinstance(horizon_days, bool)
        or not isinstance(horizon_days, int)
        or horizon_days not in SUPPORTED_HORIZONS
    ):
            raise ValueError("horizon_days must be 7, 15, or 30")
