"""Conservative, retailer-specific price forecasts from collected history.

Forecasts are experimental estimates. This module uses only validated automatic
observations with completed collection-run metadata; it never fills missing
dates or combines products or retailers.
"""

import logging
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from database import get_db_connection
from services import price_forecast_arima as arima
from services import price_forecast_random_forest as random_forest
from services import price_forecast_xgboost as xgboost

logger = logging.getLogger(__name__)

HORIZONS = (7, 15, 30)
MIN_OBSERVATIONS = {7: 30, 15: 50, 30: 90}
COVERAGE_DAYS = {7: 35, 15: 55, 30: 105}
MIN_TRAINING = {7: 14, 15: 20, 30: 30}
MIN_BACKTEST_ORIGINS = 5
MAX_COLLECTION_GAP_DAYS = 3
MAX_STALENESS_DAYS = 2
INTERVAL_LEVEL = Decimal("80.00")
MODEL_ALPHA = Decimal("0.30")
MIN_RELATIVE_IMPROVEMENT = Decimal("0.05")
_CENT = Decimal("0.01")
_MAX_DECIMAL_10_2 = Decimal("99999999.99")
_FORECAST_VALUE_REJECTION_REASON = (
    "Calculated forecast values cannot be represented safely as DECIMAL(10,2)."
)
_DECIMAL_10_2_FORECAST_FIELDS = (
    "predicted_price",
    "lower_bound",
    "upper_bound",
    "backtest_mae",
    "baseline_mae",
)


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
        summary = {
            "pairs": 0,
            "generated": 0,
            "existing": 0,
            "skipped": 0,
            "errors": 0,
            "failures": [],
        }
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
            for pair_index, pair in enumerate(pairs):
                product_id, store_id = pair["product_id"], pair["store_id"]
                pair_savepoint = f"forecast_pair_{pair_index}"
                cursor.execute(f"SAVEPOINT {pair_savepoint}")
                try:
                    observations = self._load_observations(cursor, product_id, store_id)
                except Exception as error:
                    self._rollback_to_savepoint(cursor, pair_savepoint)
                    self._record_generation_failure(
                        summary, product_id, store_id, None, error
                    )
                    continue

                for horizon in HORIZONS:
                    savepoint = f"forecast_horizon_{pair_index}_{horizon}"
                    cursor.execute(f"SAVEPOINT {savepoint}")
                    try:
                        outcome = _forecast_series_for_generation(
                            observations, horizon, as_of=as_of
                        )
                        if not outcome["eligible"]:
                            inserted = None
                        else:
                            inserted = self._save_forecast(
                                cursor, product_id, store_id, horizon, outcome
                            )
                    except Exception as error:
                        self._rollback_to_savepoint(cursor, savepoint)
                        self._record_generation_failure(
                            summary, product_id, store_id, horizon, error
                        )
                        continue

                    if inserted is None:
                        summary["skipped"] += 1
                        logger.info(
                            "Forecast skipped product_id=%s store_id=%s horizon=%s: %s",
                            product_id,
                            store_id,
                            horizon,
                            outcome.get("reason", "Forecast is ineligible."),
                        )
                    elif inserted:
                        summary["generated"] += 1
                    else:
                        summary["existing"] += 1
                    cursor.execute(f"RELEASE SAVEPOINT {savepoint}")
                cursor.execute(f"RELEASE SAVEPOINT {pair_savepoint}")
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
    def _rollback_to_savepoint(cursor, savepoint):
        cursor.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
        cursor.execute(f"RELEASE SAVEPOINT {savepoint}")

    @staticmethod
    def _record_generation_failure(summary, product_id, store_id, horizon, error):
        failure = {
            "product_id": product_id,
            "store_id": store_id,
            "horizon_days": horizon,
            "error_type": type(error).__name__,
        }
        error_code = getattr(error, "errno", None)
        if isinstance(error_code, int) and not isinstance(error_code, bool):
            failure["error_code"] = error_code
        summary["errors"] += 1
        summary["failures"].append(failure)
        logger.error(
            "Forecast failed product_id=%s store_id=%s horizon_days=%s "
            "error_type=%s error_code=%s",
            product_id,
            store_id,
            horizon,
            failure["error_type"],
            failure.get("error_code"),
        )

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
        if not _forecast_values_fit_decimal_10_2(forecast):
            raise ValueError(_FORECAST_VALUE_REJECTION_REASON)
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
        horizon_placeholders = ", ".join(["%s"] * len(HORIZONS))
        cursor.execute(
            f"""SELECT store_id, horizon_days, forecast_origin_date, predicted_price,
                      prediction_date, lower_bound, upper_bound,
                      prediction_interval_level, model_name, training_observation_count,
                      backtest_mae, baseline_model_name, baseline_mae,
                      backtest_origin_count, created_at
               FROM price_predictions
               WHERE product_id = %s AND store_id IN ({store_placeholders})
                 AND horizon_days IN ({horizon_placeholders}) AND forecast_origin_date IS NOT NULL
               ORDER BY forecast_origin_date DESC, created_at DESC""",
            (product_id, *stores, *HORIZONS),
        )
        saved = {}
        for row in cursor.fetchall() or []:
            key = (row["store_id"], int(row["horizon_days"]))
            saved.setdefault(key, row)

        for store_id in stores:
            rows = PriceForecastService._load_observations(cursor, product_id, store_id)
            cleaned, _ = _clean_automatic_observations(rows)
            latest_date = cleaned[-1]["date"] if cleaned else None
            identities = {(item["product_id"], item["store_id"]) for item in cleaned}
            identity_error = (
                "History contains more than one product or retailer; separate series are required."
                if len(identities) > 1
                else None
            )
            for horizon in HORIZONS:
                reason = identity_error or _eligibility_reason(
                    cleaned, 0, horizon, as_of
                )
                row = saved.get((store_id, horizon))
                if reason:
                    panel[store_id][horizon] = {"available": False, "reason": reason}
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
    """Evaluate historical eligibility without fitting a candidate model."""
    return _forecast_series(
        rows,
        horizon_days,
        as_of=as_of,
        evaluate_random_forest=False,
    )


