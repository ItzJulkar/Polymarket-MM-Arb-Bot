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

## Authentication

- Public market/order-book data requires no credentials.
- L2 API key/secret/passphrase authenticates CLOB requests but does not replace EIP-712 order signing.
- Live orders require the correct private signer plus the right `signature_type` and `funder` for the wallet type.
- Builder credentials are attribution credentials, not trading authority.
- Chat-pasted keys must be considered compromised and rotated.

## Implementation conclusion

The deployed version is deliberately a real-data shadow monitor:

1. Discover only currently active 5m/15m BTC, ETH, XRP and HYPE markets.
2. Read both outcome books and full ask depth.
3. Reject false arbitrage after VWAP and crypto taker fees.
4. Produce tick-valid, non-crossing, post-only paired quote recommendations capped by combined bid cost.
5. Stop recommending new quotes near expiry.
6. Never infer maker fills, rebates, liquidity rewards or P&L from a static order-book snapshot.
