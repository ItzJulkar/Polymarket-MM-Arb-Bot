from dataclasses import dataclass
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP
from typing import Iterable
import time

D = Decimal


@dataclass(frozen=True)
class Level:
    price: Decimal
    size: Decimal


@dataclass(frozen=True)
class Book:
    bids: tuple[Level, ...]
    asks: tuple[Level, ...]

    @property
    def best_bid(self) -> Decimal | None:
        return max((x.price for x in self.bids), default=None)

    @property
    def best_ask(self) -> Decimal | None:
        return min((x.price for x in self.asks), default=None)


@dataclass(frozen=True)
class Market:
    slug: str
    question: str
    up_token: str
    down_token: str
    tick: Decimal
    min_size: Decimal
    end_ts: float


@dataclass(frozen=True)
class TakerArbConfig:
    fee_rate: Decimal = D("0.07")
    min_net_edge: Decimal = D("0.01")


@dataclass(frozen=True)
class ArbResult:
    executable: bool
    reason: str
    shares: Decimal
    up_cost: Decimal = D("0")
    down_cost: Decimal = D("0")
    fees: Decimal = D("0")
    net_profit: Decimal = D("0")


@dataclass(frozen=True)
class QuoteConfig:
    size: Decimal = D("5")
    max_pair_cost: Decimal = D("0.97")
    max_inventory_imbalance: Decimal = D("10")
    min_seconds_to_expiry: int = 30


@dataclass(frozen=True)
class Quote:
    token_id: str
    outcome: str
    price: Decimal
    size: Decimal
    post_only: bool = True


def crypto_taker_fee(shares: Decimal, price: Decimal, fee_rate: Decimal = D("0.07")) -> Decimal:
    fee = shares * fee_rate * price * (D("1") - price)
    return fee.quantize(D("0.00001"), rounding=ROUND_HALF_UP)


def _consume(asks: Iterable[Level], shares: Decimal, fee_rate: Decimal) -> tuple[bool, Decimal, Decimal]:
    remaining = shares
    cost = D("0")
    fee = D("0")
    for level in sorted(asks, key=lambda x: x.price):
        if remaining <= 0:
            break
        take = min(remaining, level.size)
        cost += take * level.price
        fee += crypto_taker_fee(take, level.price, fee_rate)
        remaining -= take
    return remaining == 0, cost, fee


def evaluate_complete_set_arb(up: Book, down: Book, shares: Decimal, config: TakerArbConfig) -> ArbResult:
    if shares <= 0:
        return ArbResult(False, "invalid_size", shares)
    up_ok, up_cost, up_fee = _consume(up.asks, shares, config.fee_rate)
    down_ok, down_cost, down_fee = _consume(down.asks, shares, config.fee_rate)
    if not up_ok or not down_ok:
        return ArbResult(False, "insufficient_depth", shares)
    fees = up_fee + down_fee
    profit = shares - up_cost - down_cost - fees
    if profit <= config.min_net_edge:
        return ArbResult(False, "no_net_edge", shares, up_cost, down_cost, fees, profit)
    return ArbResult(True, "net_edge", shares, up_cost, down_cost, fees, profit)


def _floor_tick(value: Decimal, tick: Decimal) -> Decimal:
    return (value / tick).to_integral_value(rounding=ROUND_DOWN) * tick


def _passive_bid(book: Book, tick: Decimal) -> Decimal | None:
    if book.best_bid is None or book.best_ask is None:
        return None
    candidate = min(book.best_bid + tick, book.best_ask - tick)
    if candidate <= 0:
        return None
    return _floor_tick(candidate, tick)


def maker_quotes(
    market: Market,
    up: Book,
    down: Book,
    up_inventory: Decimal,
    down_inventory: Decimal,
    config: QuoteConfig,
    now: float | None = None,
) -> list[Quote]:
    now = time.time() if now is None else now
    if market.end_ts - now < config.min_seconds_to_expiry:
        return []
    if config.size < market.min_size:
        return []
    up_price = _passive_bid(up, market.tick)
    down_price = _passive_bid(down, market.tick)
    if up_price is None or down_price is None:
        return []

    excess = up_price + down_price - config.max_pair_cost
    while excess > 0 and up_price > market.tick and down_price > market.tick:
        if up_price >= down_price:
            up_price -= market.tick
        else:
            down_price -= market.tick
        excess = up_price + down_price - config.max_pair_cost

    quotes: list[Quote] = []
    imbalance = up_inventory - down_inventory
    if imbalance < config.max_inventory_imbalance:
        quotes.append(Quote(market.up_token, "Up", up_price, config.size))
    if imbalance > -config.max_inventory_imbalance:
        quotes.append(Quote(market.down_token, "Down", down_price, config.size))
    return quotes


def discover_slugs(
    now: int | None = None,
    symbols: tuple[str, ...] = ("btc", "eth", "xrp", "hype"),
    windows: tuple[int, ...] = (300, 900),
    lookahead: int = 1,
) -> list[str]:
    now = int(time.time()) if now is None else now
    slugs: list[str] = []
    for window in windows:
        base = now // window * window
        minutes = window // 60
        for step in range(lookahead + 1):
            start = base + step * window
            slugs.extend(f"{symbol}-updown-{minutes}m-{start}" for symbol in symbols)
    return slugs
