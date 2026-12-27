"""Tests for forecast generation and sequential daily scheduling commands."""

import unittest
from unittest.mock import MagicMock

from generate_price_predictions import main as generate_main
from run_daily_price_pipeline import main as pipeline_main


class ForecastCommandTests(unittest.TestCase):
    def test_generation_command_reports_success_and_handles_database_failure(self):
        service = MagicMock()
        service.generate.return_value = {"pairs": 3, "generated": 2, "existing": 0, "skipped": 4, "errors": 0}
        self.assertEqual(generate_main([], service_factory=lambda: service), 0)
        service.generate.assert_called_once_with()

        partially_successful = MagicMock()
        partially_successful.generate.return_value = {
            "pairs": 3,
            "generated": 2,
            "existing": 0,
            "skipped": 4,
            "errors": 1,
            "failures": [{
                "product_id": 4,
                "store_id": 8,
                "horizon_days": 7,
                "error_type": "RuntimeError",
            }],
        }
        with self.assertLogs("price_forecast_generation", level="ERROR"):
            self.assertEqual(
                generate_main([], service_factory=lambda: partially_successful), 1
            )

        failed = MagicMock()
        failed.generate.side_effect = RuntimeError("database unavailable")
        self.assertEqual(generate_main([], service_factory=lambda: failed), 1)

    def test_pipeline_runs_forecasts_only_after_successful_collection(self):
        collect = MagicMock(return_value=0)
        generate = MagicMock(return_value=0)
        self.assertEqual(pipeline_main(collect, generate), 0)
        collect.assert_called_once_with([])
        generate.assert_called_once_with([])

        collect = MagicMock(return_value=1)
        generate = MagicMock(return_value=0)
        self.assertEqual(pipeline_main(collect, generate), 1)
        generate.assert_not_called()

        collect = MagicMock(return_value=0)
        generate = MagicMock(return_value=1)
        with self.assertLogs("daily_price_pipeline", level="ERROR"):
            self.assertEqual(pipeline_main(collect, generate), 1)
        generate.assert_called_once_with([])


if __name__ == "__main__":
    unittest.main()
