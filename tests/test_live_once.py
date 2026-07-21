import os
import sys
import unittest
from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from polybot.core import Book, Level, Market, Quote
from polybot.live_once import LiveOnceConfig, LiveOnceRunner, choose_live_quote, matched_size, percentile


class LiveOnceConfigTests(unittest.TestCase):
    def base_env(self):
        return {
            "LIVE_ACK": "I_ACCEPT_REAL_LOSS",
            "PRIVATE_KEY": "0x" + "11" * 32,
            "FUNDER": "0x" + "22" * 20,
            "SIGNATURE_TYPE": "3",
            "MAX_MARKET_NOTIONAL": "5",
            "QUOTE_SIZE": "5",
        }

    def test_requires_exact_live_ack(self):
        env = self.base_env()
        env.pop("LIVE_ACK")
        with patch.dict(os.environ, env, clear=True):
            with self.assertRaisesRegex(RuntimeError, "LIVE_ACK"):
                LiveOnceConfig.from_env()

    def test_rejects_cap_above_five_dollars(self):
        env = self.base_env()
        env["MAX_MARKET_NOTIONAL"] = "5.01"
        with patch.dict(os.environ, env, clear=True):
            with self.assertRaisesRegex(RuntimeError, "5 USDC"):
                LiveOnceConfig.from_env()

    def test_requires_five_share_probe(self):
        env = self.base_env()
        env["QUOTE_SIZE"] = "6"
        with patch.dict(os.environ, env, clear=True):
            with self.assertRaisesRegex(RuntimeError, "exactly 5 shares"):
                LiveOnceConfig.from_env()

    def test_accepts_bounded_type_three_probe(self):
        with patch.dict(os.environ, self.base_env(), clear=True):
            config = LiveOnceConfig.from_env()
        self.assertEqual(config.max_market_notional, D("5"))
        self.assertEqual(config.quote_size, D("5"))
        self.assertEqual(config.signature_type, 3)


class LiveOncePureTests(unittest.TestCase):
    def test_selects_cheapest_valid_post_only_quote(self):
        quotes = [
            Quote("up", "Up", D("0.48"), D("5")),
            Quote("down", "Down", D("0.47"), D("5")),
        ]
        selected = choose_live_quote(quotes, D("5"), D("5"))
        self.assertEqual(selected.token_id, "down")
        self.assertEqual(selected.price * selected.size, D("2.35"))

    def test_rejects_quote_over_cap_or_wrong_size(self):
        with self.assertRaisesRegex(RuntimeError, "eligible"):
            choose_live_quote([Quote("up", "Up", D("0.99"), D("6"))], D("5"), D("5"))

    def test_matched_size_supports_sdk_field_variants(self):
        self.assertEqual(matched_size({"size_matched": "1.25"}), D("1.25"))
        self.assertEqual(matched_size({"sizeMatched": "2"}), D("2"))
        self.assertEqual(matched_size({}), D("0"))

    def test_percentile_is_deterministic(self):
        self.assertEqual(percentile([4.0, 1.0, 3.0, 2.0], 0.5), 2.0)
        self.assertEqual(percentile([4.0, 1.0, 3.0, 2.0], 0.95), 4.0)


class FakeLiveClient:
    def __init__(self, matched="0", cancel_failures=0):
        self.matched = matched
        self.cancel_failures = cancel_failures
        self.post_only = None
        self.cancelled = []
        self.heartbeat_before_post = False
        self.events = []

    def get_tick_size(self, token_id):
        return "0.01"

    def get_neg_risk(self, token_id):
        return False

    def create_and_post_order(self, args, options, order_type, post_only):
        self.heartbeat_before_post = "heartbeat" in self.events
        self.events.append("post")
        self.post_only = post_only
        return {"orderID": "order-1", "status": "live"}

    def post_heartbeat(self, heartbeat_id=""):
        self.events.append("heartbeat")
        return {"heartbeat_id": "heartbeat-1"}

    def get_order(self, order_id):
        return {"id": order_id, "size_matched": self.matched, "status": "LIVE"}

    def cancel_order(self, payload):
        self.cancelled.append(payload.orderID)
        if self.cancel_failures:
            self.cancel_failures -= 1
            raise RuntimeError("transient cancel failure")
        return {"canceled": [payload.orderID]}

    def get_open_orders(self, params, only_first_page=False):
        return []


