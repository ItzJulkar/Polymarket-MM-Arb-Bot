from dataclasses import dataclass
from decimal import Decimal
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
import json
import os
import time

from .api import PolymarketPublicClient
from .core import (
    Market,
    QuoteConfig,
    TakerArbConfig,
    discover_slugs,
    evaluate_complete_set_arb,
    maker_quotes,
)


@dataclass(frozen=True)
class Settings:
    mode: str = "dry_run"
    symbols: tuple[str, ...] = ("btc",)
    windows: tuple[int, ...] = (300,)
    poll_seconds: float = 1.0
    discovery_seconds: float = 10.0
    arb_size: Decimal = Decimal("5")
    min_arb_net: Decimal = Decimal("0.02")
    quote_size: Decimal = Decimal("5")
    max_pair_cost: Decimal = Decimal("0.96")
    max_inventory_imbalance: Decimal = Decimal("5")
    min_seconds_to_expiry: int = 30
    workers: int = 8
    paper_balance: Decimal = Decimal("20")
    max_feed_age_ms: float = 500.0
    max_rescue_loss: Decimal = Decimal("0.25")
    max_daily_loss: Decimal = Decimal("1")
    unhedged_timeout_ms: int = 250
    rescue_cooldown_ms: int = 5000
    rescue_slippage_ticks: int = 1
    min_rescue_edge: Decimal = Decimal("0.02")
    maker_arrival_latency_ms: int = 100

    @classmethod
    def from_env(cls) -> "Settings":
        mode = os.getenv("MODE", "dry_run").strip().lower()
        if mode != "dry_run":
            raise RuntimeError("LIVE TRADING IS DISABLED: rotate exposed keys, validate paper results, and configure explicit risk approval first")
        symbols = tuple(x.strip().lower() for x in os.getenv("SYMBOLS", "btc").split(",") if x.strip())
        windows = tuple(int(x.strip()) for x in os.getenv("WINDOWS", "300").split(",") if x.strip())
        return cls(
            mode=mode,
            symbols=symbols,
            windows=windows,
            poll_seconds=float(os.getenv("POLL_SECONDS", "1.0")),
            discovery_seconds=float(os.getenv("DISCOVERY_SECONDS", "10.0")),
            arb_size=Decimal(os.getenv("ARB_SIZE", "5")),
            min_arb_net=Decimal(os.getenv("MIN_ARB_NET", "0.02")),
            quote_size=Decimal(os.getenv("QUOTE_SIZE", "5")),
            max_pair_cost=Decimal(os.getenv("MAX_PAIR_COST", "0.96")),
            max_inventory_imbalance=Decimal(os.getenv("MAX_INVENTORY_IMBALANCE", "5")),
            min_seconds_to_expiry=int(os.getenv("MIN_SECONDS_TO_EXPIRY", "30")),
            workers=int(os.getenv("WORKERS", "8")),
            paper_balance=Decimal(os.getenv("PAPER_BALANCE", "20")),
            max_feed_age_ms=float(os.getenv("MAX_FEED_AGE_MS", "500")),
            max_rescue_loss=Decimal(os.getenv("MAX_RESCUE_LOSS", "0.25")),
            max_daily_loss=Decimal(os.getenv("MAX_DAILY_LOSS", "1")),
            unhedged_timeout_ms=int(os.getenv("UNHEDGED_TIMEOUT_MS", "250")),
            rescue_cooldown_ms=int(os.getenv("RESCUE_COOLDOWN_MS", "5000")),
            rescue_slippage_ticks=int(os.getenv("RESCUE_SLIPPAGE_TICKS", "1")),
            min_rescue_edge=Decimal(os.getenv("MIN_RESCUE_EDGE", "0.02")),
            maker_arrival_latency_ms=int(os.getenv("MAKER_ARRIVAL_LATENCY_MS", "100")),
        )


