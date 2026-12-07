import unittest
from unittest.mock import Mock

from collect_price_history import main


class CollectionCommandTests(unittest.TestCase):
    def test_retries_failed_attempt_with_same_daily_run_key(self):
        collector = Mock()
        collector.collect.side_effect = [RuntimeError("temporary"), {"collected": 1}]
        factory = Mock(return_value=collector)
        sleep = Mock()
        result = main(
            ["--run-key", "2026-12-07"],
            collector_factory=factory,
            sleep=sleep,
        )
        self.assertEqual(result, 0)
        self.assertEqual(
            [call.args[0] for call in collector.collect.call_args_list],
            ["2026-12-07", "2026-12-07"],
        )
        sleep.assert_called_once_with(1)

    def test_returns_failure_after_retry_limit(self):
        collector = Mock()
        collector.collect.side_effect = RuntimeError("offline")
        factory = Mock(return_value=collector)
        result = main(
            ["--run-key", "daily"],
            collector_factory=factory,
            sleep=Mock(),
        )
        self.assertEqual(result, 1)
        self.assertEqual(collector.collect.call_count, 3)

    def test_retries_partial_provider_failure(self):
        collector = Mock()
        collector.collect.side_effect = [
            {"collected": 1, "errors": 1},
            {"collected": 1, "errors": 0},
        ]
        result = main(
            ["--run-key", "2026-12-07"],
            collector_factory=Mock(return_value=collector),
            sleep=Mock(),
        )
        self.assertEqual(result, 0)
        self.assertEqual(collector.collect.call_count, 2)
        self.assertEqual(
            [call.args[0] for call in collector.collect.call_args_list],
            ["2026-12-07", "2026-12-07"],
        )


if __name__ == "__main__":
    unittest.main()
