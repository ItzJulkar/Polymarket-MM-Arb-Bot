from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Any
from collections import deque
import json
import os
import time

from .core import Book, Level, Quote
from .monitor import Settings, ShadowMonitor
from .paper import PaperConfig, PaperEngine

WS_URL = "wss://ws-subscriptions-clob.polymarket.com/ws/market"
RECOVERY_TIMER_SECONDS = 0.05


class LiveBookCache:
    def __init__(self):
        self._bids: dict[str, dict[Decimal, Decimal]] = {}
        self._asks: dict[str, dict[Decimal, Decimal]] = {}
        self.feed_age_ms: dict[str, float] = {}
        self._event_ts_ms: dict[str, int] = {}
        self.last_decreases: list[dict[str, Any]] = []

    def apply(self, event: dict[str, Any], now_ms: int) -> set[str]:
        event_type = event.get("event_type")
        affected: set[str] = set()
        self.last_decreases = []
        if event_type == "book":
            token = str(event["asset_id"])
            self._bids[token] = self._levels(event.get("bids", []))
            self._asks[token] = self._levels(event.get("asks", []))
            affected.add(token)
        elif event_type == "price_change":
            for change in event.get("price_changes", []):
                token = str(change["asset_id"])
                levels = self._bids if str(change["side"]).upper() == "BUY" else self._asks
                book_side = levels.setdefault(token, {})
                price = Decimal(str(change["price"]))
                size = Decimal(str(change["size"]))
                previous = book_side.get(price, Decimal("0"))
                if size < previous:
                    self.last_decreases.append({
                        "asset_id": token,
                        "price": str(price),
                        "side": str(change["side"]).upper(),
                        "size": str(previous - size),
                        "timestamp": str(event.get("timestamp", now_ms)),
                    })
                if size == 0:
                    book_side.pop(price, None)
                else:
                    book_side[price] = size
                affected.add(token)
        elif event_type == "last_trade_price":
            affected.add(str(event["asset_id"]))
        timestamp = event.get("timestamp")
        if timestamp is not None and event_type in {"book", "price_change"}:
            source_ms = int(timestamp)
            age = max(0.0, float(now_ms - source_ms))
            for token in affected:
                self._event_ts_ms[token] = source_ms
                self.feed_age_ms[token] = age
        return affected

    def age_ms(self, token: str, now_ms: int) -> float:
        source_ms = self._event_ts_ms.get(token)
        return float("inf") if source_ms is None else max(0.0, float(now_ms - source_ms))

    def has(self, token: str) -> bool:
        return token in self._bids and token in self._asks

    def book(self, token: str) -> Book:
        bids = tuple(Level(price, size) for price, size in sorted(self._bids.get(token, {}).items(), reverse=True))
        asks = tuple(Level(price, size) for price, size in sorted(self._asks.get(token, {}).items()))
        return Book(bids=bids, asks=asks)

    @staticmethod
    def _levels(rows: list[dict[str, Any]]) -> dict[Decimal, Decimal]:
        return {Decimal(str(row["price"])): Decimal(str(row["size"])) for row in rows if Decimal(str(row["size"])) > 0}


