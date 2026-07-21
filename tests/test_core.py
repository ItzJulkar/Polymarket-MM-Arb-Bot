import os
import sys
import time
import unittest
from decimal import Decimal

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from polybot.core import (
    Book,
    Level,
    Market,
    QuoteConfig,
    TakerArbConfig,
    crypto_taker_fee,
    discover_slugs,
    evaluate_complete_set_arb,
    maker_quotes,
)
from polybot.api import parse_book, parse_market


class FeeTests(unittest.TestCase):
    def test_crypto_fee_matches_official_midpoint_example(self):
        self.assertEqual(crypto_taker_fee(Decimal("100"), Decimal("0.50")), Decimal("1.75000"))

    def test_crypto_fee_is_symmetric(self):
        self.assertEqual(
            crypto_taker_fee(Decimal("100"), Decimal("0.30")),
            crypto_taker_fee(Decimal("100"), Decimal("0.70")),
        )


class ArbitrageTests(unittest.TestCase):
    def test_complete_set_arb_uses_vwap_fees_and_depth(self):
        up = Book(bids=(Level(Decimal("0.46"), Decimal("50")),), asks=(Level(Decimal("0.47"), Decimal("6")), Level(Decimal("0.48"), Decimal("10"))))
        down = Book(bids=(Level(Decimal("0.48"), Decimal("50")),), asks=(Level(Decimal("0.49"), Decimal("20")),))
        result = evaluate_complete_set_arb(up, down, Decimal("10"), TakerArbConfig(min_net_edge=Decimal("0.005")))
        self.assertTrue(result.executable)
        self.assertEqual(result.shares, Decimal("10"))
        self.assertEqual(result.up_cost, Decimal("4.74"))
        self.assertGreater(result.net_profit, Decimal("0"))

    def test_complete_set_arb_rejects_insufficient_second_leg_depth(self):
        up = Book(bids=(), asks=(Level(Decimal("0.47"), Decimal("20")),))
        down = Book(bids=(), asks=(Level(Decimal("0.49"), Decimal("4")),))
        result = evaluate_complete_set_arb(up, down, Decimal("10"), TakerArbConfig(min_net_edge=Decimal("0")))
        self.assertFalse(result.executable)
        self.assertEqual(result.reason, "insufficient_depth")

    def test_complete_set_arb_rejects_fee_adjusted_fake_edge(self):
        up = Book(bids=(), asks=(Level(Decimal("0.49"), Decimal("20")),))
        down = Book(bids=(), asks=(Level(Decimal("0.50"), Decimal("20")),))
        result = evaluate_complete_set_arb(up, down, Decimal("10"), TakerArbConfig(min_net_edge=Decimal("0")))
        self.assertFalse(result.executable)
        self.assertEqual(result.reason, "no_net_edge")


class MakerQuoteTests(unittest.TestCase):
    def setUp(self):
        self.market = Market(
            slug="btc-updown-5m-123",
            question="Bitcoin Up or Down",
            up_token="up",
            down_token="down",
            tick=Decimal("0.01"),
            min_size=Decimal("5"),
            end_ts=time.time() + 180,
        )

    def test_quotes_are_post_only_and_pair_cost_is_capped(self):
        up = Book(bids=(Level(Decimal("0.47"), Decimal("20")),), asks=(Level(Decimal("0.50"), Decimal("20")),))
        down = Book(bids=(Level(Decimal("0.48"), Decimal("20")),), asks=(Level(Decimal("0.52"), Decimal("20")),))
        quotes = maker_quotes(self.market, up, down, Decimal("0"), Decimal("0"), QuoteConfig(size=Decimal("5"), max_pair_cost=Decimal("0.96"), min_seconds_to_expiry=30))
        self.assertEqual(len(quotes), 2)
        self.assertLess(quotes[0].price, up.best_ask)
        self.assertLess(quotes[1].price, down.best_ask)
        self.assertLessEqual(quotes[0].price + quotes[1].price, Decimal("0.96"))
        self.assertTrue(all(q.post_only for q in quotes))

    def test_inventory_skew_stops_adding_overweight_side(self):
        up = Book(bids=(Level(Decimal("0.47"), Decimal("20")),), asks=(Level(Decimal("0.50"), Decimal("20")),))
        down = Book(bids=(Level(Decimal("0.48"), Decimal("20")),), asks=(Level(Decimal("0.52"), Decimal("20")),))
        quotes = maker_quotes(self.market, up, down, Decimal("20"), Decimal("0"), QuoteConfig(size=Decimal("5"), max_inventory_imbalance=Decimal("10"), min_seconds_to_expiry=30))
        self.assertEqual([q.outcome for q in quotes], ["Down"])

    def test_no_new_quotes_near_expiry(self):
        market = Market(**{**self.market.__dict__, "end_ts": time.time() + 10})
        book = Book(bids=(Level(Decimal("0.48"), Decimal("20")),), asks=(Level(Decimal("0.52"), Decimal("20")),))
        self.assertEqual(maker_quotes(market, book, book, Decimal("0"), Decimal("0"), QuoteConfig(min_seconds_to_expiry=30)), [])


class DiscoveryTests(unittest.TestCase):
    def test_discovers_current_and_next_short_crypto_slugs(self):
        slugs = discover_slugs(now=1784652640, symbols=("btc",), windows=(300, 900), lookahead=1)
        self.assertIn("btc-updown-5m-1784652600", slugs)
        self.assertIn("btc-updown-15m-1784652300", slugs)
        self.assertIn("btc-updown-5m-1784652900", slugs)
        self.assertIn("btc-updown-15m-1784653200", slugs)


class ApiParsingTests(unittest.TestCase):
    def test_book_parser_sorts_best_prices_first(self):
        book = parse_book({
            "bids": [{"price": "0.40", "size": "5"}, {"price": "0.48", "size": "7"}],
            "asks": [{"price": "0.55", "size": "9"}, {"price": "0.52", "size": "4"}],
        })
        self.assertEqual(book.best_bid, Decimal("0.48"))
        self.assertEqual(book.best_ask, Decimal("0.52"))
        self.assertEqual(book.bids[0].price, Decimal("0.48"))
        self.assertEqual(book.asks[0].price, Decimal("0.52"))

    def test_market_parser_maps_up_down_tokens_and_timestamp(self):
        market = parse_market({
            "slug": "btc-updown-5m-1784652600",
            "question": "Bitcoin Up or Down",
            "clobTokenIds": "[\"UPTOKEN\", \"DOWNTOKEN\"]",
            "outcomes": "[\"Up\", \"Down\"]",
            "endDate": "2026-07-21T16:55:00Z",
            "orderPriceMinTickSize": 0.01,
            "orderMinSize": 5,
        })
        self.assertEqual(market.up_token, "UPTOKEN")
        self.assertEqual(market.down_token, "DOWNTOKEN")
        self.assertEqual(market.tick, Decimal("0.01"))
        self.assertEqual(int(market.end_ts), 1784652900)


if __name__ == "__main__":
    unittest.main()
