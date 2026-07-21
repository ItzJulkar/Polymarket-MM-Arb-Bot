# Research notes — 2026-07-22

Only current official Polymarket documentation, live Gamma/CLOB metadata, live WebSocket payloads and official client semantics are treated as authoritative here.

## Maker rebates

Official source: https://docs.polymarket.com/market-makers/maker-rebates

- Eligibility requires a resting maker order to be filled by another trader.
- Paid daily in pUSD; minimum accrued payout is $1.
- Crypto currently allocates 20% of collected taker fees to the maker pool.
- Weight is calculated per filled maker order with `C * feeRate * p * (1-p)`.
- Daily share is `(your fee-equivalent / total market fee-equivalent) * rebate pool`.
- Competition is per market. Rebates cannot be known from one fill and are excluded from strategy edge.

## Liquidity rewards are separate

Official source: https://docs.polymarket.com/market-makers/liquidity-rewards

- Qualifying resting orders can score without filling.
- Scoring depends on market-specific minimum size, maximum spread, adjusted midpoint distance, side balance, competitors and sampled epochs.
- Single-sided liquidity can score at reduced weight in the documented midpoint range.
- Unknown future score share means rewards are excluded from core P&L.

## Fees

Official source: https://docs.polymarket.com/trading/fees

- Current crypto taker fee: `shares * 0.07 * p * (1-p)`.
- Makers pay zero trading fee.
- Fees are rounded to five decimals and are highest near p=0.50.
- Fee parameters are market-specific and must be checked before live trading.

## Orders and finality

Official sources:

- https://docs.polymarket.com/developers/CLOB/orders/create-order
- https://docs.polymarket.com/developers/CLOB/orders/get-order
- https://docs.polymarket.com/developers/CLOB/orders/cancel-orders
- https://docs.polymarket.com/developers/CLOB/websocket/user-channel

- All orders are represented as limit orders.
- GTC/GTD can rest with `postOnly=true`; a crossing post-only order is rejected.
- FOK must fill completely immediately or cancel. FAK fills available quantity and cancels the remainder.
- Post-only cannot be combined with FOK/FAK.
- Order cancellation responses include both `canceled` and `not_canceled`; absence from `canceled` is not confirmation.
- User WebSocket events provide order and trade updates including order IDs, `size_matched`, maker-order matches and trade role.
- Trade lifecycle is `MATCHED -> MINED -> CONFIRMED`, with `RETRYING` and terminal `FAILED` paths. `MATCHED` is not final settlement.
- The heartbeat safety endpoint cancels all open orders if a valid heartbeat is not received within the documented timeout window (10 seconds plus buffer).
- Batch submission does not make two outcome orders economically atomic.

## Public market WebSocket and paper fills

Official source: https://docs.polymarket.com/developers/CLOB/websocket/market-channel

- `book` supplies full snapshots.
- `price_change` supplies incremental level size updates; size zero removes a level.
- `last_trade_price` supplies `asset_id`, aggressor `side`, `price`, `size`, `timestamp` and fee metadata.
- `custom_feature_enabled=true` adds best-bid/ask and market lifecycle messages.
- A live 25-second BTC 5-minute probe on 2026-07-22 observed 372 book events, 9,981 price changes, 385 best-bid/ask events and 185 last-trade events with the documented fields.

Conservative paper-fill rule:

1. Place a hypothetical post-only BUY after a book snapshot.
2. Record all public quantity at the same price as queue ahead.
3. Ignore prior events and BUY-aggressor trades.
4. For a later SELL-aggressor trade at the quote, consume queue ahead before filling.
5. Because official docs do not explicitly define `last_trade_price.side` as aggressor side, require a same-token, same-price decrease on the expected bid side within 5 ms before using the public trade as fill evidence.
6. For a later correlated SELL trade through the quote, the paper order is treated as consumed because actual higher bids had to be crossed first.
7. Cancellations ahead never reduce estimated queue, intentionally underestimating fills.

This is stronger than “price touched,” but remains a model rather than proof of real queue priority.

## Complete sets and capital recycling

Official sources:

- https://docs.polymarket.com/developers/CTF/merge
- https://docs.polymarket.com/market-makers/inventory

- One YES plus one NO can be merged for $1 pUSD.
- Official market-maker inventory flow supports gasless split/merge/redeem through the Relayer Client.
- The paper ledger merges completed pairs immediately and records the pair edge as realized.
- A future live implementation must submit and confirm the merge; paper accounting does not prove that implementation exists.

## Current minimum and $20 profile

