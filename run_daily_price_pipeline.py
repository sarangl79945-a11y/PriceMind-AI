"""Run daily collection and then forecast generation in a single process."""

import logging
import sys

from collect_price_history import main as collect_main
from generate_price_predictions import main as forecast_main


def main(collect_command=collect_main, forecast_command=forecast_main):
    """Generate forecasts only after successful price collection."""
    logging.basicConfig(
        level="INFO", format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    logger = logging.getLogger("daily_price_pipeline")
    collection_exit = collect_command([])
    if collection_exit != 0:
        logger.error("Price collection failed; forecast generation was not started")
        return collection_exit or 1
    forecast_exit = forecast_command([])
    if forecast_exit != 0:
        logger.error("Forecast generation reported errors; see forecast logs")
    return forecast_exit


if __name__ == "__main__":
    sys.exit(main())
