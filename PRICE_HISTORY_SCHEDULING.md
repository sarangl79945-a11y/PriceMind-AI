# Daily price collection and forecasts

Price history collection and forecast generation run as standalone commands.
Neither task starts inside Flask or Gunicorn. Forecast generation runs only
after the daily collector exits successfully.

## Database setup

Before deploying Stage 4 code, review and apply
`migrations/005_extend_price_predictions.sql` once to the target MySQL database.
It adds nullable retailer, horizon, interval, origin, and backtesting fields to
`price_predictions`, plus a retailer foreign key and a retry-protection unique
key. Existing product-level predictions are preserved and are not displayed as
retailer-specific forecasts. The application and commands never apply the
migration automatically. Do not run the forecast command before applying it.

## Running commands manually

Configure the existing database and DataBlue environment variables, then run
the complete daily pipeline:

```powershell
python run_daily_price_pipeline.py
```

The pipeline first runs `collect_price_history.py`, including its configured
bounded retries. If collection fails, it does not start forecast generation.
To run only forecasting after the migration is applied:

```powershell
python generate_price_predictions.py
```

The generation command reports pairs and skipped forecasts in its log. It
stores only forecasts that pass data eligibility and chronological backtesting.
Repeated runs for the same product, retailer, horizon, and observation-origin
date do not overwrite existing predictions or create duplicates.

## Windows Task Scheduler

Set `DATABLUE_API_KEY` and the database variables in `.env`, then register the
daily task from the project directory:

```powershell
.\schedule_price_history.ps1
```

The default start time is 02:15 in Windows local time. To choose another time:

```powershell
.\schedule_price_history.ps1 -Time '03:30'
```

The task uses `venv\Scripts\python.exe`, starts in the project directory,
starts missed runs when Windows becomes available, and ignores overlapping
instances. The task now invokes `run_daily_price_pipeline.py`. Set
`PRICE_COLLECTION_TIMEZONE` if the stable daily collection key should use a
timezone other than UTC.

## Render production Cron

`render.yaml` keeps one daily Cron service and changes its command to
`python run_daily_price_pipeline.py`. It remains separate from the Gunicorn web
service and uses UTC. Configure the existing DB and DataBlue variables on the
Cron service. The collection run key and automatic-observation uniqueness
continue to protect retries; prediction uniqueness separately protects forecast
retries.

## Forecast method and safeguards

Forecasts are calculated separately for each saved product and retailer using
only valid `automatic` history rows linked to a completed or partial collection
run. Manual and legacy history remains visible on the product page but does not
count toward forecast eligibility. The forecasts are estimates, not guaranteed
prices, and DataBlue results are not described as officially retailer-verified.

The service evaluates last-observed and trailing seven-observation moving
average baselines against simple exponential smoothing. It uses expanding,
chronological rolling-origin backtests. The smoothing model must beat the best
baseline MAE by at least 5% and have at least five valid backtest origins. An
80% prediction range is calibrated from the resulting signed backtest errors.
No future values are used to fit any backtest origin, and missing dates are
never filled or interpolated.

Initial eligibility requirements:

- **7-day estimate:** at least 30 valid automatic observations in about 35 days,
  at least 80% daily coverage, no gap longer than three days, and a recent
  observation.
- **30-day estimate:** at least 90 valid automatic observations in about 105
  days, the same coverage, gap, freshness, and backtest checks. At least 120
  observations are preferred for stronger evidence.

A forecast is unavailable when history is too short, stale, irregular, missing
valid collection metadata, or fails the backtest. The product page explains the
current reason or reports that a scheduled forecast refresh is pending. Even
when a range is shown, it is a historical error-based estimate and cannot
guarantee a future retailer price.
