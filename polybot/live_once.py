from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal as D
from pathlib import Path
from typing import Any
import json
import math
import os
import re
import time

from .api import PolymarketPublicClient
from .core import Quote, QuoteConfig, maker_quotes
from .monitor import Settings, ShadowMonitor

ACK = "I_ACCEPT_REAL_LOSS"
HARD_MAX_NOTIONAL = D("5")
LIVE_PROBE_REVIEW_CLEAR = False
HOST = "https://clob.polymarket.com"
CHAIN_ID = 137


def require_live_probe_review_clear() -> None:
    if not LIVE_PROBE_REVIEW_CLEAR:
        raise RuntimeError("LIVE RUN DISABLED: independent lifecycle review found unresolved P0/P1 order-safety issues")


@dataclass(frozen=True)
class LiveOnceConfig:
    private_key: str
    funder: str
    signature_type: int
    max_market_notional: D = HARD_MAX_NOTIONAL
    quote_size: D = D("5")
    min_seconds_to_expiry: int = 60
    cancel_before_expiry: int = 30
    poll_seconds: float = 0.1
    market_wait_seconds: int = 600
    state_path: Path = Path("state/live-once.json")
    builder_code: str = ""

    @classmethod
    def from_env(cls) -> "LiveOnceConfig":
        if os.getenv("LIVE_ACK", "") != ACK:
            raise RuntimeError(f"LIVE_ACK must equal {ACK}")
        private_key = os.getenv("PRIVATE_KEY", "").strip()
        funder = os.getenv("FUNDER", "").strip()
        if not re.fullmatch(r"0x[0-9a-fA-F]{64}", private_key):
            raise RuntimeError("PRIVATE_KEY must be a 32-byte 0x signer key")
        if not re.fullmatch(r"0x[0-9a-fA-F]{40}", funder):
            raise RuntimeError("FUNDER must be a 20-byte 0x address")
        signature_type = int(os.getenv("SIGNATURE_TYPE", "-1"))
        if signature_type != 3:
            raise RuntimeError("this funded account was verified only with SIGNATURE_TYPE=3")
        max_notional = D(os.getenv("MAX_MARKET_NOTIONAL", "5"))
        if max_notional <= 0 or max_notional > HARD_MAX_NOTIONAL:
            raise RuntimeError("MAX_MARKET_NOTIONAL must be positive and no more than 5 USDC")
        quote_size = D(os.getenv("QUOTE_SIZE", "5"))
        if quote_size != D("5"):
            raise RuntimeError("live probe must use exactly 5 shares")
        cancel_before = int(os.getenv("LIVE_CANCEL_BEFORE_EXPIRY", "30"))
        min_expiry = int(os.getenv("LIVE_MIN_SECONDS_TO_EXPIRY", "60"))
        if cancel_before < 20 or min_expiry <= cancel_before:
            raise RuntimeError("live expiry gates are unsafe")
        return cls(
            private_key=private_key,
            funder=funder,
            signature_type=signature_type,
            max_market_notional=max_notional,
            quote_size=quote_size,
            min_seconds_to_expiry=min_expiry,
            cancel_before_expiry=cancel_before,
            poll_seconds=float(os.getenv("LIVE_POLL_SECONDS", "0.1")),
            market_wait_seconds=int(os.getenv("LIVE_MARKET_WAIT_SECONDS", "600")),
            state_path=Path(os.getenv("LIVE_STATE_PATH", "state/live-once.json")),
            builder_code=os.getenv("BUILDER_CODE", "").strip(),
        )


def choose_live_quote(quotes: list[Quote], quote_size: D, max_notional: D) -> Quote:
    eligible = [
        quote for quote in quotes
        if quote.post_only
        and quote.size == quote_size
        and quote.price > 0
        and quote.price * quote.size <= max_notional
    ]
    if not eligible:
        raise RuntimeError("no eligible post-only quote within live cap")
    return min(eligible, key=lambda quote: (quote.price * quote.size, quote.token_id))


def matched_size(order: dict[str, Any] | None) -> D:
    order = order or {}
    return D(str(order.get("size_matched", order.get("sizeMatched", "0")) or "0"))


def percentile(values: list[float], fraction: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, math.ceil(len(ordered) * fraction) - 1))
    return ordered[index]


