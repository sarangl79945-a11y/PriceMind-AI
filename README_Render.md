# Deploy PriceMind AI to Render

PriceMind AI runs as a Flask web service and a separate daily Cron service.
The web service uses Gunicorn; scheduled work does not run inside Flask.

## Before deployment

1. Connect the repository to Render and use the root `render.yaml` Blueprint.
2. Configure the environment variables listed below in Render.
3. Apply any unapplied database migrations once, in order. The application
   does not apply migrations at startup. Use `python migrate_store_metadata.py`
   for migration 006: it checks existing column definitions and adds only
   missing columns. Do not execute `006_add_store_metadata.sql` directly when
   any store metadata columns may already exist. Apply
   `005_extend_price_predictions.sql` before running the daily pipeline with
   the Stage 4 forecast command.

Do not upload or commit the local `.env` file. It contains private credentials
and is ignored by Git. Use the placeholder names and descriptions in
`.env.example` to configure Render values.

## Web service environment

The web service needs:

- `DB_HOST`, `DB_PORT`, `DB_USER`, `DB_PASSWORD`, and `DB_NAME` for MySQL.
- `SECRET_KEY` set to a long, private random value.
- `GOOGLE_API_KEY` and `GOOGLE_SEARCH_ENGINE_ID` for Google product search.
- `DATABLUE_API_KEY` for the DataBlue provider fallback and price collection.

The Render blueprint marks these as externally configured values. Do not put
their real values in `render.yaml` or source control.

The application will refuse to start if `SECRET_KEY` is missing, blank, or set
to the insecure development value `dev-secret-key-change-me`. Set a private
value in the local `.env` file for development and configure the same variable
in Render's protected environment settings before deploying. Keep its value
private; never paste it into source files, logs, or support messages.

## Daily collection and forecasting

The Cron service runs once daily at 00:05 UTC using
`run_daily_price_pipeline.py`. It first runs `collect_price_history.py`; if
collection fails, it does not start forecast generation. The collector uses
the DataBlue API key and the configured database connection. The forecast
command uses the same database and requires the Stage 4 migration above.

`PRICE_COLLECTION_TIMEZONE` defaults to UTC for stable collection run keys.
`PRICE_COLLECTION_RETRIES` controls the bounded collection retries. The web
service remains separate and starts with `gunicorn app:app` as specified by
`Procfile` and `render.yaml`.

## Local Windows scheduling

With the project virtual environment and local `.env` configured, register the
same daily pipeline with Windows Task Scheduler:

```powershell
.\schedule_price_history.ps1
```

The default is 02:15 in the Windows machine's local time. The task ignores
overlapping executions and starts missed runs when Windows becomes available.

## Search and data notes

Product discovery tries Google Search first and falls back to DataBlue when
Google has no usable results. Automatic price collection uses DataBlue results
only when product identity, retailer and price checks pass. Insufficient
history or unsuccessful backtesting leaves forecasts unavailable; displayed
forecasts are estimates, not guaranteed future prices.

Saved product pages also show a separate 7-day and 30-day market-direction
outlook when fresh, exact-product price movements or sufficient historical
labels support one. It reports probabilities and evidence confidence, not an
exact price, and does not replace saved forecast graphs or train models during
page requests. Temporary listings and products without usable evidence show
why no probability can be estimated. The outlook does not use unverified
discount claims or external market news.

Telegram LootScanner offers are read from saved database records by the web
application. Telegram ingestion is a separate operation and requires its own
Telegram credentials when run; those credentials should not be added to the
public Render blueprint unless a dedicated ingestion job is configured.