def _forecast_series_for_generation(rows, horizon_days, as_of=None):
    """Generate scheduled forecasts, including eligible candidate models."""
    return _forecast_series(
        rows,
        horizon_days,
        as_of=as_of,
        evaluate_random_forest=True,
    )


def _forecast_series(rows, horizon_days, as_of=None, *, evaluate_random_forest):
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
    errors = backtest.get("errors") if isinstance(backtest, dict) else None
    if not isinstance(errors, (list, tuple)):
        return _ineligible(_FORECAST_VALUE_REJECTION_REASON, observations, rejected)
    if len(errors) < MIN_BACKTEST_ORIGINS:
        return _ineligible("Not enough chronological backtesting results for a reliable range.", observations, rejected)

    model_mae = _finite_decimal(backtest.get("model_mae"))
    baseline_values = backtest.get("baseline_mae")
    if not isinstance(baseline_values, dict) or not baseline_values:
        return _ineligible(_FORECAST_VALUE_REJECTION_REASON, observations, rejected)
    baseline_maes = {
        name: _finite_decimal(value)
        for name, value in baseline_values.items()
    }
    errors = [_finite_decimal(error) for error in errors]
    if (
        model_mae is None
        or model_mae < 0
        or model_mae > _MAX_DECIMAL_10_2
        or any(
            value is None or value < 0 or value > _MAX_DECIMAL_10_2
            for value in baseline_maes.values()
        )
        or any(
            error is None or abs(error) > _MAX_DECIMAL_10_2
            for error in errors
        )
    ):
        return _ineligible(_FORECAST_VALUE_REJECTION_REASON, observations, rejected)

    baseline_name = min(baseline_maes, key=baseline_maes.get)
    baseline_mae = baseline_maes[baseline_name]
    if baseline_mae <= 0:
        return _ineligible("Exponential smoothing did not outperform the baseline by at least 5% in backtesting.", observations, rejected)

    smoothing_is_eligible = (
        model_mae <= baseline_mae * (Decimal("1") - MIN_RELATIVE_IMPROVEMENT)
    )

    latest = observations[-1]
    ses_metrics = backtest.get("model_metrics") if isinstance(backtest, dict) else None
    ses_baseline_metrics = (
        backtest.get("baseline_metrics", {}).get(baseline_name)
        if isinstance(backtest, dict) and isinstance(backtest.get("baseline_metrics"), dict)
        else None
    )
    selected = {
        "predicted_price": simple_exponential_smoothing(
            [item["price"] for item in observations], MODEL_ALPHA
        ).quantize(_CENT, rounding=ROUND_HALF_UP),
        "errors": errors,
        "model_name": f"simple_exponential_smoothing_alpha_{MODEL_ALPHA}",
        "model_mae": model_mae,
        "model_rmse": ses_metrics.get("rmse") if isinstance(ses_metrics, dict) else None,
        "model_mape_pct": ses_metrics.get("mape_pct") if isinstance(ses_metrics, dict) else None,
        "baseline_name": baseline_name,
        "baseline_mae": baseline_mae,
        "baseline_rmse": ses_baseline_metrics.get("rmse") if isinstance(ses_baseline_metrics, dict) else None,
        "baseline_mape_pct": ses_baseline_metrics.get("mape_pct") if isinstance(ses_baseline_metrics, dict) else None,
        "origin_count": len(errors),
    }

    candidate_error = None
    candidate = None
    arima_eval = None
    eligible_candidates = []
    best_baseline_name = None
    selected_candidate_name = None
    if evaluate_random_forest:
        candidate = _evaluate_candidate_models(observations, horizon_days)
        if candidate is not None:
            baseline_names = (
                "last_observed_price",
                "moving_average_7_observations",
            )
            best_baseline_name = min(
                baseline_names,
                key=lambda name: candidate["models"][name]["metrics"]["mae"],
            )
            if _xgboost_beats_references(candidate):
                eligible_candidates.append(
                    ("xgboost", xgboost, xgboost.XGBoostIneligibleError, candidate, best_baseline_name)
                )
            if _random_forest_beats_references(candidate):
                eligible_candidates.append(
                    (
                        "random_forest",
                        random_forest,
                        random_forest.RandomForestIneligibleError,
                        candidate,
                        best_baseline_name,
                    )
                )

        arima_eval = _evaluate_arima_candidate(observations, horizon_days)
        if _arima_beats_references(arima_eval, candidate):
            arima_baseline = min(
                ("last_observed_price", "moving_average_7_observations"),
                key=lambda name: arima_eval["models"][name]["metrics"]["mae"],
            )
            eligible_candidates.append(
                ("arima", arima, arima.ARIMAIneligibleError, arima_eval, arima_baseline)
            )
            eligible_candidates.sort(
                key=lambda item: _finite_decimal(
                    item[3]["models"][item[0]]["metrics"]["mae"]
                ) or Decimal("Infinity")
            )

        for model_name, predictor, ineligible_error, eval_source, eval_baseline in eligible_candidates:
            try:
                predicted_price = predictor.predict_price(
                    observations, horizon_days
                )
            except ineligible_error as error:
                candidate_error = (
                    f"{model_name.replace('_', ' ').title()} is ineligible "
                    f"({error})"
                )
                logger.info(
                    "Forecast candidate skipped model=%s horizon=%s: %s",
                    model_name,
                    horizon_days,
                    error,
                )
                continue

            selected = _selected_candidate_forecast(
                eval_source,
                model_name,
                predicted_price,
                horizon_days,
                eval_baseline,
            )
            selected_candidate_name = model_name
            break

    if selected["model_name"].startswith("simple_exponential_smoothing") and not smoothing_is_eligible:
        reason = "Exponential smoothing did not outperform the baseline by at least 5% in backtesting."
        if candidate_error:
            reason = f"{candidate_error}; {reason[0].lower() + reason[1:]}"
        return _ineligible(reason, observations, rejected)

    forecast = _build_forecast_payload(
        horizon_days,
        latest,
        len(observations),
        selected,
    )
    if not _forecast_values_fit_decimal_10_2(forecast):
        if (
            selected_candidate_name == "xgboost"
            and candidate is not None
            and _random_forest_beats_references(candidate)
        ):
            try:
                predicted_price = random_forest.predict_price(
                    observations, horizon_days
                )
            except random_forest.RandomForestIneligibleError as error:
                candidate_error = f"Random Forest is ineligible ({error})"
                logger.info(
                    "Forecast candidate skipped model=random_forest horizon=%s: %s",
                    horizon_days,
                    error,
                )
            else:
                selected = _selected_candidate_forecast(
                    candidate,
                    "random_forest",
                    predicted_price,
                    horizon_days,
                    best_baseline_name,
                )
                selected_candidate_name = "random_forest"
                forecast = _build_forecast_payload(
                    horizon_days,
                    latest,
                    len(observations),
                    selected,
                )
        if (
            selected_candidate_name in {"xgboost", "random_forest", "arima"}
            and smoothing_is_eligible
            and not _forecast_values_fit_decimal_10_2(forecast)
        ):
            selected = {
                "predicted_price": simple_exponential_smoothing(
                    [item["price"] for item in observations], MODEL_ALPHA
                ).quantize(_CENT, rounding=ROUND_HALF_UP),
                "errors": errors,
                "model_name": f"simple_exponential_smoothing_alpha_{MODEL_ALPHA}",
                "model_mae": model_mae,
                "baseline_name": baseline_name,
                "baseline_mae": baseline_mae,
                "origin_count": len(errors),
            }
            selected_candidate_name = None
            forecast = _build_forecast_payload(
                horizon_days,
                latest,
                len(observations),
                selected,
            )
        if not _forecast_values_fit_decimal_10_2(forecast):
            return _ineligible(_FORECAST_VALUE_REJECTION_REASON, observations, rejected)

    return {
        "eligible": True,
        "reason": None,
        "observation_count": len(observations),
        "rejected_count": rejected,
        "forecast": forecast,
    }


