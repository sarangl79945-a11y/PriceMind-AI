"""Standalone entry point for one daily price history collection run.

Examples:
    python collect_price_history.py
    python collect_price_history.py --run-key 2026-12-07
"""

import argparse
import logging
import os
import sys
import time
from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import load_dotenv

from services.price_history_collector import PriceHistoryCollector


def _default_run_key():
    timezone_name = os.getenv("PRICE_COLLECTION_TIMEZONE", "UTC")
    try:
        collection_timezone = ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError as error:
        raise ValueError(f"Unknown PRICE_COLLECTION_TIMEZONE: {timezone_name}") from error
    return datetime.now(collection_timezone).date().isoformat()


def _retry_count():
    raw = os.getenv("PRICE_COLLECTION_RETRIES", "2")
    try:
        count = int(raw)
    except ValueError as error:
        raise ValueError("PRICE_COLLECTION_RETRIES must be an integer") from error
    if count < 0 or count > 10:
        raise ValueError("PRICE_COLLECTION_RETRIES must be between 0 and 10")
    return count


def main(argv=None, collector_factory=PriceHistoryCollector, sleep=time.sleep):
    load_dotenv()
    parser = argparse.ArgumentParser(description="Collect daily product price history from DataBlue.")
    parser.add_argument("--run-key", help="Stable collection window key; defaults to the configured local date.")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    logger = logging.getLogger("price_history_collection")
    try:
        run_key = args.run_key or os.getenv("PRICE_COLLECTION_RUN_KEY") or _default_run_key()
        retries = _retry_count()
    except ValueError as error:
        parser.error(str(error))

    for attempt in range(retries + 1):
        try:
            summary = collector_factory().collect(run_key)
            if summary.get("errors", 0):
                raise RuntimeError(
                    f"{summary['errors']} provider or product collection error(s)"
                )
            logger.info("Collection finished run_key=%s summary=%s", run_key, summary)
            return 0
        except Exception:
            logger.exception(
                "Collection attempt %s/%s failed for run_key=%s",
                attempt + 1, retries + 1, run_key,
            )
            if attempt >= retries:
                return 1
            sleep(min(2 ** attempt, 30))
    return 1


if __name__ == "__main__":
    sys.exit(main())
