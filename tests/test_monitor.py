import json
import os
import sys
import time
import unittest
from decimal import Decimal
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from polybot.core import Book, Level, Market
from polybot.monitor import Settings, ShadowMonitor


class FakeClient:
    def __init__(self, market, up, down):
        self.market = market
        self.books = {market.up_token: up, market.down_token: down}

    def market_by_slug(self, slug):
        return self.market, {"acceptingOrders": True, "closed": False}

    def book(self, token_id):
        return self.books[token_id]


class SettingsTests(unittest.TestCase):
    def test_live_mode_is_hard_blocked(self):
        with patch.dict(os.environ, {"MODE": "live"}, clear=True):
            with self.assertRaisesRegex(RuntimeError, "LIVE TRADING IS DISABLED"):
                Settings.from_env()

    def test_default_mode_is_dry_run(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(Settings.from_env().mode, "dry_run")


class MonitorTests(unittest.TestCase):
    def test_scan_returns_real_book_metrics_quotes_and_fee_adjusted_arb(self):
        market = Market("btc-updown-5m-123", "BTC", "up", "down", Decimal("0.01"), Decimal("5"), time.time() + 180)
        up = Book((Level(Decimal("0.45"), Decimal("20")),), (Level(Decimal("0.47"), Decimal("20")),))
        down = Book((Level(Decimal("0.47"), Decimal("20")),), (Level(Decimal("0.48"), Decimal("20")),))
        settings = Settings(arb_size=Decimal("5"), min_arb_net=Decimal("0.01"))
        result = ShadowMonitor(FakeClient(market, up, down), settings).scan_market(market)
        self.assertEqual(result["slug"], market.slug)
        self.assertEqual(result["up"]["best_ask"], "0.47")
        self.assertEqual(result["down"]["best_ask"], "0.48")
        self.assertTrue(result["arb"]["executable"])
        self.assertEqual(len(result["shadow_quotes"]), 2)
        self.assertTrue(all(q["post_only"] for q in result["shadow_quotes"]))


if __name__ == "__main__":
    unittest.main()