- Current BTC 5-minute metadata reports `min_order_size=5` shares and `tick_size=0.01`.
- Five shares are not $5 notional: at 0.50 they cost $2.50; at 0.95 they cost $4.75.
- BTC-only paired maker reserve at `5 * 0.96` is at most $4.80.
- Maximum one-sided inventory is reduced to five shares.
- Conservative one-market stress estimate: $4.80 paired reserve + $4.75 one-sided inventory + $4.95 emergency complement + approximately $0.00347 extreme-price fee = approximately $14.50347, leaving about $5.49653 from $20.
- BTC and ETH simultaneous operation remains disabled for this bankroll.

## Implemented risk policy

- BTC 5-minute only.
- Persistent $20 paper ledger.
- 500 ms dynamic source-age cutoff.
- 30-second new-quote expiry cutoff.
- 100 ms simulated maker-arrival delay.
- 250 ms one-sided recovery timing, matching current live BTC 5-minute `itode=true` metadata.
- 50 ms receive timeout/timer cadence so quiet markets cannot postpone the 250 ms recovery check to the stale-feed boundary.
- Reject every maker quote unless a full-depth complementary rescue, including taker fee and one adverse tick, retains at least $0.02 net edge at quote time.
- Full-depth, fee-adjusted comparison between complementary hedge and filled-leg exit, with one tick of mandatory adverse slippage.
- $0.25 maximum loss per rescue.
- $1 realized daily-loss halt.
- Five-second cooldown after rescue.
- Feed failure cancels all paper orders; feed failure while unhedged halts.
- Freshness is enforced before maker-fill processing, so stale depth cannot generate a paper fill on its way to cancellation.
- Process restart cancels every persisted paper order because queue priority cannot survive an observation gap; persisted one-sided inventory forces a halt.
- Restart invalidation is persisted immediately, before market discovery.
- Public trades have separate timestamps and never make stale cached depth fresh.
- All halt paths cancel resting paper orders and block later fills; the loss halt uses UTC-day realized P&L rather than lifetime net P&L.
- Ledger schema and risk/accounting configuration must match exactly on load.
- Maker orders, rescue orders, partial fills, completed pairs, wins, losses, fees, realized P&L and worst-case P&L are separate counters.
- Real orders remain hard-disabled in the paper daemon. A separate one-order live probe is isolated from this strategy.

## First VPS paper result and model correction

The first queue-aware deployment before the rescue-edge entry filter processed 74,316 events and produced:

- 200 maker orders placed.
- 10 maker fills and 10 taker rescues.
- 10 completed trades: 0 wins, 10 losses.
- `-$0.90035` realized P&L and `$0.32385` taker fees.
- Automatic halt; zero real orders.

This rejects the naïve strategy as configured. It also exposed a 2.14-share partial maker fill. Because current metadata requires a five-share minimum order, an exact 2.14-share CLOB rescue would be invalid. The model now halts with unresolved inventory on any sub-minimum partial fill rather than crediting a fake rescue. The losing ledger is archived on the VPS.

## One-order live execution probe

On 2026-07-22 the isolated five-share, post-only, maximum-$5 probe successfully completed signer/funder authentication and pre-trade readiness:

- Signature type 3 resolved the funded deposit wallet.
- Collateral balance reported exactly $20 USDC.
- All three CLOB collateral allowances were non-zero.
- There were zero pre-existing open orders.
- The runner reached the real `POST /order` submission call for the next BTC five-minute market.
- Polymarket rejected the submission with HTTP 403: `Trading restricted in your region`.
- Post-rejection reconciliation reported zero open orders and the unchanged $20 balance. No order was accepted and no funds moved.

The repository does not bypass or disguise Polymarket's regional restriction. A subsequent independent lifecycle review found the probe unsafe to leave runnable: no replay/concurrency guard, unknown-ack cleanup gaps, account-wide heartbeat side effects, deadline/cancel-response weaknesses, and incomplete fill reconciliation. The public runner is therefore hard-disabled before any SDK/order call pending correction and re-review.

## Remaining blockers before full two-sided live MM

1. Implement authenticated user-WebSocket reconciliation and idempotent processing across MATCHED/MINED/CONFIRMED/FAILED updates.
2. Implement paired-order atomic risk management and exact partial-fill hedging; the isolated probe intentionally places only one directional order.
3. Implement and confirm gasless merge transactions.
4. Run the conservative paper engine long enough to report meaningful completed trades, one-sided incidents, net P&L and drawdown.
5. Do not enable the full market-making loop unless evidence shows positive net performance without counting unknown rewards.
