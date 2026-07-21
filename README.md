# Polymarket BTC 5-minute MM paper execution bot

Status: conservative paper execution on real CLOB WebSocket data. Live order placement is deliberately hard-blocked.

## Current $20 profile

- BTC 5-minute Up/Down only.
- $20 persistent paper ledger.
- Five-share minimum quote size and five-share maximum one-sided inventory.
- $0.96 maximum combined maker acquisition price.
- 100 ms simulated maker-arrival delay, 250 ms one-sided recovery delay, one-tick adverse rescue slippage, $0.25 maximum rescue loss, $1 daily loss halt, and 5-second post-rescue cooldown.
- A 50 ms synthetic timer guarantees the 250 ms recovery check still runs when the market WebSocket is quiet.
- Market data older than 500 ms cancels paper orders; stale data with unhedged inventory halts the strategy.
- Stale-book cancellation runs before correlated trades are allowed to fill resting paper orders.
- WebSocket/process restarts invalidate all hypothetical queue priority; open paper orders are cancelled and persisted one-sided inventory forces a halt.
- Startup session invalidation is saved before discovery or WebSocket connection attempts.
- Trade-only events never refresh cached-book freshness; only `book` and `price_change` data can authorize quoting or rescue.
- Every halt cancels all resting paper orders and blocks subsequent fills. The $1 loss limit is tracked per UTC day, independently of lifetime P&L.
- Ledgers are schema-versioned and bound to their risk/accounting configuration; incompatible ledgers are rejected rather than silently reinterpreted.

## What is measured

- Event-driven full-depth CLOB books, with REST discovery/resync fallback.
- Tick-aligned post-only maker quotes.
- Pre-trade rejection of any quote whose full-depth, fee-adjusted, one-tick-worse complementary rescue has less than $0.02 net edge.
- Conservative queue-ahead paper fills only when a public trade is corroborated by a same-token, same-price decrease on the expected book side.
- Partial fills, inventory, opposite-leg rescue or filled-leg exit, taker fees and completed-pair merge accounting.
- Persistent maker-order, rescue-order, fill, completed-trade, win, loss, realized-P&L and worst-case-P&L counters.
- Per-market source age, local processing time and decision latency.

## Paper fill rules

A displayed quote is not automatically a fill. A paper BUY maker order can fill only when:

1. It was placed before the public trade event.
2. The event aggressor side is `SELL`.
3. The trade occurs at or through the paper bid.
4. At the same price, reported sell volume consumes the estimated queue ahead before filling the paper order.

Cancellations ahead do not improve estimated queue position, making the model intentionally pessimistic. Paper fills are simulated evidence, not real exchange fills.

## One-sided protection

After a one-sided fill, the engine stops adding to that outcome. After the current BTC market's documented 250 ms taker delay it compares full-depth, fee-adjusted alternatives:

- Buy the complementary outcome and merge a complete pair.
- Sell the filled outcome and close exposure.

It prices both routes one tick worse than displayed, then chooses the higher-P&L route only if loss is no worse than $0.25. Otherwise it cancels all paper orders and halts. Any rescue triggers a 5-second cooldown. A feed failure cancels all paper orders; feed failure while unhedged halts.

A partial maker fill below the market's five-share minimum cannot be rescued with an exact CLOB order. The simulator therefore halts and keeps that inventory unresolved instead of inventing an invalid sub-minimum rescue.

## First conservative VPS result

The initial queue-aware run without the pre-trade rescue-edge filter completed 10 paper rescues: 0 wins, 10 losses, net `-$0.90035`, then halted. One simulated rescue was also below the five-share order minimum. That losing ledger is archived as failure evidence. The result is why the positive-rescue-edge filter and sub-minimum halt now exist; it is not evidence of profitability.

## Accounting truth

- `real_orders` remains zero; live orders are disabled.
- `fills` are conservative paper fills, not real fills.
- A completed YES+NO pair is merged at $1 in paper accounting. Official market-maker inventory docs support gasless merge through the Relayer flow; a future live implementation must execute and confirm that merge.
- Maker rebates require actual maker fills and are not included in core P&L.
- Liquidity rewards are separate and are not included in core P&L.
- Taker rescue fees use `shares * 0.07 * price * (1-price)`, rounded to five decimals.

## Official sources

- https://docs.polymarket.com/developers/CLOB/websocket/market-channel
- https://docs.polymarket.com/developers/CLOB/websocket/user-channel
- https://docs.polymarket.com/developers/CLOB/orders/create-order
- https://docs.polymarket.com/developers/CLOB/orders/cancel-orders
- https://docs.polymarket.com/trading/orders
- https://docs.polymarket.com/trading/fees
- https://docs.polymarket.com/market-makers/maker-rebates
- https://docs.polymarket.com/market-makers/liquidity-rewards
- https://docs.polymarket.com/market-makers/inventory

## Run

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env
.venv/bin/python -m unittest discover -s tests -v
.venv/bin/python -m polybot.ws_monitor
```

Runtime files:

- `state/status.json`: current market and performance summary.
- `state/paper-ledger.json`: persistent paper orders, fills, positions and P&L.

## Safety gate

`MODE` must equal `dry_run`. Any other value stops startup with `LIVE TRADING IS DISABLED`.

Before live mode exists, the project still needs authenticated user-WebSocket reconciliation, order acknowledgement/cancel confirmation, heartbeat-based cancel-all, signer/funder/signature verification, collateral/allowance checks, and confirmed gasless merge execution. No wallet or API credentials belong in this repository.