class LiveOnceRunner:
    def __init__(self, config: LiveOnceConfig, public_client: PolymarketPublicClient | None = None):
        require_live_probe_review_clear()
        self.config = config
        self.public = public_client or PolymarketPublicClient()
        self.settings = Settings(
            symbols=("btc",), windows=(300,), quote_size=config.quote_size,
            max_pair_cost=D("0.96"), min_seconds_to_expiry=config.min_seconds_to_expiry,
        )
        self.monitor = ShadowMonitor(self.public, self.settings)
        self.client = self._authenticated_client()

    def _authenticated_client(self):
        from py_clob_client_v2 import ClobClient

        base = ClobClient(HOST, CHAIN_ID, key=self.config.private_key, use_server_time=True)
        creds = base.create_or_derive_api_key()
        return ClobClient(
            HOST,
            CHAIN_ID,
            key=self.config.private_key,
            creds=creds,
            signature_type=self.config.signature_type,
            funder=self.config.funder,
            use_server_time=True,
        )

    def readiness(self) -> dict[str, Any]:
        from py_clob_client_v2.clob_types import AssetType, BalanceAllowanceParams

        result = self.client.get_balance_allowance(BalanceAllowanceParams(
            asset_type=AssetType.COLLATERAL,
            signature_type=self.config.signature_type,
        ))
        balance_raw = int(result.get("balance", "0"))
        allowances = result.get("allowances") or {}
        ready = balance_raw >= int(self.config.max_market_notional * D("1000000")) and all(
            int(value) > 0 for value in allowances.values()
        )
        return {
            "ready": ready,
            "balance_usdc": str(D(balance_raw) / D("1000000")),
            "allowances_nonzero": sum(1 for value in allowances.values() if int(value) > 0),
            "allowance_count": len(allowances),
            "signature_type": self.config.signature_type,
            "funder": self.config.funder,
        }

    def _wait_for_market(self):
        deadline = time.time() + self.config.market_wait_seconds
        while time.time() < deadline:
            markets = self.monitor.discover()
            eligible = [
                market for market in markets
                if market.end_ts - time.time() >= self.config.min_seconds_to_expiry
            ]
            if eligible:
                return min(eligible, key=lambda market: market.end_ts)
            time.sleep(0.5)
        raise RuntimeError("no eligible BTC five-minute market appeared before timeout")

    def _safe_quote(self, market):
        books = {
            market.up_token: self.public.book(market.up_token),
            market.down_token: self.public.book(market.down_token),
        }
        quotes = maker_quotes(
            market,
            books[market.up_token],
            books[market.down_token],
            D("0"), D("0"),
            QuoteConfig(
                size=self.config.quote_size,
                max_pair_cost=D("0.96"),
                max_inventory_imbalance=D("5"),
                min_seconds_to_expiry=self.config.min_seconds_to_expiry,
            ),
        )
        return choose_live_quote(quotes, self.config.quote_size, self.config.max_market_notional)

    def _write_state(self, state: dict[str, Any]) -> None:
        path = self.config.state_path
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_suffix(".tmp")
        temp.write_text(json.dumps(state, indent=2), encoding="utf-8")
        temp.replace(path)

    def _cancel_specific(self, order_id: str, attempts: int = 3) -> tuple[Any, list[str], float]:
        from py_clob_client_v2.clob_types import OrderPayload

        started = time.perf_counter()
        errors: list[str] = []
        response: Any = None
        for attempt in range(attempts):
            try:
                response = self.client.cancel_order(OrderPayload(orderID=order_id))
                break
            except Exception as exc:
                errors.append(f"{type(exc).__name__}: {exc}")
                if attempt + 1 < attempts:
                    time.sleep(0.1)
        return response, errors, round((time.perf_counter() - started) * 1000, 3)

    def run(self) -> dict[str, Any]:
        require_live_probe_review_clear()
        from py_clob_client_v2 import OrderArgs, OrderType, PartialCreateOrderOptions
        from py_clob_client_v2.clob_types import OpenOrderParams
        from py_clob_client_v2.order_builder.constants import BUY

        readiness = self.readiness()
        if not readiness["ready"]:
            raise RuntimeError(f"live account not ready: {readiness}")
        market = self._wait_for_market()
        quote = self._safe_quote(market)
        notional = quote.price * quote.size
        if notional > self.config.max_market_notional:
            raise RuntimeError("selected order exceeds hard live cap")
        tick_size = self.client.get_tick_size(quote.token_id)
        neg_risk = self.client.get_neg_risk(quote.token_id)
        kwargs = {
            "token_id": quote.token_id,
            "price": float(quote.price),
            "size": float(quote.size),
            "side": BUY,
        }
        if re.fullmatch(r"0x[0-9a-fA-F]{64}", self.config.builder_code):
            kwargs["builder_code"] = self.config.builder_code
        heartbeat = self.client.post_heartbeat("")
        heartbeat_id = str(heartbeat.get("heartbeat_id") or heartbeat.get("heartbeatId") or "")
        last_heartbeat = time.monotonic()
        started = time.time()
        post_started = time.perf_counter()
        response = self.client.create_and_post_order(
            OrderArgs(**kwargs),
            options=PartialCreateOrderOptions(tick_size=tick_size, neg_risk=neg_risk),
            order_type=OrderType.GTC,
            post_only=True,
        )
        post_ms = round((time.perf_counter() - post_started) * 1000, 3)
        order_id = str(response.get("orderID") or response.get("order_id") or "")
        if not order_id:
            raise RuntimeError(f"live order was not acknowledged: {response}")
        state = {
            "mode": "live_once",
            "market": market.slug,
            "outcome": quote.outcome,
            "token_id": quote.token_id,
            "order_id": order_id,
            "price": str(quote.price),
            "size": str(quote.size),
            "max_notional": str(self.config.max_market_notional),
            "submitted_notional": str(notional),
            "post_only": True,
            "post_latency_ms": post_ms,
            "submitted_at": started,
            "matched_size": "0",
            "cancel_confirmed": False,
            "readiness": readiness,
        }
        poll_latencies: list[float] = []
        latest: dict[str, Any] = {}
        run_error: BaseException | None = None
        try:
            self._write_state(state)
            while time.time() < market.end_ts - self.config.cancel_before_expiry:
                now = time.monotonic()
                if now - last_heartbeat >= 5:
                    heartbeat = self.client.post_heartbeat(heartbeat_id)
                    heartbeat_id = str(heartbeat.get("heartbeat_id") or heartbeat.get("heartbeatId") or heartbeat_id)
                    last_heartbeat = now
                poll_started = time.perf_counter()
                latest = self.client.get_order(order_id)
                poll_latencies.append((time.perf_counter() - poll_started) * 1000)
                if matched_size(latest) > 0:
                    break
                time.sleep(self.config.poll_seconds)
        except BaseException as exc:
            run_error = exc
        finally:
            cancel_response, cancel_errors, cancel_ms = self._cancel_specific(order_id)
            state["cancel_latency_ms"] = cancel_ms
            state["cancel_response"] = cancel_response
            state["cancel_errors"] = cancel_errors
        try:
            remaining = self.client.get_open_orders(OpenOrderParams(id=order_id), only_first_page=True)
        except Exception as exc:
            remaining = [{"reconciliation_error": f"{type(exc).__name__}: {exc}"}]
        try:
            latest = self.client.get_order(order_id)
        except Exception as exc:
            latest = {"reconciliation_error": f"{type(exc).__name__}: {exc}"}
        state.update({
            "matched_size": str(matched_size(latest)),
            "final_order": latest,
            "cancel_confirmed": not remaining,
            "poll_count": len(poll_latencies),
            "poll_latency_ms": {
                "p50": percentile(poll_latencies, 0.50),
                "p95": percentile(poll_latencies, 0.95),
                "max": max(poll_latencies, default=None),
            },
            "finished_at": time.time(),
            "real_orders": 1,
        })
        try:
            self._write_state(state)
        except BaseException as exc:
            if run_error is None:
                run_error = exc
        if not state["cancel_confirmed"] and run_error is None:
            raise RuntimeError("specific live order cancellation could not be confirmed")
        if run_error is not None:
            raise run_error
        return state


def main() -> None:
    state = LiveOnceRunner(LiveOnceConfig.from_env()).run()
    print(json.dumps({
        "mode": state["mode"],
        "market": state["market"],
        "outcome": state["outcome"],
        "price": state["price"],
        "size": state["size"],
        "matched_size": state["matched_size"],
        "cancel_confirmed": state["cancel_confirmed"],
        "post_latency_ms": state["post_latency_ms"],
        "poll_latency_ms": state["poll_latency_ms"],
    }))


if __name__ == "__main__":
    main()