def _selected_candidate_forecast(
    evaluation, model_name, predicted_price, horizon_days, baseline_name
):
    model = evaluation["models"][model_name]
    baseline = evaluation["models"][baseline_name]
    return {
        "predicted_price": predicted_price,
        "errors": [
            prediction["actual_price"] - prediction["predicted_price"]
            for prediction in model["predictions"]
        ],
        "model_name": f"{model_name}_direct_{horizon_days}d",
        "model_mae": model["metrics"]["mae"],
        "model_rmse": model["metrics"].get("rmse"),
        "model_mape_pct": model["metrics"].get("mape_pct"),
        "baseline_name": baseline_name,
        "baseline_mae": baseline["metrics"]["mae"],
        "baseline_rmse": baseline["metrics"].get("rmse"),
        "baseline_mape_pct": baseline["metrics"].get("mape_pct"),
        "origin_count": len(evaluation["origins"]),
    }


def _evaluate_arima_candidate(observations, horizon_days):
    min_training_observations = max(
        MIN_TRAINING[horizon_days],
        arima.minimum_training_observations(horizon_days),
    )
    origins = _build_chronological_origins(
        observations,
        horizon_days,
        min_training_observations=min_training_observations,
    )
    if len(origins) < MIN_BACKTEST_ORIGINS:
        return None
    predictors = {
        "simple_exponential_smoothing": lambda training, horizon: (
            simple_exponential_smoothing(
                [item["price"] for item in training], MODEL_ALPHA
            )
        ),
        "last_observed_price": lambda training, horizon: last_observed_baseline(
            [item["price"] for item in training]
        ),
        "moving_average_7_observations": lambda training, horizon: (
            moving_average_baseline([item["price"] for item in training])
        ),
        "arima": arima.predict_price,
    }
    evaluation = _evaluate_chronological_models(
        observations,
        horizon_days,
        predictors,
        min_training_observations=min_training_observations,
        ineligible_errors=(arima.ARIMAIneligibleError,),
    )
    return evaluation if len(evaluation["origins"]) >= MIN_BACKTEST_ORIGINS else None


