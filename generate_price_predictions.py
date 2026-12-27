"""Standalone daily forecast generation command.

Run only after the additive prediction-table migration has been applied.
The command never runs a migration or creates forecasts for ineligible data.
"""

import logging
import os
import sys

from dotenv import load_dotenv

from services.price_forecast_service import PriceForecastService


def main(argv=None, service_factory=PriceForecastService):
    """Run eligible 7-day and 30-day forecasts and report skipped pairs."""
    if argv not in (None, []):
        raise ValueError("This command does not accept positional arguments")
    load_dotenv()
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    logger = logging.getLogger("price_forecast_generation")
    try:
        summary = service_factory().generate()
    except Exception:
        logger.exception("Forecast generation failed; transaction was rolled back")
        return 1
    logger.info(
        "Forecast generation finished pairs=%s generated=%s existing=%s skipped=%s errors=%s",
        summary.get("pairs", 0), summary.get("generated", 0), summary.get("existing", 0),
        summary.get("skipped", 0), summary.get("errors", 0),
    )
    if summary.get("errors", 0):
        logger.error(
            "Forecast batch committed with isolated failures; see pair-specific service logs"
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