class ShadowMonitor:
    def __init__(self, client: PolymarketPublicClient, settings: Settings):
        self.client = client
        self.settings = settings
        self.markets: dict[str, Market] = {}
        self.last_discovery = 0.0
        self.cycles = 0
        self.started_at = time.time()
        self.arb_opportunities = 0
        self.errors = 0

    def discover(self, now: float | None = None) -> list[Market]:
        now = time.time() if now is None else now
        slugs = discover_slugs(int(now), self.settings.symbols, self.settings.windows, lookahead=1)
        found: dict[str, Market] = {}
        with ThreadPoolExecutor(max_workers=self.settings.workers) as pool:
            futures = {pool.submit(self.client.market_by_slug, slug): slug for slug in slugs}
            for future in as_completed(futures):
                try:
                    row = future.result()
                    if not row:
                        continue
                    market, raw = row
                    start_ts = int(market.slug.rsplit("-", 1)[-1])
                    if (
                        start_ts <= now < market.end_ts
                        and raw.get("acceptingOrders") is True
                        and raw.get("closed") is False
                    ):
                        found[market.slug] = market
                except Exception:
                    self.errors += 1
        self.markets = found
        self.last_discovery = now
        return sorted(found.values(), key=lambda x: x.slug)

    def scan_market(self, market: Market) -> dict:
        scan_started = time.perf_counter()
        with ThreadPoolExecutor(max_workers=2) as pool:
            up_future = pool.submit(self._timed_book, market.up_token)
            down_future = pool.submit(self._timed_book, market.down_token)
            up, up_ms = up_future.result()
            down, down_ms = down_future.result()

        return self.analyze_market(
            market,
            up,
            down,
            {
                "transport": "rest",
                "up_book": up_ms,
                "down_book": down_ms,
                "total_scan": round((time.perf_counter() - scan_started) * 1000, 2),
            },
        )

    def analyze_market(
        self,
        market: Market,
        up,
        down,
        latency_ms: dict,
        up_inventory: Decimal = Decimal("0"),
        down_inventory: Decimal = Decimal("0"),
    ) -> dict:

        arb = evaluate_complete_set_arb(
            up,
            down,
            self.settings.arb_size,
            TakerArbConfig(min_net_edge=self.settings.min_arb_net),
        )
        quotes = maker_quotes(
            market,
            up,
            down,
            up_inventory,
            down_inventory,
            QuoteConfig(
                size=self.settings.quote_size,
                max_pair_cost=self.settings.max_pair_cost,
                max_inventory_imbalance=self.settings.max_inventory_imbalance,
                min_seconds_to_expiry=self.settings.min_seconds_to_expiry,
            ),
        )
        return {
            "slug": market.slug,
            "question": market.question,
            "seconds_to_expiry": max(0, round(market.end_ts - time.time(), 3)),
            "latency_ms": latency_ms,
            "up": {"best_bid": str(up.best_bid) if up.best_bid is not None else None, "best_ask": str(up.best_ask) if up.best_ask is not None else None},
            "down": {"best_bid": str(down.best_bid) if down.best_bid is not None else None, "best_ask": str(down.best_ask) if down.best_ask is not None else None},
            "arb": {
                "executable": arb.executable,
                "reason": arb.reason,
                "shares": str(arb.shares),
                "up_cost": str(arb.up_cost),
                "down_cost": str(arb.down_cost),
                "taker_fees": str(arb.fees),
                "net_profit": str(arb.net_profit),
            },
            "shadow_quotes": [
                {"token_id": q.token_id, "outcome": q.outcome, "price": str(q.price), "size": str(q.size), "post_only": q.post_only}
                for q in quotes
            ],
        }

    def _timed_book(self, token_id: str):
        started = time.perf_counter()
        book = self.client.book(token_id)
        return book, round((time.perf_counter() - started) * 1000, 2)

    def cycle(self) -> dict:
        started = time.time()
        if not self.markets or started - self.last_discovery >= self.settings.discovery_seconds:
            self.discover(started)
        rows = []
        with ThreadPoolExecutor(max_workers=self.settings.workers) as pool:
            futures = {pool.submit(self.scan_market, market): market.slug for market in self.markets.values()}
            for future in as_completed(futures):
                try:
                    row = future.result()
                    rows.append(row)
                    if row["arb"]["executable"]:
                        self.arb_opportunities += 1
                except Exception as exc:
                    self.errors += 1
                    rows.append({"slug": futures[future], "error": f"{type(exc).__name__}: {exc}"})
        self.cycles += 1
        quote_notional = sum(
            Decimal(quote["price"]) * Decimal(quote["size"])
            for row in rows
            for quote in row.get("shadow_quotes", [])
        )
        return {
            "mode": self.settings.mode,
            "live_orders_enabled": False,
            "timestamp": time.time(),
            "cycle": self.cycles,
            "cycle_ms": round((time.time() - started) * 1000, 2),
            "active_markets": len(self.markets),
            "arb_opportunities_total": self.arb_opportunities,
            "errors_total": self.errors,
            "paper": {
                "starting_balance": str(self.settings.paper_balance),
                "cash": str(self.settings.paper_balance),
                "real_orders": 0,
                "shadow_quote_notional": str(quote_notional),
                "within_budget": quote_notional <= self.settings.paper_balance,
            },
            "markets": sorted(rows, key=lambda x: x["slug"]),
            "accounting_note": "Shadow quotes are recommendations, not assumed fills or profit. Maker rebates require actual fills; liquidity rewards are not estimated as guaranteed income.",
        }

    def run(self, state_path: Path, once: bool = False) -> None:
        state_path.parent.mkdir(parents=True, exist_ok=True)
        while True:
            state = self.cycle()
            temp = state_path.with_suffix(".tmp")
            temp.write_text(json.dumps(state, indent=2), encoding="utf-8")
            temp.replace(state_path)
            print(json.dumps({k: state[k] for k in ("timestamp", "mode", "cycle", "cycle_ms", "active_markets", "arb_opportunities_total", "errors_total")}), flush=True)
            for row in state["markets"]:
                if row.get("arb", {}).get("executable"):
                    print(json.dumps({"ARB": row["slug"], **row["arb"]}), flush=True)
            if once:
                return
            time.sleep(self.settings.poll_seconds)
