from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Any
import json
import os
import time

from .core import Book, Level
from .monitor import Settings, ShadowMonitor

WS_URL = "wss://ws-subscriptions-clob.polymarket.com/ws/market"


class LiveBookCache:
    def __init__(self):
        self._bids: dict[str, dict[Decimal, Decimal]] = {}
        self._asks: dict[str, dict[Decimal, Decimal]] = {}
        self.feed_age_ms: dict[str, float] = {}

    def apply(self, event: dict[str, Any], now_ms: int) -> set[str]:
        event_type = event.get("event_type")
        affected: set[str] = set()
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
                if size == 0:
                    book_side.pop(price, None)
                else:
                    book_side[price] = size
                affected.add(token)
        timestamp = event.get("timestamp")
        if timestamp is not None:
            age = max(0.0, float(now_ms - int(timestamp)))
            for token in affected:
                self.feed_age_ms[token] = age
        return affected

    def has(self, token: str) -> bool:
        return token in self._bids and token in self._asks

    def book(self, token: str) -> Book:
        bids = tuple(Level(price, size) for price, size in sorted(self._bids.get(token, {}).items(), reverse=True))
        asks = tuple(Level(price, size) for price, size in sorted(self._asks.get(token, {}).items()))
        return Book(bids=bids, asks=asks)

    @staticmethod
    def _levels(rows: list[dict[str, Any]]) -> dict[Decimal, Decimal]:
        return {Decimal(str(row["price"])): Decimal(str(row["size"])) for row in rows if Decimal(str(row["size"])) > 0}


def build_ws_state(
    settings: Settings,
    rows: list[dict],
    event_count: int,
    errors: int,
    reconnects: int,
    disconnects: int = 0,
) -> dict:
    quote_notional = sum(
        (Decimal(quote["price"]) * Decimal(quote["size"]) for row in rows for quote in row.get("shadow_quotes", [])),
        Decimal("0"),
    )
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
        "paper": {
            "starting_balance": str(settings.paper_balance),
            "cash": str(settings.paper_balance),
            "real_orders": 0,
            "shadow_quote_notional": str(quote_notional),
            "within_budget": quote_notional <= settings.paper_balance,
        },
        "markets": sorted(rows, key=lambda row: row["slug"]),
        "accounting_note": "WebSocket shadow quotes are recommendations, not assumed fills or profit. REST remains the reconnect/resync fallback.",
    }


def enforce_freshness(row: dict, feed_age_ms: float, max_feed_age_ms: float) -> None:
    stale = feed_age_ms > max_feed_age_ms
    row["stale_feed"] = stale
    if stale:
        row["shadow_quotes"] = []
        row["arb"]["executable"] = False
        row["arb"]["reason"] = "stale_feed"


class WebSocketShadowRunner:
    def __init__(self, settings: Settings, client, state_path: Path):
        self.settings = settings
        self.monitor = ShadowMonitor(client, settings)
        self.state_path = state_path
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
                            raw = ws.recv(timeout=1)
                        except TimeoutError:
                            continue
                        if isinstance(raw, bytes):
                            raw = raw.decode()
                        if raw == "PONG":
                            continue
                        payload = json.loads(raw)
                        events = payload if isinstance(payload, list) else [payload]
                        for event in events:
                            processing_started = time.perf_counter()
                            now_ms = int(time.time() * 1000)
                            affected = cache.apply(event, now_ms)
                            if not affected:
                                continue
                            self.event_count += 1
                            event_age = max((cache.feed_age_ms.get(token, 0.0) for token in affected), default=0.0)
                            for slug in {token_to_slug[token] for token in affected if token in token_to_slug}:
                                market = by_slug[slug]
                                if not cache.has(market.up_token) or not cache.has(market.down_token):
                                    continue
                                row = self.monitor.analyze_market(
                                    market,
                                    cache.book(market.up_token),
                                    cache.book(market.down_token),
                                    {"transport": "websocket", "feed_age": event_age, "local_processing": 0.0, "decision_latency": 0.0},
                                )
                                enforce_freshness(row, event_age, self.settings.max_feed_age_ms)
                                local_ms = round((time.perf_counter() - processing_started) * 1000, 3)
                                row["latency_ms"]["local_processing"] = local_ms
                                row["latency_ms"]["decision_latency"] = round(event_age + local_ms, 3)
                                rows[slug] = row
                        now = time.monotonic()
                        if rows and now - last_write >= 0.1:
                            self._write(build_ws_state(
                                self.settings,
                                list(rows.values()),
                                self.event_count,
                                self.errors,
                                self.reconnects,
                                self.disconnects,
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
                self.reconnects += 1
            except Exception as exc:
                self.disconnects += 1
                print(json.dumps({"transport": "rest_fallback", "error": f"{type(exc).__name__}: {exc}"}), flush=True)
                fallback = self.monitor.cycle()
                self.errors += fallback["errors_total"]
                fallback["transport"] = "rest_fallback"
                fallback["disconnects_total"] = self.disconnects
                fallback["reconnects_total"] = self.reconnects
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
