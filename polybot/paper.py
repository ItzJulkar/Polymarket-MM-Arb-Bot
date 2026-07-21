from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any
import json

from .core import Book, Market, Quote, crypto_taker_fee

D = Decimal
LEDGER_SCHEMA_VERSION = 1


@dataclass(frozen=True)
class PaperConfig:
    starting_balance: Decimal = D("20")
    max_daily_loss: Decimal = D("1")
    max_rescue_loss: Decimal = D("0.25")
    unhedged_timeout_ms: int = 250
    rescue_cooldown_ms: int = 5000
    rescue_slippage_ticks: int = 1
    min_rescue_edge: Decimal = D("0.02")
    maker_arrival_latency_ms: int = 100


@dataclass
class PaperOrder:
    id: str
    market_slug: str
    token_id: str
    outcome: str
    price: Decimal
    size: Decimal
    remaining: Decimal
    queue_ahead: Decimal
    placed_ms: int


@dataclass(frozen=True)
class PaperFill:
    order_id: str
    market_slug: str
    token_id: str
    outcome: str
    price: Decimal
    size: Decimal
    maker: bool
    timestamp_ms: int
    side: str = "BUY"
    fee: Decimal = D("0")
    reason: str = "maker_fill"


@dataclass
class Position:
    shares: Decimal = D("0")
    cost: Decimal = D("0")


