# Research notes — 2026-07-21

## Maker rebates

Official source: https://docs.polymarket.com/market-makers/maker-rebates

- Eligibility requires a resting maker order to be filled by another trader.
- Paid daily in pUSD; minimum accrued payout is $1.
- Crypto currently allocates 20% of collected taker fees to the maker pool.
- Weight is calculated per filled maker order with `C * feeRate * p * (1-p)`.
- Daily share is `(maker fee-equivalent / total market fee-equivalent) * market rebate pool`.
- Competition is per market. Therefore no bot can know its final rebate from its own fill alone.

## Liquidity rewards are separate

Official source: https://docs.polymarket.com/market-makers/liquidity-rewards

- Resting qualifying orders can score without being filled.
- Scoring depends on market-specific minimum size, maximum spread, distance from an adjusted midpoint, side balance and sampled epochs.
- Rewards are paid daily and minimum payout is $1.
- This bot does not add estimated liquidity rewards to P&L because future score share/reward pool is unknown.

## Taker fees

Official source: https://docs.polymarket.com/trading/fees

- Current crypto formula: `fee = shares * 0.07 * p * (1-p)`.
- The fee is highest near p=0.50 and symmetric around 0.50.
- Fees are rounded to five decimal places.
- Makers pay no trading fee.
- Fee settings are market-specific and should be read from market metadata/CLOB market info before live trading.

## Orders and two-leg risk

Official sources:

- https://docs.polymarket.com/trading/orders
- https://docs.polymarket.com/developers/CLOB/orders/create-order

- GTC/GTD are resting limit orders. `postOnly=true` rejects an order that would cross.
- FOK must execute fully immediately or cancel; FAK may partially fill and cancel the remainder.
- Batch submission does not make two independently matched outcome orders economically atomic.
- Complete-set arbitrage must include both order-book VWAPs and both taker fees.
- If one FOK succeeds and the other fails, the bot has directional exposure. A future live version needs a strict unhedged timeout, maximum rescue loss, position reconciliation and kill switch.

## Current minimum size and bankroll — verified 2026-07-21

- Live Gamma and CLOB metadata for the current BTC and ETH 5-minute markets both returned `min_order_size=5`, `tick_size=0.01`, fee rate `0.07`, exponent `1`, and fees enabled.
- The minimum is **5 outcome-token shares**, not a universal $5 notional. Five shares cost $2.50 at price 0.50, $4.75 at 0.95, or $0.25 at 0.05.
- Read `min_order_size` and `tick_size` from every discovered market; do not assume all future markets remain at these values.
- With two markets, 5-share paired quotes and `MAX_PAIR_COST=0.96`, maximum simultaneous base quote notional is `2 * 5 * 0.96 = $9.60`.
- A conservative stress budget covering those quotes, 10-share one-sided inventory per market at 0.95, and a 0.99 emergency complement hedge including current taker fees is approximately `$48.42` before operational buffer.
- Therefore `$50` is suitable for shadow testing but tight for live two-market operation. A small live pilot should use at least `$75`; `$100` gives safer cancellation/replacement and rescue headroom. Start with one market before enabling both.

Observed endpoints:

- `GET https://clob.polymarket.com/book?token_id=...`
- `GET https://clob.polymarket.com/clob-markets/{condition_id}`

## Authentication

- Public market/order-book data requires no credentials.
- L2 API key/secret/passphrase authenticates CLOB requests but does not replace EIP-712 order signing.
- Live orders require the correct private signer plus the right `signature_type` and `funder` for the wallet type.
- Builder credentials are attribution credentials, not trading authority.
- Chat-pasted keys must be considered compromised and rotated.

## Implementation conclusion

The deployed version is deliberately a real-data shadow monitor:

1. Discover only currently active BTC and ETH 5-minute markets.
2. Initialize from REST and consume both full outcome books through the CLOB market WebSocket.
3. Reject false arbitrage after VWAP and crypto taker fees.
4. Produce tick-valid, non-crossing, post-only paired quote recommendations capped by combined bid cost.
5. Stop recommending new quotes near expiry.
6. Suppress quotes and arbitrage actions when the exchange event timestamp is more than 500 ms old.
7. Reconnect and perform a REST resync when the WebSocket disconnects.
8. Never infer maker fills, rebates, liquidity rewards or P&L from an order-book snapshot.