def _arima_beats_references(arima_evaluation, candidate_evaluation=None):
    if not isinstance(arima_evaluation, dict):
        return False
    models = arima_evaluation.get("models") or {}
    if "arima" not in models:
        return False
    arima_mae = _finite_decimal(models["arima"]["metrics"].get("mae"))
    references = [
        _finite_decimal(models[name]["metrics"].get("mae"))
        for name in (
            "simple_exponential_smoothing",
            "last_observed_price",
            "moving_average_7_observations",
        )
    ]
    if isinstance(candidate_evaluation, dict):
        cand_models = candidate_evaluation.get("models") or {}
        for name in ("random_forest", "xgboost"):
            if name in cand_models:
                val = _finite_decimal(cand_models[name]["metrics"].get("mae"))
                if val is not None and val > 0:
                    references.append(val)
    if (
        arima_mae is None
        or arima_mae < 0
        or any(value is None or value <= 0 for value in references)
    ):
        return False
    required_mae = Decimal("1") - MIN_RELATIVE_IMPROVEMENT
    return all(arima_mae <= value * required_mae for value in references)


def _evaluate_candidate_models(observations, horizon_days):
    min_training_observations = max(
        MIN_TRAINING[horizon_days],
        random_forest.minimum_training_observations(horizon_days),
        xgboost.minimum_training_observations(horizon_days),
    )
    origins = _build_chronological_origins(
        observations,
        horizon_days,
        min_training_observations=min_training_observations,
    )
    if len(origins) < MIN_BACKTEST_ORIGINS:
        return None

    predictors = {
        "simple_exponential_smoothing": lambda training, horizon: (
            simple_exponential_smoothing(
                [item["price"] for item in training], MODEL_ALPHA
            )
        ),
        "last_observed_price": lambda training, horizon: last_observed_baseline(
            [item["price"] for item in training]
        ),
        "moving_average_7_observations": lambda training, horizon: (
            moving_average_baseline([item["price"] for item in training])
        ),
        "random_forest": random_forest.predict_price,
        "xgboost": xgboost.predict_price,
    }
    evaluation = _evaluate_chronological_models(
        observations,
        horizon_days,
        predictors,
        min_training_observations=min_training_observations,
        ineligible_errors=(
            random_forest.RandomForestIneligibleError,
            xgboost.XGBoostIneligibleError,
        ),
    )
    return evaluation if len(evaluation["origins"]) >= MIN_BACKTEST_ORIGINS else None