class LiveOnceRunnerTests(unittest.TestCase):
    def run_review_fixture(self, runner):
        with patch("polybot.live_once.LIVE_PROBE_REVIEW_CLEAR", True):
            return runner.run()

    def make_runner(self, directory, matched="0", seconds=30, cancel_failures=0):
        runner = object.__new__(LiveOnceRunner)
        runner.config = LiveOnceConfig(
            private_key="0x" + "11" * 32,
            funder="0x" + "22" * 20,
            signature_type=3,
            state_path=Path(directory) / "live.json",
        )
        runner.client = FakeLiveClient(matched, cancel_failures)
        market = Market("btc-updown-5m-1", "BTC", "up", "down", D("0.01"), D("5"), time.time() + seconds)
        runner.readiness = lambda: {
            "ready": True, "balance_usdc": "20", "allowances_nonzero": 3,
            "allowance_count": 3, "signature_type": 3, "funder": runner.config.funder,
        }
        runner._wait_for_market = lambda: market
        runner._safe_quote = lambda _: Quote("up", "Up", D("0.47"), D("5"))
        return runner

    def test_posts_one_specific_post_only_order_then_confirms_cancel(self):
        with TemporaryDirectory() as directory:
            runner = self.make_runner(directory)
            state = self.run_review_fixture(runner)
        self.assertTrue(runner.client.post_only)
        self.assertTrue(runner.client.heartbeat_before_post)
        self.assertEqual(runner.client.cancelled, ["order-1"])
        self.assertTrue(state["cancel_confirmed"])
        self.assertEqual(state["real_orders"], 1)

    def test_live_probe_uses_bounded_directional_maker_quote_without_paper_pair_filter(self):
        runner = object.__new__(LiveOnceRunner)
        runner.config = LiveOnceConfig(
            private_key="0x" + "11" * 32,
            funder="0x" + "22" * 20,
            signature_type=3,
        )
        book = Book(
            bids=(Level(D("0.46"), D("100")),),
            asks=(Level(D("0.50"), D("100")),),
        )
        runner.public = type("Public", (), {"book": lambda self, token: book})()
        market = Market("btc-updown-5m-1", "BTC", "up", "down", D("0.01"), D("5"), time.time() + 120)
        quote = runner._safe_quote(market)
        self.assertEqual(quote.size, D("5"))
        self.assertLessEqual(quote.price * quote.size, D("5"))

    def test_partial_fill_cancels_remainder_immediately(self):
        with TemporaryDirectory() as directory:
            runner = self.make_runner(directory, matched="1.25", seconds=60)
            state = self.run_review_fixture(runner)
        self.assertEqual(state["matched_size"], "1.25")
        self.assertEqual(runner.client.cancelled, ["order-1"])

    def test_state_write_failure_still_cancels_acknowledged_order(self):
        with TemporaryDirectory() as directory:
            runner = self.make_runner(directory)
            runner._write_state = lambda state: (_ for _ in ()).throw(OSError("disk full"))
            with self.assertRaisesRegex(OSError, "disk full"):
                self.run_review_fixture(runner)
        self.assertEqual(runner.client.cancelled, ["order-1"])

    def test_transient_cancel_failure_is_retried(self):
        with TemporaryDirectory() as directory:
            runner = self.make_runner(directory, cancel_failures=1)
            state = self.run_review_fixture(runner)
        self.assertTrue(state["cancel_confirmed"])
        self.assertEqual(runner.client.cancelled, ["order-1", "order-1"])

    def test_public_live_runner_is_hard_disabled_before_any_order_call(self):
        with TemporaryDirectory() as directory:
            runner = self.make_runner(directory)
            with self.assertRaisesRegex(RuntimeError, "independent lifecycle review"):
                runner.run()
        self.assertEqual(runner.client.events, [])
        self.assertEqual(runner.client.cancelled, [])

    def test_public_constructor_is_hard_disabled_before_authentication(self):
        config = LiveOnceConfig(
            private_key="0x" + "11" * 32,
            funder="0x" + "22" * 20,
            signature_type=3,
        )
        with patch.object(LiveOnceRunner, "_authenticated_client") as authenticate:
            with self.assertRaisesRegex(RuntimeError, "independent lifecycle review"):
                LiveOnceRunner(config)
        authenticate.assert_not_called()


if __name__ == "__main__":
    unittest.main()
