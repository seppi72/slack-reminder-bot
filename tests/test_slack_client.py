"""Tests for the Slack Web API client configuration (retries on rate limits).

Run from the repo root:

    python -m unittest tests/test_slack_client.py -v
"""

import os
import sys
import unittest

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
if TESTS_DIR not in sys.path:
    sys.path.insert(0, TESTS_DIR)

from support import load_main  # noqa: E402

main = load_main()

from slack_sdk import WebClient  # noqa: E402
from slack_sdk.http_retry.builtin_handlers import (  # noqa: E402
    ConnectionErrorRetryHandler,
    RateLimitErrorRetryHandler,
)


class ConfigureClientTests(unittest.TestCase):
    def test_adds_a_rate_limit_retry_and_keeps_the_connection_retry(self):
        client = WebClient(token="xoxb-not-real")

        main.configure_client(client)

        rate_limit = [h for h in client.retry_handlers if isinstance(h, RateLimitErrorRetryHandler)]
        self.assertEqual(len(rate_limit), 1)
        self.assertEqual(rate_limit[0].max_retry_count, main.RATE_LIMIT_MAX_RETRIES)
        self.assertTrue(
            any(isinstance(h, ConnectionErrorRetryHandler) for h in client.retry_handlers)
        )

    def test_is_idempotent(self):
        client = WebClient(token="xoxb-not-real")

        main.configure_client(client)
        main.configure_client(client)

        self.assertEqual(
            sum(isinstance(h, RateLimitErrorRetryHandler) for h in client.retry_handlers), 1
        )


if __name__ == "__main__":
    unittest.main()