def _xgboost_beats_references(evaluation):
    models = evaluation["models"]
    xgboost_mae = _finite_decimal(models["xgboost"]["metrics"]["mae"])
    references = [
        _finite_decimal(models[name]["metrics"]["mae"])
        for name in (
            "random_forest",
            "simple_exponential_smoothing",
            "last_observed_price",
            "moving_average_7_observations",
        )
    ]
    if (
        xgboost_mae is None
        or xgboost_mae < 0
        or any(value is None or value <= 0 for value in references)
    ):
        return False
    required_mae = Decimal("1") - MIN_RELATIVE_IMPROVEMENT
    return all(xgboost_mae <= value * required_mae for value in references)


def _random_forest_beats_references(evaluation):
    models = evaluation["models"]
    random_forest_mae = _finite_decimal(models["random_forest"]["metrics"]["mae"])
    smoothing_mae = _finite_decimal(
        models["simple_exponential_smoothing"]["metrics"]["mae"]
    )
    baseline_maes = [
        _finite_decimal(models[name]["metrics"]["mae"])
        for name in (
            "last_observed_price",
            "moving_average_7_observations",
        )
    ]
    if (
        random_forest_mae is None
        or smoothing_mae is None
        or random_forest_mae < 0
        or smoothing_mae <= 0
        or any(value is None or value <= 0 for value in baseline_maes)
    ):
        return False
    best_baseline_mae = min(baseline_maes)
    required_improvement = Decimal("1") - MIN_RELATIVE_IMPROVEMENT
    return (
        random_forest_mae <= smoothing_mae * required_improvement
        and random_forest_mae <= best_baseline_mae * required_improvement
    )


