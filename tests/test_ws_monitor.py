import os
import sys
import unittest
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from polybot.core import Book, Level, Market, Quote
from polybot.monitor import Settings
from polybot.paper import PaperConfig, PaperEngine
from polybot.ws_monitor import (
    LiveBookCache,
    PublicTradeCorrelator,
    RECOVERY_TIMER_SECONDS,
    WebSocketShadowRunner,
    build_ws_state,
    enforce_freshness,
    process_paper_market,
)


class LiveBookCacheTests(unittest.TestCase):
    def test_recovery_timer_is_well_below_unhedged_timeout(self):
        self.assertLessEqual(RECOVERY_TIMER_SECONDS, 0.05)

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

    def test_last_trade_event_routes_affected_asset_without_mutating_book(self):
        cache = LiveBookCache()
        cache.apply({
            "event_type": "book", "asset_id": "up", "timestamp": "1000",
            "bids": [{"price": "0.48", "size": "7"}], "asks": [{"price": "0.52", "size": "4"}],
        }, now_ms=1001)
        affected = cache.apply({
            "event_type": "last_trade_price", "asset_id": "up", "timestamp": "1010",
            "price": "0.48", "size": "5", "side": "SELL",
        }, now_ms=1017)
        self.assertEqual(affected, {"up"})
        self.assertEqual(cache.book("up").best_bid, Decimal("0.48"))
        self.assertEqual(cache.feed_age_ms["up"], 1.0)
        self.assertEqual(cache.age_ms("up", now_ms=1017), 17.0)

    def test_trade_requires_same_price_expected_bid_decrease(self):
        cache = LiveBookCache()
        cache.apply({
            "event_type": "book", "asset_id": "up", "timestamp": "1000",
            "bids": [{"price": "0.47", "size": "10"}], "asks": [{"price": "0.50", "size": "10"}],
        }, 1000)
        correlator = PublicTradeCorrelator(window_ms=5)
        trade = {
            "event_type": "last_trade_price", "asset_id": "up", "side": "SELL",
            "price": "0.47", "size": "5", "timestamp": "1100",
        }
        cache.apply(trade, 1100)
        self.assertEqual(correlator.ingest(trade, cache.last_decreases), [])
        change = {
            "event_type": "price_change", "timestamp": "1102",
            "price_changes": [{"asset_id": "up", "price": "0.47", "size": "4", "side": "BUY"}],
        }
        cache.apply(change, 1102)
        verified = correlator.ingest(change, cache.last_decreases)
        self.assertEqual(len(verified), 1)
        self.assertEqual(verified[0]["size"], "5")
        self.assertEqual(verified[0]["paper_evidence"], "trade_plus_bid_decrease")

    def test_wrong_side_level_decrease_does_not_verify_trade(self):
        correlator = PublicTradeCorrelator(window_ms=5)
        trade = {
            "event_type": "last_trade_price", "asset_id": "up", "side": "SELL",
            "price": "0.47", "size": "5", "timestamp": "1100",
        }
        correlator.ingest(trade, [])
        verified = correlator.ingest(
            {"event_type": "price_change", "timestamp": "1101"},
            [{"asset_id": "up", "price": "0.47", "side": "SELL", "size": "10", "timestamp": "1101"}],
        )
        self.assertEqual(verified, [])

    def test_negative_clock_skew_is_clamped_to_zero(self):
        cache = LiveBookCache()
        cache.apply({"event_type": "book", "asset_id": "up", "timestamp": "1100", "bids": [], "asks": []}, now_ms=1000)
        self.assertEqual(cache.feed_age_ms["up"], 0.0)

    def test_feed_age_continues_increasing_without_new_events(self):
        cache = LiveBookCache()
        cache.apply({
            "event_type": "book", "asset_id": "up", "timestamp": "1000", "bids": [], "asks": [],
        }, now_ms=1001)
        self.assertEqual(cache.age_ms("up", now_ms=1501), 501.0)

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

    def test_ws_state_uses_auditable_paper_ledger(self):
        engine = PaperEngine(PaperConfig(starting_balance=Decimal("20")))
        state = build_ws_state(
            Settings(paper_balance=Decimal("20")), [], event_count=1, errors=0, reconnects=0,
            paper_engine=engine,
        )
        self.assertEqual(state["paper"]["execution_model"], "conservative_queue")
        self.assertEqual(state["paper"]["cash"], "20")
        self.assertEqual(state["paper"]["fills"], 0)
        self.assertEqual(state["paper"]["wins"], 0)
        self.assertEqual(state["paper"]["losses"], 0)
        self.assertEqual(state["paper"]["realized_pnl"], "0")
        self.assertEqual(state["paper"]["real_orders"], 0)

    def test_market_step_places_persistent_queue_aware_paper_quotes(self):
        market = Market("btc-updown-5m-1", "BTC", "up", "down", Decimal("0.01"), Decimal("5"), 1300)
        cache = LiveBookCache()
        cache.apply({
            "event_type": "book", "asset_id": "up", "timestamp": "1000000",
            "bids": [{"price": "0.46", "size": "10"}], "asks": [{"price": "0.50", "size": "10"}],
        }, 1_000_001)
        event = {
            "event_type": "book", "asset_id": "down", "timestamp": "1000000",
            "bids": [{"price": "0.47", "size": "10"}], "asks": [{"price": "0.49", "size": "10"}],
        }
        cache.apply(event, 1_000_001)

        class StubMonitor:
            def analyze_market(self, market, up, down, latency, up_inventory, down_inventory):
                return {
                    "slug": market.slug,
                    "arb": {"executable": False, "reason": "no_net_edge"},
                    "shadow_quotes": [
                        {"token_id": "up", "outcome": "Up", "price": "0.47", "size": "5", "post_only": True},
                        {"token_id": "down", "outcome": "Down", "price": "0.48", "size": "5", "post_only": True},
                    ],
                    "latency_ms": latency,
                }

        engine = PaperEngine(PaperConfig(starting_balance=Decimal("20")))
        row = process_paper_market(
            StubMonitor(), Settings(paper_balance=Decimal("20")), engine, market, cache, event, 1_000_001
        )
        self.assertFalse(row["stale_feed"])
        self.assertEqual(len(engine.orders), 1)
        self.assertEqual(row["paper_event"]["new_fills"], 0)
        self.assertEqual(row["paper_event"]["rejected_unhedgeable_quotes"], 1)
        self.assertFalse(row["paper_event"]["durability_save_required"])

        trade = {
            "event_type": "last_trade_price", "asset_id": "up", "side": "SELL",
            "price": "0.47", "size": "5", "timestamp": "1000202",
            "paper_evidence": "trade_plus_bid_decrease",
        }
        filled = process_paper_market(
            StubMonitor(), Settings(paper_balance=Decimal("20")), engine, market, cache,
            trade, 1_000_202, [trade],
        )
        self.assertEqual(filled["paper_event"]["new_fills"], 1)
        self.assertTrue(filled["paper_event"]["durability_save_required"])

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

    def test_stale_book_cancels_before_correlated_trade_can_fill(self):
        market = Market("btc-updown-5m-1", "BTC", "up", "down", Decimal("0.01"), Decimal("5"), 1300)
        cache = LiveBookCache()
        for token in ("up", "down"):
            cache.apply({
                "event_type": "book", "asset_id": token, "timestamp": "1000",
                "bids": [{"price": "0.46", "size": "10"}],
                "asks": [{"price": "0.50", "size": "10"}],
            }, 1000)
        engine = PaperEngine(PaperConfig(starting_balance=Decimal("20")))
        engine.replace_quotes(
            market, [Quote("up", "Up", Decimal("0.47"), Decimal("5"))],
            {"up": cache.book("up"), "down": cache.book("down")}, 1000,
        )

        class StubMonitor:
            def analyze_market(self, market, up, down, latency, up_inventory, down_inventory):
                return {
                    "slug": market.slug,
                    "arb": {"executable": False, "reason": "no_net_edge"},
                    "shadow_quotes": [],
                    "latency_ms": latency,
                }

        trade = {
            "event_type": "last_trade_price", "asset_id": "up", "side": "SELL",
            "price": "0.47", "size": "5", "timestamp": "1601",
            "paper_evidence": "trade_plus_bid_decrease",
        }
        row = process_paper_market(
            StubMonitor(), Settings(paper_balance=Decimal("20")), engine, market,
            cache, trade, 1601, [trade],
        )
        self.assertTrue(row["stale_feed"])
        self.assertEqual(row["paper_event"]["new_fills"], 0)
        self.assertEqual(engine.fills, [])
        self.assertEqual(engine.positions, {})
        self.assertEqual(engine.orders, {})

    def test_runner_persists_session_invalidation_immediately(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            ledger = root / "paper-ledger.json"
            market = Market("btc-updown-5m-1", "BTC", "up", "down", Decimal("0.01"), Decimal("5"), 1300)
            engine = PaperEngine(PaperConfig(starting_balance=Decimal("20")))
            books = {
                "up": Book((Level(Decimal("0.46"), Decimal("10")),), (Level(Decimal("0.50"), Decimal("10")),)),
                "down": Book((Level(Decimal("0.47"), Decimal("10")),), (Level(Decimal("0.49"), Decimal("10")),)),
            }
            engine.replace_quotes(market, [Quote("up", "Up", Decimal("0.47"), Decimal("5"))], books, 1000)
            engine.save(ledger)
            previous = os.environ.get("PAPER_LEDGER_PATH")
            os.environ["PAPER_LEDGER_PATH"] = str(ledger)
            try:
                WebSocketShadowRunner(Settings(paper_balance=Decimal("20")), object(), root / "status.json")
            finally:
                if previous is None:
                    os.environ.pop("PAPER_LEDGER_PATH", None)
                else:
                    os.environ["PAPER_LEDGER_PATH"] = previous
            restored = PaperEngine.load(ledger, PaperConfig(starting_balance=Decimal("20")))
            self.assertEqual(restored.orders, {})
            self.assertEqual(restored.cash, Decimal("20"))


if __name__ == "__main__":
    unittest.main()