class PublicTradeCorrelator:
    """Require a public trade plus a matching expected-side level decrease.

    Polymarket does not explicitly document last_trade_price.side as aggressor
    side. Correlation deliberately undercounts fills rather than trusting that
    field by itself.
    """

    def __init__(self, window_ms: int = 5):
        self.window_ms = window_ms
        self._trades: deque[dict[str, Any]] = deque()
        self._decreases: deque[dict[str, Any]] = deque()
        self._next_id = 1

    def ingest(self, event: dict[str, Any], decreases: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if event.get("event_type") == "last_trade_price":
            trade = dict(event)
            trade["_correlation_id"] = self._next_id
            self._next_id += 1
            self._trades.append(trade)
        for decrease in decreases:
            row = dict(decrease)
            row["_remaining"] = Decimal(str(row["size"]))
            self._decreases.append(row)

        now_ts = int(event.get("timestamp", 0) or 0)
        oldest = now_ts - self.window_ms
        while self._trades and int(self._trades[0]["timestamp"]) < oldest:
            self._trades.popleft()
        while self._decreases and int(self._decreases[0]["timestamp"]) < oldest:
            self._decreases.popleft()

        verified: list[dict[str, Any]] = []
        used_trade_ids: set[int] = set()
        for trade in self._trades:
            expected_side = "BUY" if str(trade.get("side", "")).upper() == "SELL" else "SELL"
            candidate = next((
                decrease for decrease in self._decreases
                if decrease["_remaining"] > 0
                and str(decrease["asset_id"]) == str(trade["asset_id"])
                and Decimal(str(decrease["price"])) == Decimal(str(trade["price"]))
                and str(decrease["side"]).upper() == expected_side
                and abs(int(decrease["timestamp"]) - int(trade["timestamp"])) <= self.window_ms
            ), None)
            if candidate is None:
                continue
            matched = min(Decimal(str(trade["size"])), candidate["_remaining"])
            if matched <= 0:
                continue
            candidate["_remaining"] -= matched
            confirmed = {key: value for key, value in trade.items() if not key.startswith("_")}
            confirmed["size"] = str(matched)
            confirmed["paper_evidence"] = (
                "trade_plus_bid_decrease" if expected_side == "BUY" else "trade_plus_ask_decrease"
            )
            verified.append(confirmed)
            used_trade_ids.add(int(trade["_correlation_id"]))
        if used_trade_ids:
            self._trades = deque(
                trade for trade in self._trades if int(trade["_correlation_id"]) not in used_trade_ids
            )
        self._decreases = deque(decrease for decrease in self._decreases if decrease["_remaining"] > 0)
        return verified


def build_ws_state(
    settings: Settings,
    rows: list[dict],
    event_count: int,
    errors: int,
    reconnects: int,
    disconnects: int = 0,
    paper_engine: PaperEngine | None = None,
) -> dict:
    quote_notional = sum(
        (Decimal(quote["price"]) * Decimal(quote["size"]) for row in rows for quote in row.get("shadow_quotes", [])),
        Decimal("0"),
    )
    paper = paper_engine.summary() if paper_engine else {
        "starting_balance": str(settings.paper_balance),
        "cash": str(settings.paper_balance),
        "real_orders": 0,
    }
    paper["shadow_quote_notional"] = str(quote_notional)
    paper["within_budget"] = quote_notional <= settings.paper_balance
    return {
        "mode": settings.mode,
        "transport": "websocket",
        "live_orders_enabled": False,
        "timestamp": time.time(),
        "cycle": event_count,
        "events_total": event_count,
        "active_markets": len(rows),
        "errors_total": errors,
        "reconnects_total": reconnects,
        "disconnects_total": disconnects,
        "paper": paper,
        "markets": sorted(rows, key=lambda row: row["slug"]),
        "accounting_note": "Paper fills require a later public trade plus a same-price expected-side level decrease to consume estimated queue ahead. Real orders remain disabled.",
    }


def enforce_freshness(row: dict, feed_age_ms: float, max_feed_age_ms: float) -> None:
    stale = feed_age_ms > max_feed_age_ms
    row["stale_feed"] = stale
    if stale:
        row["shadow_quotes"] = []
        row["arb"]["executable"] = False
        row["arb"]["reason"] = "stale_feed"


def process_paper_market(
    monitor: ShadowMonitor,
    settings: Settings,
    paper: PaperEngine,
    market,
    cache: LiveBookCache,
    event: dict[str, Any],
    now_ms: int,
    verified_trades: list[dict[str, Any]] | None = None,
) -> dict:
    was_halted = paper.halted
    paper.roll_trading_day(now_ms)
    up_book = cache.book(market.up_token)
    down_book = cache.book(market.down_token)
    books = {market.up_token: up_book, market.down_token: down_book}
    feed_age = max(cache.age_ms(market.up_token, now_ms), cache.age_ms(market.down_token, now_ms))
    new_fills = []
    action = None
    if feed_age > settings.max_feed_age_ms:
        paper.on_feed_failure(market.slug)
    else:
        for trade in verified_trades or []:
            if str(trade.get("asset_id")) not in {market.up_token, market.down_token}:
                continue
            event_age = max(0.0, float(now_ms - int(trade.get("timestamp", now_ms))))
            if event_age <= settings.max_feed_age_ms:
                new_fills.extend(paper.on_trade(trade))
        action = paper.manage_unhedged(market, books, now_ms)
    up_inventory = paper.positions.get((market.slug, "Up"), None)
    down_inventory = paper.positions.get((market.slug, "Down"), None)
    row = monitor.analyze_market(
        market,
        up_book,
        down_book,
        {"transport": "websocket", "feed_age": feed_age, "local_processing": 0.0, "decision_latency": 0.0},
        up_inventory.shares if up_inventory else Decimal("0"),
        down_inventory.shares if down_inventory else Decimal("0"),
    )
    enforce_freshness(row, feed_age, settings.max_feed_age_ms)
    if row["stale_feed"]:
        rejected_quotes = 0
    else:
        recommended = [
            Quote(quote["token_id"], quote["outcome"], Decimal(quote["price"]), Decimal(quote["size"]))
            for quote in row["shadow_quotes"]
        ]
        safe_quotes = paper.filter_hedgeable_quotes(market, recommended, books)
        rejected_quotes = len(recommended) - len(safe_quotes)
        row["shadow_quotes"] = [
            {
                "token_id": quote.token_id,
                "outcome": quote.outcome,
                "price": str(quote.price),
                "size": str(quote.size),
                "post_only": True,
            }
            for quote in safe_quotes
        ]
        paper.replace_quotes(market, safe_quotes, books, now_ms)
    row["paper_event"] = {
        "new_fills": len(new_fills),
        "recovery_action": action,
        "rejected_unhedgeable_quotes": rejected_quotes,
        "halted": paper.halted,
        "durability_save_required": bool(
            new_fills or action or row["stale_feed"] or was_halted != paper.halted
        ),
    }
    return row


class WebSocketShadowRunner:
    def __init__(self, settings: Settings, client, state_path: Path):
        self.settings = settings
        self.monitor = ShadowMonitor(client, settings)
        self.state_path = state_path
        self.ledger_path = Path(os.getenv("PAPER_LEDGER_PATH", str(state_path.parent / "paper-ledger.json")))
        self.paper = PaperEngine.load(self.ledger_path, PaperConfig(
            starting_balance=settings.paper_balance,
            max_daily_loss=settings.max_daily_loss,
            max_rescue_loss=settings.max_rescue_loss,
            unhedged_timeout_ms=settings.unhedged_timeout_ms,
            rescue_cooldown_ms=settings.rescue_cooldown_ms,
            rescue_slippage_ticks=settings.rescue_slippage_ticks,
            min_rescue_edge=settings.min_rescue_edge,
            maker_arrival_latency_ms=settings.maker_arrival_latency_ms,
        ))
        self.paper.invalidate_session()
        self.paper.save(self.ledger_path)
        self.errors = 0
        self.reconnects = 0
        self.disconnects = 0
        self.event_count = 0

    def run(self) -> None:
        from websockets.sync.client import connect

        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        while True:
            markets = self.monitor.discover()
            if not markets:
                self.errors += 1
                time.sleep(1)
                continue
            by_slug = {market.slug: market for market in markets}
            token_to_slug = {
                token: market.slug
                for market in markets
                for token in (market.up_token, market.down_token)
            }
            tokens = list(token_to_slug)
            cache = LiveBookCache()
            correlator = PublicTradeCorrelator()
            rows: dict[str, dict] = {}
            last_write = 0.0
            last_log = 0.0
            last_ping = time.monotonic()
            rollover_at = min(market.end_ts for market in markets)
            try:
                with connect(WS_URL, open_timeout=10, close_timeout=3, ping_interval=None, max_size=None) as ws:
                    ws.send(json.dumps({"assets_ids": tokens, "type": "market", "custom_feature_enabled": True}))
                    while time.time() < rollover_at:
                        if time.monotonic() - last_ping >= 10:
                            ws.send("PING")
                            last_ping = time.monotonic()
                        try:
                            raw = ws.recv(timeout=RECOVERY_TIMER_SECONDS)
                        except TimeoutError:
                            events = [{"event_type": "timer", "timestamp": str(int(time.time() * 1000))}]
                        else:
                            if isinstance(raw, bytes):
                                raw = raw.decode()
                            if raw == "PONG":
                                continue
                            payload = json.loads(raw)
                            events = payload if isinstance(payload, list) else [payload]
                        for event in events:
                            processing_started = time.perf_counter()
                            now_ms = int(time.time() * 1000)
                            if event.get("event_type") == "timer":
                                affected = set(tokens)
                                verified_trades = []
                            else:
                                affected = cache.apply(event, now_ms)
                                verified_trades = correlator.ingest(event, cache.last_decreases)
                            if not affected:
                                continue
                            if event.get("event_type") != "timer":
                                self.event_count += 1
                            for slug in {token_to_slug[token] for token in affected if token in token_to_slug}:
                                market = by_slug[slug]
                                if not cache.has(market.up_token) or not cache.has(market.down_token):
                                    continue
                                row = process_paper_market(
                                    self.monitor, self.settings, self.paper, market, cache, event, now_ms,
                                    verified_trades,
                                )
                                if row["paper_event"]["durability_save_required"]:
                                    self.paper.save(self.ledger_path)
                                local_ms = round((time.perf_counter() - processing_started) * 1000, 3)
                                row["latency_ms"]["local_processing"] = local_ms
                                row["latency_ms"]["decision_latency"] = round(row["latency_ms"]["feed_age"] + local_ms, 3)
                                rows[slug] = row
                        now = time.monotonic()
                        if rows and now - last_write >= 0.1:
                            self.paper.save(self.ledger_path)
                            self._write(build_ws_state(
                                self.settings,
                                list(rows.values()),
                                self.event_count,
                                self.errors,
                                self.reconnects,
                                self.disconnects,
                                self.paper,
                            ))
                            last_write = now
                        if rows and now - last_log >= 1:
                            print(json.dumps({
                                "transport": "websocket",
                                "events": self.event_count,
                                "markets": len(rows),
                                "decision_ms": {slug.split("-")[0]: row["latency_ms"]["decision_latency"] for slug, row in rows.items()},
                                "errors": self.errors,
                            }), flush=True)
                            last_log = now
                for market in markets:
                    self.paper.on_market_rollover(market.slug)
                self.paper.save(self.ledger_path)
                self.reconnects += 1
            except Exception as exc:
                self.disconnects += 1
                for market in markets:
                    self.paper.on_feed_failure(market.slug)
                self.paper.save(self.ledger_path)
                print(json.dumps({"transport": "rest_fallback", "error": f"{type(exc).__name__}: {exc}"}), flush=True)
                fallback = self.monitor.cycle()
                self.errors += fallback["errors_total"]
                fallback["transport"] = "rest_fallback"
                fallback["disconnects_total"] = self.disconnects
                fallback["reconnects_total"] = self.reconnects
                fallback["paper"] = self.paper.summary()
                fallback["accounting_note"] = "Paper orders cancelled on WebSocket failure; unhedged inventory triggers a halt."
                self._write(fallback)
                time.sleep(1)
                self.reconnects += 1

    def _write(self, state: dict) -> None:
        temp = self.state_path.with_suffix(".tmp")
        temp.write_text(json.dumps(state, indent=2), encoding="utf-8")
        temp.replace(self.state_path)


def main() -> None:
    from .api import PolymarketPublicClient

    WebSocketShadowRunner(
        Settings.from_env(),
        PolymarketPublicClient(),
        Path(os.getenv("STATE_PATH", "state/status.json")),
    ).run()


if __name__ == "__main__":
    main()
