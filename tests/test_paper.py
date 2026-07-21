import os
import sys
import unittest
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from polybot.core import Book, Level, Market, Quote
from polybot.paper import PaperConfig, PaperEngine


D = Decimal


class PaperMakerFillTests(unittest.TestCase):
    def setUp(self):
        self.market = Market(
            slug="btc-updown-5m-1000",
            question="Bitcoin Up or Down",
            up_token="up",
            down_token="down",
            tick=D("0.01"),
            min_size=D("5"),
            end_ts=1300,
        )
        self.engine = PaperEngine(PaperConfig(starting_balance=D("20"), maker_arrival_latency_ms=0))
        self.up_book = Book((Level(D("0.46"), D("20")),), (Level(D("0.50"), D("20")),))
        self.down_book = Book((Level(D("0.47"), D("20")),), (Level(D("0.51"), D("20")),))
        self.engine.replace_quotes(
            self.market,
            [Quote("up", "Up", D("0.47"), D("5")), Quote("down", "Down", D("0.48"), D("5"))],
            {"up": self.up_book, "down": self.down_book},
            now_ms=1_000_000,
        )

    def test_two_later_maker_fills_merge_and_realize_profit(self):
        up_fills = self.engine.on_trade({
            "event_type": "last_trade_price", "asset_id": "up", "side": "SELL",
            "price": "0.47", "size": "5", "timestamp": "1000100",
        })
        down_fills = self.engine.on_trade({
            "event_type": "last_trade_price", "asset_id": "down", "side": "SELL",
            "price": "0.48", "size": "5", "timestamp": "1000200",
        })
        self.assertEqual(len(up_fills), 1)
        self.assertEqual(len(down_fills), 1)
        self.assertEqual(self.engine.realized_pnl, D("0.25"))
        self.assertEqual(self.engine.completed_pairs, D("5"))
        self.assertEqual(self.engine.cash, D("20.25"))
        self.assertEqual(self.engine.wins, 1)
        self.assertEqual(self.engine.losses, 0)

    def test_ledger_survives_restart_without_changing_pnl(self):
        self.engine.on_trade({
            "event_type": "last_trade_price", "asset_id": "up", "side": "SELL",
            "price": "0.47", "size": "5", "timestamp": "1000100",
        })
        with TemporaryDirectory() as directory:
            path = Path(directory) / "paper-ledger.json"
            self.engine.save(path)
            restored = PaperEngine.load(path, self.engine.config)
        self.assertEqual(restored.cash, self.engine.cash)
        self.assertEqual(restored.reserved, self.engine.reserved)
        self.assertEqual(restored.positions[(self.market.slug, "Up")].shares, D("5"))
        self.assertEqual(len(restored.fills), 1)
        self.assertEqual(restored.realized_pnl, D("0"))

    def test_restart_invalidates_queue_priority_and_halts_unhedged_inventory(self):
        self.engine.on_trade({
            "event_type": "last_trade_price", "asset_id": "up", "side": "SELL",
            "price": "0.47", "size": "5", "timestamp": "1000100",
        })
        self.engine.invalidate_session()
        self.assertEqual(self.engine.orders, {})
        self.assertTrue(self.engine.halted)
        self.assertEqual(self.engine.positions[(self.market.slug, "Up")].shares, D("5"))

    def test_restart_cancels_unfilled_orders_without_halting(self):
        self.engine.invalidate_session()
        self.assertEqual(self.engine.orders, {})
        self.assertFalse(self.engine.halted)
        self.assertEqual(self.engine.cash, D("20"))

    def test_daily_loss_halt_cancels_orders_and_blocks_later_fills(self):
        self.engine._record_realized(D("-1"), 1_000_100)
        self.assertTrue(self.engine.halted)
        self.assertEqual(self.engine.orders, {})
        fills = self.engine.on_trade({
            "event_type": "last_trade_price", "asset_id": "up", "side": "SELL",
            "price": "0.47", "size": "5", "timestamp": "1000200",
        })
        self.assertEqual(fills, [])
        self.assertEqual(self.engine.cash, D("20"))

    def test_daily_loss_resets_at_utc_day_boundary(self):
        self.engine._record_realized(D("2"), 1_000)
        self.engine._record_realized(D("-1"), 86_401_000)
        self.assertEqual(self.engine.realized_pnl, D("1"))
        self.assertEqual(self.engine.daily_realized_pnl, D("-1"))
        self.assertTrue(self.engine.halted)

    def test_daily_loss_halt_does_not_clear_with_unhedged_inventory(self):
        self.engine.unhedged_since[self.market.slug] = 1_000
        self.engine._record_realized(D("-1"), 1_000)
        self.engine.roll_trading_day(86_401_000)
        self.assertTrue(self.engine.halted)
        self.assertEqual(self.engine.halt_reason, "daily_loss")

    def test_ledger_rejects_different_accounting_configuration(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "paper-ledger.json"
            self.engine.save(path)
            with self.assertRaises(ValueError):
                PaperEngine.load(path, PaperConfig(starting_balance=D("19"), maker_arrival_latency_ms=0))

    def test_one_sided_fill_uses_cheaper_taker_hedge_after_timeout(self):
        self.engine.on_trade({
            "event_type": "last_trade_price", "asset_id": "up", "side": "SELL",
            "price": "0.47", "size": "5", "timestamp": "1000100",
        })
        books = {
            "up": Book((Level(D("0.46"), D("10")),), (Level(D("0.50"), D("10")),)),
            "down": Book((Level(D("0.47"), D("10")),), (Level(D("0.52"), D("10")),)),
        }
        self.assertIsNone(self.engine.manage_unhedged(self.market, books, now_ms=1_000_300))
        action = self.engine.manage_unhedged(self.market, books, now_ms=1_000_400)
        self.assertEqual(action, "hedge")
        self.assertEqual(self.engine.completed_pairs, D("5"))
        self.assertEqual(self.engine.realized_pnl, D("-0.08719"))
        self.assertEqual(self.engine.cash, D("19.91281"))
        self.assertEqual(self.engine.fills[-1].price, D("0.53"))
        self.assertEqual(self.engine.wins, 0)
        self.assertEqual(self.engine.losses, 1)
        quotes = [Quote("up", "Up", D("0.47"), D("5")), Quote("down", "Down", D("0.48"), D("5"))]
        self.engine.replace_quotes(self.market, quotes, books, now_ms=1_001_000)
        self.assertEqual(self.engine.orders, {})
        self.engine.replace_quotes(self.market, quotes, books, now_ms=1_006_000)
        self.assertEqual(len(self.engine.orders), 2)

    def test_unrecoverable_fill_halts_and_blocks_new_quotes(self):
        self.engine.on_trade({
            "event_type": "last_trade_price", "asset_id": "up", "side": "SELL",
            "price": "0.47", "size": "5", "timestamp": "1000100",
        })
        bad_books = {
            "up": Book((Level(D("0.01"), D("10")),), (Level(D("0.99"), D("10")),)),
            "down": Book((Level(D("0.01"), D("10")),), (Level(D("0.99"), D("10")),)),
        }
        self.assertEqual(self.engine.manage_unhedged(self.market, bad_books, now_ms=1_001_000), "halt")
        self.assertTrue(self.engine.halted)
        self.engine.replace_quotes(
            self.market,
            [Quote("up", "Up", D("0.47"), D("5")), Quote("down", "Down", D("0.48"), D("5"))],
            bad_books,
            now_ms=1_001_100,
        )
        self.assertEqual(self.engine.orders, {})

    def test_unaffordable_hedge_does_not_hide_feasible_exit(self):
        engine = PaperEngine(PaperConfig(
            starting_balance=D("4.80"), max_rescue_loss=D("0.50"), maker_arrival_latency_ms=0,
        ))
        engine.replace_quotes(
            self.market,
            [Quote("up", "Up", D("0.47"), D("5")), Quote("down", "Down", D("0.48"), D("5"))],
            {"up": self.up_book, "down": self.down_book},
            now_ms=1_000_000,
        )
        engine.on_trade({
            "event_type": "last_trade_price", "asset_id": "up", "side": "SELL",
            "price": "0.47", "size": "5", "timestamp": "1000100",
        })
        books = {
            "up": Book((Level(D("0.46"), D("10")),), (Level(D("0.50"), D("10")),)),
            "down": Book((Level(D("0.47"), D("10")),), (Level(D("0.48"), D("10")),)),
        }
        self.assertEqual(engine.manage_unhedged(self.market, books, 1_000_400), "exit")
        self.assertFalse(engine.halted)

    def test_rollover_halts_with_persisted_one_sided_inventory(self):
        self.engine.on_trade({
            "event_type": "last_trade_price", "asset_id": "up", "side": "SELL",
            "price": "0.47", "size": "5", "timestamp": "1000100",
        })
        self.engine.on_market_rollover(self.market.slug)
        self.assertTrue(self.engine.halted)
        self.assertEqual(self.engine.orders, {})
        self.assertEqual(self.engine.positions[(self.market.slug, "Up")].shares, D("5"))

    def test_unchanged_quotes_keep_original_queue_position(self):
        before = {order.token_id: (order.id, order.placed_ms) for order in self.engine.orders.values()}
        self.engine.replace_quotes(
            self.market,
            [Quote("up", "Up", D("0.47"), D("5")), Quote("down", "Down", D("0.48"), D("5"))],
            {"up": self.up_book, "down": self.down_book},
            now_ms=1_000_500,
        )
        after = {order.token_id: (order.id, order.placed_ms) for order in self.engine.orders.values()}
        self.assertEqual(after, before)

    def test_feed_failure_cancels_orders_and_halts_unhedged_inventory(self):
        self.engine.on_trade({
            "event_type": "last_trade_price", "asset_id": "up", "side": "SELL",
            "price": "0.47", "size": "5", "timestamp": "1000100",
        })
        self.engine.on_feed_failure(self.market.slug)
        self.assertEqual(self.engine.orders, {})
        self.assertTrue(self.engine.halted)
        self.assertEqual(self.engine.positions[(self.market.slug, "Up")].shares, D("5"))

    def test_trade_must_consume_queue_ahead_before_partial_fill(self):
        engine = PaperEngine(PaperConfig(starting_balance=D("20"), maker_arrival_latency_ms=0))
        queued_book = Book((Level(D("0.47"), D("10")),), (Level(D("0.50"), D("10")),))
        engine.replace_quotes(
            self.market, [Quote("up", "Up", D("0.47"), D("5"))], {"up": queued_book}, now_ms=1_000_000,
        )
        first = engine.on_trade({
            "event_type": "last_trade_price", "asset_id": "up", "side": "SELL",
            "price": "0.47", "size": "10", "timestamp": "1000100",
        })
        second = engine.on_trade({
            "event_type": "last_trade_price", "asset_id": "up", "side": "SELL",
            "price": "0.47", "size": "2", "timestamp": "1000200",
        })
        self.assertEqual(first, [])
        self.assertEqual(second[0].size, D("2"))
        self.assertEqual(next(iter(engine.orders.values())).remaining, D("3"))

    def test_buy_aggressor_trade_never_fills_our_buy_quote(self):
        fills = self.engine.on_trade({
            "event_type": "last_trade_price", "asset_id": "up", "side": "BUY",
            "price": "0.47", "size": "100", "timestamp": "1000100",
        })
        self.assertEqual(fills, [])
        self.assertEqual(len(self.engine.orders), 2)

    def test_subminimum_partial_fill_halts_without_fake_rescue(self):
        self.engine.on_trade({
            "event_type": "last_trade_price", "asset_id": "up", "side": "SELL",
            "price": "0.47", "size": "2.14", "timestamp": "1000100",
        })
        action = self.engine.manage_unhedged(
            self.market,
            {"up": self.up_book, "down": Book((Level(D("0.47"), D("20")),), (Level(D("0.52"), D("20")),))},
            now_ms=1_000_900,
        )
        self.assertEqual(action, "halt_subminimum")
        self.assertTrue(self.engine.halted)
        self.assertEqual(len(self.engine.fills), 1)
        self.assertEqual(self.engine.positions[(self.market.slug, "Up")].shares, D("2.14"))

    def test_filters_quotes_without_positive_full_depth_rescue_edge(self):
        bad = Quote("up", "Up", D("0.12"), D("5"))
        good = Quote("up", "Up", D("0.10"), D("5"))
        books = {
            "up": self.up_book,
            "down": Book((Level(D("0.84"), D("20")),), (Level(D("0.87"), D("20")),)),
        }
        self.assertEqual(self.engine.filter_hedgeable_quotes(self.market, [bad], books), [])
        self.assertEqual(self.engine.filter_hedgeable_quotes(self.market, [good], books), [good])

    def test_maker_order_cannot_fill_before_simulated_arrival(self):
        engine = PaperEngine(PaperConfig(starting_balance=D("20"), maker_arrival_latency_ms=100))
        engine.replace_quotes(
            self.market,
            [Quote("up", "Up", D("0.47"), D("5"))],
            {"up": self.up_book},
            now_ms=1_000_000,
        )
        early = engine.on_trade({
            "event_type": "last_trade_price", "asset_id": "up", "side": "SELL",
            "price": "0.47", "size": "5", "timestamp": "1000050",
        })
        arrived = engine.on_trade({
            "event_type": "last_trade_price", "asset_id": "up", "side": "SELL",
            "price": "0.47", "size": "5", "timestamp": "1000101",
        })
        self.assertEqual(early, [])
        self.assertEqual(len(arrived), 1)


if __name__ == "__main__":
    unittest.main()
