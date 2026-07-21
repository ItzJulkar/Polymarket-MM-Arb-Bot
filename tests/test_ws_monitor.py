import os
import sys
import unittest
from decimal import Decimal

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from polybot.monitor import Settings
from polybot.ws_monitor import LiveBookCache, build_ws_state, enforce_freshness


class LiveBookCacheTests(unittest.TestCase):
    def test_book_snapshot_builds_sorted_book_and_records_feed_age(self):
        cache = LiveBookCache()
        affected = cache.apply({
            "event_type": "book",
            "asset_id": "up",
            "timestamp": "1000",
            "bids": [{"price": "0.40", "size": "5"}, {"price": "0.48", "size": "7"}],
            "asks": [{"price": "0.55", "size": "9"}, {"price": "0.52", "size": "4"}],
        }, now_ms=1012)
        book = cache.book("up")
        self.assertEqual(affected, {"up"})
        self.assertEqual(book.best_bid, Decimal("0.48"))
        self.assertEqual(book.best_ask, Decimal("0.52"))
        self.assertEqual(cache.feed_age_ms["up"], 12.0)

    def test_price_change_updates_and_removes_levels_for_each_asset(self):
        cache = LiveBookCache()
        cache.apply({
            "event_type": "book", "asset_id": "up", "timestamp": "1000",
            "bids": [{"price": "0.48", "size": "7"}],
            "asks": [{"price": "0.52", "size": "4"}],
        }, now_ms=1001)
        affected = cache.apply({
            "event_type": "price_change", "timestamp": "1020",
            "price_changes": [
                {"asset_id": "up", "price": "0.49", "size": "8", "side": "BUY"},
                {"asset_id": "up", "price": "0.52", "size": "0", "side": "SELL"},
                {"asset_id": "down", "price": "0.50", "size": "6", "side": "BUY"},
            ],
        }, now_ms=1027)
        self.assertEqual(affected, {"up", "down"})
        self.assertEqual(cache.book("up").best_bid, Decimal("0.49"))
        self.assertIsNone(cache.book("up").best_ask)
        self.assertEqual(cache.book("down").best_bid, Decimal("0.50"))
        self.assertEqual(cache.feed_age_ms["up"], 7.0)
        self.assertEqual(cache.feed_age_ms["down"], 7.0)

    def test_negative_clock_skew_is_clamped_to_zero(self):
        cache = LiveBookCache()
        cache.apply({"event_type": "book", "asset_id": "up", "timestamp": "1100", "bids": [], "asks": []}, now_ms=1000)
        self.assertEqual(cache.feed_age_ms["up"], 0.0)

    def test_ws_state_keeps_fifty_dollar_budget_and_zero_real_orders(self):
        rows = [{
            "slug": "btc-updown-5m-1",
            "shadow_quotes": [
                {"price": "0.48", "size": "5"},
                {"price": "0.48", "size": "5"},
            ],
        }]
        state = build_ws_state(Settings(paper_balance=Decimal("50")), rows, event_count=12, errors=0, reconnects=1)
        self.assertEqual(state["transport"], "websocket")
        self.assertEqual(state["paper"]["starting_balance"], "50")
        self.assertEqual(state["paper"]["shadow_quote_notional"], "4.80")
        self.assertEqual(state["paper"]["real_orders"], 0)
        self.assertEqual(state["disconnects_total"], 0)

    def test_stale_feed_suppresses_quotes_and_arb(self):
        row = {
            "shadow_quotes": [{"price": "0.48", "size": "5"}],
            "arb": {"executable": True, "reason": "net_edge"},
        }
        enforce_freshness(row, feed_age_ms=501, max_feed_age_ms=500)
        self.assertTrue(row["stale_feed"])
        self.assertEqual(row["shadow_quotes"], [])
        self.assertFalse(row["arb"]["executable"])
        self.assertEqual(row["arb"]["reason"], "stale_feed")


if __name__ == "__main__":
    unittest.main()
