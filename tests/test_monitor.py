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
            settings = Settings.from_env()
        self.assertEqual(settings.mode, "dry_run")
        self.assertEqual(settings.symbols, ("btc",))
        self.assertEqual(settings.windows, (300,))
        self.assertEqual(settings.paper_balance, Decimal("20"))
        self.assertEqual(settings.max_inventory_imbalance, Decimal("5"))
        self.assertEqual(settings.max_rescue_loss, Decimal("0.25"))
        self.assertEqual(settings.max_daily_loss, Decimal("1"))
        self.assertEqual(settings.unhedged_timeout_ms, 250)
        self.assertEqual(settings.maker_arrival_latency_ms, 100)
        self.assertEqual(settings.rescue_cooldown_ms, 5000)
        self.assertEqual(settings.rescue_slippage_ticks, 1)
        self.assertEqual(settings.min_rescue_edge, Decimal("0.02"))

    def test_reads_btc_eth_5m_and_fifty_dollar_paper_balance(self):
        env = {"MODE": "dry_run", "SYMBOLS": "btc,eth", "WINDOWS": "300", "PAPER_BALANCE": "50"}
        with patch.dict(os.environ, env, clear=True):
            settings = Settings.from_env()
        self.assertEqual(settings.symbols, ("btc", "eth"))
        self.assertEqual(settings.windows, (300,))
        self.assertEqual(settings.paper_balance, Decimal("50"))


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
        self.assertGreaterEqual(result["latency_ms"]["up_book"], 0)
        self.assertGreaterEqual(result["latency_ms"]["down_book"], 0)
        self.assertGreaterEqual(result["latency_ms"]["total_scan"], 0)

    def test_cached_analysis_preserves_websocket_latency(self):
        market = Market("btc-updown-5m-123", "BTC", "up", "down", Decimal("0.01"), Decimal("5"), time.time() + 180)
        up = Book((Level(Decimal("0.45"), Decimal("20")),), (Level(Decimal("0.47"), Decimal("20")),))
        down = Book((Level(Decimal("0.47"), Decimal("20")),), (Level(Decimal("0.48"), Decimal("20")),))
        result = ShadowMonitor(FakeClient(market, up, down), Settings()).analyze_market(
            market, up, down, {"transport": "websocket", "feed_age": 12.5, "local_processing": 0.4}
        )
        self.assertEqual(result["latency_ms"]["transport"], "websocket")
        self.assertEqual(result["latency_ms"]["feed_age"], 12.5)

    def test_cached_analysis_stops_quoting_filled_side_at_inventory_limit(self):
        market = Market("btc-updown-5m-123", "BTC", "up", "down", Decimal("0.01"), Decimal("5"), time.time() + 180)
        up = Book((Level(Decimal("0.45"), Decimal("20")),), (Level(Decimal("0.50"), Decimal("20")),))
        down = Book((Level(Decimal("0.47"), Decimal("20")),), (Level(Decimal("0.52"), Decimal("20")),))
        result = ShadowMonitor(FakeClient(market, up, down), Settings(max_inventory_imbalance=Decimal("5"))).analyze_market(
            market, up, down, {"transport": "websocket"}, up_inventory=Decimal("5"), down_inventory=Decimal("0")
        )
        self.assertEqual([quote["outcome"] for quote in result["shadow_quotes"]], ["Down"])

    def test_cycle_reports_paper_budget(self):
        market = Market("btc-updown-5m-123", "BTC", "up", "down", Decimal("0.01"), Decimal("5"), time.time() + 180)
        up = Book((Level(Decimal("0.45"), Decimal("20")),), (Level(Decimal("0.47"), Decimal("20")),))
        down = Book((Level(Decimal("0.47"), Decimal("20")),), (Level(Decimal("0.48"), Decimal("20")),))
        monitor = ShadowMonitor(FakeClient(market, up, down), Settings(paper_balance=Decimal("50")))
        monitor.markets = {market.slug: market}
        monitor.last_discovery = time.time()
        result = monitor.cycle()
        self.assertEqual(result["paper"]["starting_balance"], "50")
        self.assertEqual(result["paper"]["real_orders"], 0)


if __name__ == "__main__":
    unittest.main()