def _build_forecast_payload(horizon_days, latest, observation_count, selected):
    predicted = selected["predicted_price"]
    errors = selected["errors"]
    low_error = _quantile(errors, Decimal("0.10"))
    high_error = _quantile(errors, Decimal("0.90"))
    model_rmse = _finite_decimal(selected.get("model_rmse"))
    model_mape = _finite_decimal(selected.get("model_mape_pct"))
    baseline_rmse = _finite_decimal(selected.get("baseline_rmse"))
    baseline_mape = _finite_decimal(selected.get("baseline_mape_pct"))
    return {
        "horizon_days": horizon_days,
        "origin_date": latest["date"],
        "prediction_date": latest["date"] + timedelta(days=horizon_days),
        "predicted_price": predicted,
        "lower_bound": (predicted + low_error).quantize(
            _CENT, rounding=ROUND_HALF_UP
        ),
        "upper_bound": (predicted + high_error).quantize(
            _CENT, rounding=ROUND_HALF_UP
        ),
        "interval_level": INTERVAL_LEVEL,
        "model_name": selected["model_name"],
        "training_observation_count": observation_count,
        "backtest_mae": selected["model_mae"].quantize(
            _CENT, rounding=ROUND_HALF_UP
        ),
        "backtest_rmse": model_rmse.quantize(_CENT, rounding=ROUND_HALF_UP) if model_rmse is not None else None,
        "backtest_mape_pct": model_mape.quantize(_CENT, rounding=ROUND_HALF_UP) if model_mape is not None else None,
        "baseline_model_name": selected["baseline_name"],
        "baseline_mae": selected["baseline_mae"].quantize(
            _CENT, rounding=ROUND_HALF_UP
        ),
        "baseline_rmse": baseline_rmse.quantize(_CENT, rounding=ROUND_HALF_UP) if baseline_rmse is not None else None,
        "baseline_mape_pct": baseline_mape.quantize(_CENT, rounding=ROUND_HALF_UP) if baseline_mape is not None else None,
        "backtest_origin_count": selected["origin_count"],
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


def _build_chronological_origins(
    observations,
    horizon_days,
    *,
    min_training_observations,
    max_origins=12,
):
    """Build ordered, leakage-free backtest folds using the current origin rules."""
    if horizon_days not in HORIZONS:
        raise ValueError("horizon_days must be 7, 15, or 30")
    if (
        isinstance(min_training_observations, bool)
        or not isinstance(min_training_observations, int)
        or min_training_observations < 1
    ):
        raise ValueError("min_training_observations must be a positive integer")
    if isinstance(max_origins, bool) or not isinstance(max_origins, int) or max_origins < 1:
        raise ValueError("max_origins must be a positive integer")

    possible = []
    origin_step_days = max(1, horizon_days // 4)
    for index in range(min_training_observations - 1, len(observations) - 1):
        origin = observations[index]
        target_date = origin["date"] + timedelta(days=horizon_days)
        if (origin["date"] - observations[0]["date"]).days % origin_step_days:
            continue

        future = observations[index + 1:]
        if not future:
            continue
        actual = min(future, key=lambda item: abs((item["date"] - target_date).days))
        if abs((actual["date"] - target_date).days) > 1:
            continue
        if (actual["date"] - origin["date"]).days < horizon_days - 1:
            continue

        possible.append({
            "origin_date": origin["date"],
            "target_date": target_date,
            "actual_date": actual["date"],
            "actual_price": actual["price"],
            "training_observations": tuple(observations[:index + 1]),
        })

    return possible[-max_origins:]


def _calculate_error_metrics(actual_prices, predicted_prices):
    """Calculate MAE, RMSE, and MAPE for aligned actual/predicted values."""
    try:
        actual_values = tuple(actual_prices)
        predicted_values = tuple(predicted_prices)
    except TypeError as error:
        raise TypeError("actual_prices and predicted_prices must be iterable") from error
    if len(actual_values) != len(predicted_values):
        raise ValueError("actual_prices and predicted_prices must have equal lengths")

    errors = []
    percentage_errors = []
    excluded_actual_count = 0
    for actual_value, predicted_value in zip(actual_values, predicted_values):
        prediction = _finite_decimal(predicted_value)
        if prediction is None or prediction <= 0:
            raise ValueError("Predicted prices must be finite positive numbers")

        actual = _finite_decimal(actual_value)
        if actual is None or actual <= 0:
            excluded_actual_count += 1
            continue

        error = prediction - actual
        errors.append(error)
        percentage_errors.append(abs(error) / actual * Decimal("100"))

    sample_count = len(errors)
    if not sample_count:
        return {
            "mae": None,
            "rmse": None,
            "mape_pct": None,
            "sample_count": 0,
            "excluded_actual_count": excluded_actual_count,
        }

    count = Decimal(sample_count)
    return {
        "mae": sum((abs(error) for error in errors), Decimal("0")) / count,
        "rmse": (sum((error * error for error in errors), Decimal("0")) / count).sqrt(),
        "mape_pct": sum(percentage_errors, Decimal("0")) / count,
        "sample_count": sample_count,
        "excluded_actual_count": excluded_actual_count,
    }


def _evaluate_chronological_models(
    observations,
    horizon_days,
    predictors,
    *,
    min_training_observations,
    max_origins=12,
    ineligible_errors=(),
):
    """Evaluate predictors on the same chronological folds for one horizon."""
    if not isinstance(predictors, dict):
        raise TypeError("predictors must be a mapping of model names to callables")

    origins = _build_chronological_origins(
        observations,
        horizon_days,
        min_training_observations=min_training_observations,
        max_origins=max_origins,
    )
    origin_results = [
        {
            "origin_date": origin["origin_date"],
            "target_date": origin["target_date"],
            "actual_date": origin["actual_date"],
        }
        for origin in origins
    ]
    model_results = {}
    for name, predictor in predictors.items():
        if not callable(predictor):
            raise TypeError(f"Predictor {name!r} must be callable")

        predictions = []
        actual_prices = []
        predicted_prices = []
        try:
            for origin in origins:
                predicted_price = predictor(
                    origin["training_observations"], horizon_days
                )
                actual_prices.append(origin["actual_price"])
                predicted_prices.append(predicted_price)
                predictions.append({
                    "origin_date": origin["origin_date"],
                    "target_date": origin["target_date"],
                    "actual_price": origin["actual_price"],
                    "predicted_price": predicted_price,
                })
        except ineligible_errors as error:
            model_results[name] = {
                "predictions": [],
                "metrics": _calculate_error_metrics([], []),
                "ineligible_reason": str(error),
            }
            continue

        model_results[name] = {
            "predictions": predictions,
            "metrics": _calculate_error_metrics(actual_prices, predicted_prices),
        }

    return {
        "horizon_days": horizon_days,
        "origins": origin_results,
        "models": model_results,
    }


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
    possible = []
    origins = _build_chronological_origins(
        observations,
        horizon,
        min_training_observations=MIN_TRAINING[horizon],
    )
    for origin in origins:
        train = [item["price"] for item in origin["training_observations"]]
        actual_price = origin["actual_price"]
        model_prediction = simple_exponential_smoothing(train, MODEL_ALPHA)
        last_prediction = last_observed_baseline(train)
        moving_prediction = moving_average_baseline(train)
        possible.append({
            "actual_price": actual_price,
            "model_prediction": model_prediction,
            "last_prediction": last_prediction,
            "moving_prediction": moving_prediction,
            "model_error": abs(actual_price - model_prediction),
            "last_error": abs(actual_price - last_prediction),
            "moving_error": abs(actual_price - moving_prediction),
            "signed_error": actual_price - model_prediction,
        })
    if not possible:
        return {
            "errors": [],
            "model_mae": Decimal("Infinity"),
            "baseline_mae": {},
            "model_metrics": _calculate_error_metrics([], []),
            "baseline_metrics": {},
        }
    count = Decimal(len(possible))
    model_mae = sum((item["model_error"] for item in possible), Decimal("0")) / count
    baseline_mae = {
        "last_observed_price": sum((item["last_error"] for item in possible), Decimal("0")) / count,
        "moving_average_7_observations": sum((item["moving_error"] for item in possible), Decimal("0")) / count,
    }
    actual_prices = [item["actual_price"] for item in possible]
    return {
        "errors": [item["signed_error"] for item in possible],
        "model_mae": model_mae,
        "baseline_mae": baseline_mae,
        "model_metrics": _calculate_error_metrics(
            actual_prices, [item["model_prediction"] for item in possible]
        ),
        "baseline_metrics": {
            "last_observed_price": _calculate_error_metrics(
                actual_prices, [item["last_prediction"] for item in possible]
            ),
            "moving_average_7_observations": _calculate_error_metrics(
                actual_prices, [item["moving_prediction"] for item in possible]
            ),
        },
    }


def _ineligible(reason, observations, rejected):
    return {"eligible": False, "reason": reason, "forecast": None,
            "observation_count": len(observations), "rejected_count": rejected}


def _finite_decimal(value):
    try:
        number = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError, OverflowError):
        return None
    return number if number.is_finite() else None


def _forecast_values_fit_decimal_10_2(forecast):
    values = {}
    for field in _DECIMAL_10_2_FORECAST_FIELDS:
        value = _finite_decimal(forecast.get(field))
        if value is None or abs(value) > _MAX_DECIMAL_10_2:
            return False
        try:
            if value.quantize(_CENT) != value:
                return False
        except InvalidOperation:
            return False
        values[field] = value

    return (
        values["predicted_price"] > 0
        and values["lower_bound"] > 0
        and values["lower_bound"] <= values["upper_bound"]
        and values["backtest_mae"] >= 0
        and values["baseline_mae"] >= 0
    )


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
