"""Retailer-series XGBoost price prediction."""

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from xgboost import XGBRegressor

from services import price_forecast_random_forest as feature_builder


MIN_SUPERVISED_EXAMPLES = feature_builder.MIN_SUPERVISED_EXAMPLES
RANDOM_STATE = 42
N_ESTIMATORS = 100
MAX_DEPTH = 3
LEARNING_RATE = 0.05
MIN_CHILD_WEIGHT = 2
_CENT = Decimal("0.01")
_MAX_PRICE = Decimal("99999999.99")


class XGBoostIneligibleError(ValueError):
    """Raised when a series cannot safely produce an XGBoost forecast."""


def minimum_training_observations(horizon_days):
    """Return the feature builder's conservative daily-history lower bound."""
    return feature_builder.minimum_training_observations(horizon_days)


def predict_price(training_observations, horizon_days):
    """Fit a bounded direct-horizon model and return a persistable Decimal price."""
    try:
        features, targets = feature_builder.build_supervised_examples(
            training_observations, horizon_days
        )
    except (feature_builder.RandomForestIneligibleError, ValueError) as error:
        raise XGBoostIneligibleError(str(error)) from error

    if len(targets) < MIN_SUPERVISED_EXAMPLES:
        raise XGBoostIneligibleError(
            f"At least {MIN_SUPERVISED_EXAMPLES} supervised examples are required; "
            f"{len(targets)} are available."
        )

    estimator = XGBRegressor(
        objective="reg:squarederror",
        n_estimators=N_ESTIMATORS,
        max_depth=MAX_DEPTH,
        learning_rate=LEARNING_RATE,
        min_child_weight=MIN_CHILD_WEIGHT,
        subsample=1.0,
        colsample_bytree=1.0,
        reg_lambda=1.0,
        random_state=RANDOM_STATE,
        n_jobs=1,
        tree_method="hist",
        verbosity=0,
    )
    estimator.fit(features, [float(target) for target in targets])
    predictions = estimator.predict([feature_builder.build_features(
        training_observations, len(training_observations) - 1
    )])
    if len(predictions) != 1:
        raise ValueError("XGBoost returned an unexpected prediction count")
    return _persistable_prediction(predictions[0])


def _persistable_prediction(value):
    try:
        prediction = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError, OverflowError) as error:
        raise XGBoostIneligibleError(
            "XGBoost prediction is not a finite persistable price."
        ) from error
    if not prediction.is_finite() or prediction <= 0 or prediction > _MAX_PRICE:
        raise XGBoostIneligibleError(
            "XGBoost prediction is not a finite persistable price."
        )
    try:
        prediction = prediction.quantize(_CENT, rounding=ROUND_HALF_UP)
    except InvalidOperation as error:
        raise XGBoostIneligibleError(
            "XGBoost prediction cannot be represented as DECIMAL(10,2)."
        ) from error
    if prediction <= 0 or prediction > _MAX_PRICE:
        raise XGBoostIneligibleError(
            "XGBoost prediction cannot be represented as DECIMAL(10,2)."
        )
    return prediction