class PaperEngine:
    def __init__(self, config: PaperConfig):
        self.config = config
        self.cash = config.starting_balance
        self.orders: dict[str, PaperOrder] = {}
        self.positions: dict[tuple[str, str], Position] = {}
        self.fills: list[PaperFill] = []
        self.realized_pnl = D("0")
        self.daily_date = ""
        self.daily_realized_pnl = D("0")
        self.completed_pairs = D("0")
        self.wins = 0
        self.losses = 0
        self.halted = False
        self.halt_reason: str | None = None
        self.unhedged_since: dict[str, int] = {}
        self.cooldown_until: dict[str, int] = {}
        self.maker_orders_placed = 0
        self.rescue_orders_placed = 0
        self._next_id = 1

    @property
    def reserved(self) -> Decimal:
        return sum((order.price * order.remaining for order in self.orders.values()), D("0"))

    def summary(self) -> dict[str, Any]:
        position_cost = sum((position.cost for position in self.positions.values()), D("0"))
        fees = sum((fill.fee for fill in self.fills), D("0"))
        return {
            "execution_model": "conservative_queue",
            "starting_balance": str(self.config.starting_balance),
            "cash": str(self.cash),
            "reserved": str(self.reserved),
            "position_cost": str(position_cost),
            "cost_basis_equity": str(self.cash + self.reserved + position_cost),
            "maker_orders_placed": self.maker_orders_placed,
            "rescue_orders_placed": self.rescue_orders_placed,
            "open_paper_orders": len(self.orders),
            "fills": len(self.fills),
            "maker_fills": sum(fill.maker for fill in self.fills),
            "taker_fills": sum(not fill.maker for fill in self.fills),
            "completed_pairs": str(self.completed_pairs),
            "wins": self.wins,
            "losses": self.losses,
            "completed_trades": self.wins + self.losses,
            "realized_pnl": str(self.realized_pnl),
            "daily_date": self.daily_date,
            "daily_realized_pnl": str(self.daily_realized_pnl),
            "fees_paid": str(fees),
            "halted": self.halted,
            "halt_reason": self.halt_reason,
            "unhedged_markets": sorted(self.unhedged_since),
            "worst_case_equity": str(self.cash + self.reserved),
            "worst_case_pnl": str(self.cash + self.reserved - self.config.starting_balance),
            "real_orders": 0,
        }

    def replace_quotes(
        self,
        market: Market,
        quotes: list[Quote],
        books: dict[str, Book],
        now_ms: int,
    ) -> None:
        if self.halted or now_ms < self.cooldown_until.get(market.slug, 0):
            return
        desired = {quote.token_id: quote for quote in quotes}
        for order_id, order in list(self.orders.items()):
            if order.market_slug != market.slug:
                continue
            quote = desired.get(order.token_id)
            if quote and order.price == quote.price and order.size == quote.size:
                desired.pop(order.token_id)
                continue
            self.cash += order.price * order.remaining
            del self.orders[order_id]
        for quote in desired.values():
            reserve = quote.price * quote.size
            if reserve > self.cash:
                continue
            queue_ahead = sum((level.size for level in books[quote.token_id].bids if level.price == quote.price), D("0"))
            order = PaperOrder(
                id=f"paper-{self._next_id}",
                market_slug=market.slug,
                token_id=quote.token_id,
                outcome=quote.outcome,
                price=quote.price,
                size=quote.size,
                remaining=quote.size,
                queue_ahead=queue_ahead,
                placed_ms=now_ms + self.config.maker_arrival_latency_ms,
            )
            self.cash -= reserve
            self.orders[order.id] = order
            self.maker_orders_placed += 1
            self._next_id += 1

    def cancel_market(self, market_slug: str) -> None:
        for order_id, order in list(self.orders.items()):
            if order.market_slug == market_slug:
                self.cash += order.price * order.remaining
                del self.orders[order_id]

    def filter_hedgeable_quotes(
        self, market: Market, quotes: list[Quote], books: dict[str, Book]
    ) -> list[Quote]:
        safe: list[Quote] = []
        slippage = market.tick * self.config.rescue_slippage_ticks
        for quote in quotes:
            opposite_token = market.down_token if quote.token_id == market.up_token else market.up_token
            hedge = self._buy(books[opposite_token], quote.size, slippage, market.tick)
            if hedge is None:
                continue
            hedge_cost, hedge_fee, _ = hedge
            rescue_edge = quote.size - quote.price * quote.size - hedge_cost - hedge_fee
            if rescue_edge >= self.config.min_rescue_edge:
                safe.append(quote)
        return safe

    def on_feed_failure(self, market_slug: str) -> None:
        self.cancel_market(market_slug)
        if market_slug in self.unhedged_since:
            self._halt("feed_failure_unhedged")

    def on_market_rollover(self, market_slug: str) -> None:
        self.cancel_market(market_slug)
        if market_slug in self.unhedged_since:
            self._halt("rollover_unhedged")

    def invalidate_session(self) -> None:
        """Discard hypothetical queue priority across process/connection gaps."""
        market_slugs = {order.market_slug for order in self.orders.values()} | set(self.unhedged_since)
        for market_slug in market_slugs:
            self.on_feed_failure(market_slug)

    def on_trade(self, event: dict[str, Any]) -> list[PaperFill]:
        if self.halted or event.get("event_type") != "last_trade_price" or str(event.get("side", "")).upper() != "SELL":
            return []
        token = str(event["asset_id"])
        trade_price = D(str(event["price"]))
        available = D(str(event["size"]))
        timestamp_ms = int(event["timestamp"])
        new_fills: list[PaperFill] = []
        for order in sorted(self.orders.values(), key=lambda value: value.placed_ms):
            if order.token_id != token or timestamp_ms <= order.placed_ms or trade_price > order.price:
                continue
            if trade_price == order.price:
                consumed_ahead = min(order.queue_ahead, available)
                order.queue_ahead -= consumed_ahead
                available -= consumed_ahead
                if available <= 0:
                    continue
                fill_size = min(order.remaining, available)
                available -= fill_size
            else:
                fill_size = order.remaining
            if fill_size <= 0:
                continue
            fill = self._record_fill(
                order, fill_size, timestamp_ms, str(event.get("paper_evidence", "uncorroborated_trade"))
            )
            new_fills.append(fill)
            if order.remaining == 0:
                del self.orders[order.id]
            self._merge_pairs(order.market_slug, timestamp_ms)
        return new_fills

    def _record_fill(
        self, order: PaperOrder, size: Decimal, timestamp_ms: int, evidence: str
    ) -> PaperFill:
        order.remaining -= size
        position = self.positions.setdefault((order.market_slug, order.outcome), Position())
        position.shares += size
        position.cost += size * order.price
        fill = PaperFill(
            order.id, order.market_slug, order.token_id, order.outcome, order.price, size,
            True, timestamp_ms, reason=evidence,
        )
        self.fills.append(fill)
        self.unhedged_since.setdefault(order.market_slug, timestamp_ms)
        return fill

    def _merge_pairs(self, market_slug: str, timestamp_ms: int) -> None:
        up = self.positions.setdefault((market_slug, "Up"), Position())
        down = self.positions.setdefault((market_slug, "Down"), Position())
        quantity = min(up.shares, down.shares)
        if quantity <= 0:
            return
        up_cost = up.cost * quantity / up.shares
        down_cost = down.cost * quantity / down.shares
        up.shares -= quantity
        down.shares -= quantity
        up.cost -= up_cost
        down.cost -= down_cost
        profit = quantity - up_cost - down_cost
        self.cash += quantity
        self.completed_pairs += quantity
        if profit > 0:
            self.wins += 1
        elif profit < 0:
            self.losses += 1
        if up.shares == 0 and down.shares == 0:
            self.unhedged_since.pop(market_slug, None)
        self._record_realized(profit, timestamp_ms)

    def manage_unhedged(self, market: Market, books: dict[str, Book], now_ms: int) -> str | None:
        started = self.unhedged_since.get(market.slug)
        if started is None or now_ms - started < self.config.unhedged_timeout_ms:
            return None
        up = self.positions.setdefault((market.slug, "Up"), Position())
        down = self.positions.setdefault((market.slug, "Down"), Position())
        if up.shares > 0 and down.shares == 0:
            held, opposite = up, "Down"
            held_token, opposite_token = market.up_token, market.down_token
        elif down.shares > 0 and up.shares == 0:
            held, opposite = down, "Up"
            held_token, opposite_token = market.down_token, market.up_token
        else:
            return None
        quantity = held.shares
        if quantity < market.min_size:
            self._halt("subminimum_inventory")
            return "halt_subminimum"
        self.cancel_market(market.slug)
        slippage = market.tick * self.config.rescue_slippage_ticks
        hedge = self._buy(books[opposite_token], quantity, slippage, market.tick)
        exit_trade = self._sell(books[held_token], quantity, slippage, market.tick)
        choices: list[tuple[str, Decimal, tuple[Decimal, Decimal, Decimal]]] = []
        if hedge is not None and hedge[0] + hedge[1] <= self.cash:
            hedge_cost, hedge_fee, hedge_vwap = hedge
            choices.append(("hedge", quantity - held.cost - hedge_cost - hedge_fee, (hedge_cost, hedge_fee, hedge_vwap)))
        if exit_trade is not None:
            exit_proceeds, exit_fee, exit_vwap = exit_trade
            choices.append(("exit", exit_proceeds - exit_fee - held.cost, (exit_proceeds, exit_fee, exit_vwap)))
        allowed = [choice for choice in choices if choice[1] >= -self.config.max_rescue_loss]
        if not allowed:
            self._halt("unrecoverable_inventory")
            return "halt"
        action, _, values = max(allowed, key=lambda choice: choice[1])
        if action == "hedge":
            cost, fee, vwap = values
            if cost + fee > self.cash:
                self._halt("insufficient_rescue_cash")
                return "halt"
            self.cash -= cost + fee
            target = self.positions.setdefault((market.slug, opposite), Position())
            target.shares += quantity
            target.cost += cost + fee
            self.fills.append(PaperFill(
                f"rescue-{self._next_id}", market.slug, opposite_token, opposite, vwap, quantity,
                False, now_ms, "BUY", fee, "unhedged_hedge",
            ))
            self.rescue_orders_placed += 1
            self._next_id += 1
            self._merge_pairs(market.slug, now_ms)
            self.cooldown_until[market.slug] = now_ms + self.config.rescue_cooldown_ms
            return "hedge"
        proceeds, fee, vwap = values
        cost = held.cost
        self.cash += proceeds - fee
        held.shares = D("0")
        held.cost = D("0")
        pnl = proceeds - fee - cost
        self.wins += int(pnl > 0)
        self.losses += int(pnl < 0)
        self.fills.append(PaperFill(
            f"rescue-{self._next_id}", market.slug, held_token, "Up" if held_token == market.up_token else "Down",
            vwap, quantity, False, now_ms, "SELL", fee, "unhedged_exit",
        ))
        self.rescue_orders_placed += 1
        self._next_id += 1
        self.unhedged_since.pop(market.slug, None)
        self.cooldown_until[market.slug] = now_ms + self.config.rescue_cooldown_ms
        self._record_realized(pnl, now_ms)
        return "exit"

    @staticmethod
    def _buy(
        book: Book, quantity: Decimal, slippage: Decimal = D("0"), min_tick: Decimal = D("0.01")
    ) -> tuple[Decimal, Decimal, Decimal] | None:
        remaining = quantity
        cost = D("0")
        fee = D("0")
        for level in book.asks:
            take = min(remaining, level.size)
            price = min(D("1") - min_tick, level.price + slippage)
            cost += take * price
            fee += crypto_taker_fee(take, price)
            remaining -= take
            if remaining == 0:
                return cost, fee, cost / quantity
        return None

    @staticmethod
    def _sell(
        book: Book, quantity: Decimal, slippage: Decimal = D("0"), min_tick: Decimal = D("0.01")
    ) -> tuple[Decimal, Decimal, Decimal] | None:
        remaining = quantity
        proceeds = D("0")
        fee = D("0")
        for level in book.bids:
            take = min(remaining, level.size)
            price = max(min_tick, level.price - slippage)
            proceeds += take * price
            fee += crypto_taker_fee(take, price)
            remaining -= take
            if remaining == 0:
                return proceeds, fee, proceeds / quantity
        return None

    @staticmethod
    def _utc_day(timestamp_ms: int) -> str:
        return datetime.fromtimestamp(timestamp_ms / 1000, tz=timezone.utc).date().isoformat()

    def roll_trading_day(self, timestamp_ms: int) -> None:
        day = self._utc_day(timestamp_ms)
        if day == self.daily_date:
            return
        self.daily_date = day
        self.daily_realized_pnl = D("0")
        if self.halt_reason == "daily_loss" and not self.unhedged_since:
            self.halted = False
            self.halt_reason = None

    def _record_realized(self, pnl: Decimal, timestamp_ms: int) -> None:
        self.roll_trading_day(timestamp_ms)
        self.realized_pnl += pnl
        self.daily_realized_pnl += pnl
        if self.daily_realized_pnl <= -self.config.max_daily_loss:
            self._halt("daily_loss")

    def _halt(self, reason: str) -> None:
        self.halted = True
        self.halt_reason = reason
        for market_slug in {order.market_slug for order in self.orders.values()}:
            self.cancel_market(market_slug)

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "schema_version": LEDGER_SCHEMA_VERSION,
            "config": self._config_payload(self.config),
            "cash": str(self.cash),
            "realized_pnl": str(self.realized_pnl),
            "daily_date": self.daily_date,
            "daily_realized_pnl": str(self.daily_realized_pnl),
            "completed_pairs": str(self.completed_pairs),
            "wins": self.wins,
            "losses": self.losses,
            "halted": self.halted,
            "halt_reason": self.halt_reason,
            "unhedged_since": self.unhedged_since,
            "cooldown_until": self.cooldown_until,
            "maker_orders_placed": self.maker_orders_placed,
            "rescue_orders_placed": self.rescue_orders_placed,
            "next_id": self._next_id,
            "orders": [self._encode(order) for order in self.orders.values()],
            "positions": [
                {"market_slug": key[0], "outcome": key[1], "shares": str(position.shares), "cost": str(position.cost)}
                for key, position in self.positions.items()
            ],
            "fills": [self._encode(fill) for fill in self.fills],
        }
        temp = path.with_suffix(".tmp")
        temp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        temp.replace(path)

    @classmethod
    def load(cls, path: Path, config: PaperConfig) -> "PaperEngine":
        if not path.exists():
            return cls(config)
        raw = json.loads(path.read_text(encoding="utf-8"))
        if raw.get("schema_version") != LEDGER_SCHEMA_VERSION:
            raise ValueError("unsupported paper ledger schema")
        if raw.get("config") != cls._config_payload(config):
            raise ValueError("paper ledger configuration mismatch")
        engine = cls(config)
        engine.cash = D(raw["cash"])
        engine.realized_pnl = D(raw["realized_pnl"])
        engine.daily_date = str(raw["daily_date"])
        engine.daily_realized_pnl = D(raw["daily_realized_pnl"])
        engine.completed_pairs = D(raw["completed_pairs"])
        engine.wins = int(raw["wins"])
        engine.losses = int(raw["losses"])
        engine.halted = bool(raw.get("halted", False))
        engine.halt_reason = raw.get("halt_reason")
        engine.unhedged_since = {key: int(value) for key, value in raw.get("unhedged_since", {}).items()}
        engine.cooldown_until = {key: int(value) for key, value in raw.get("cooldown_until", {}).items()}
        engine.maker_orders_placed = int(raw.get("maker_orders_placed", 0))
        engine.rescue_orders_placed = int(raw.get("rescue_orders_placed", 0))
        engine._next_id = int(raw["next_id"])
        engine.orders = {
            row["id"]: PaperOrder(
                id=row["id"], market_slug=row["market_slug"], token_id=row["token_id"], outcome=row["outcome"],
                price=D(row["price"]), size=D(row["size"]), remaining=D(row["remaining"]),
                queue_ahead=D(row["queue_ahead"]), placed_ms=int(row["placed_ms"]),
            )
            for row in raw["orders"]
        }
        engine.positions = {
            (row["market_slug"], row["outcome"]): Position(D(row["shares"]), D(row["cost"]))
            for row in raw["positions"]
        }
        engine.fills = [
            PaperFill(
                row["order_id"], row["market_slug"], row["token_id"], row["outcome"], D(row["price"]),
                D(row["size"]), bool(row["maker"]), int(row["timestamp_ms"]), row.get("side", "BUY"),
                D(row.get("fee", "0")), row.get("reason", "maker_fill"),
            )
            for row in raw["fills"]
        ]
        return engine

    @staticmethod
    def _encode(value: Any) -> dict[str, Any]:
        return {
            key: str(item) if isinstance(item, Decimal) else item
            for key, item in value.__dict__.items()
        }

    @staticmethod
    def _config_payload(config: PaperConfig) -> dict[str, Any]:
        return {
            key: str(value) if isinstance(value, Decimal) else value
            for key, value in config.__dict__.items()
        }
