# Polymarket short-crypto MM + complete-set arb bot

Status: dry-run shadow monitor. Live order placement is deliberately hard-blocked.

## What it monitors

- Current BTC and ETH 5-minute Up/Down markets by default.
- Event-driven CLOB WebSocket books, with REST discovery/resync fallback.
- Both CLOB books, including depth rather than only top-of-book prices.
- Per-market server-timestamp age, local processing time and decision-latency telemetry.
- Fee-adjusted complete-set arbitrage: buy equal Up and Down shares only when the guaranteed $1 payout exceeds both VWAP costs, both taker fees and `MIN_ARB_NET`.
- Two-sided post-only maker quote recommendations, tick-aligned and capped by `MAX_PAIR_COST`.
- Expiry guard and inventory-skew design hooks.

## Accounting truth

- `shadow_quotes` are recommendations, not assumed fills.
- Maker rebates require a maker order to be taken. They are not guaranteed.
- Liquidity rewards use a separate quote-scoring system and are not treated as guaranteed P&L.
- A YES+NO opportunity is not atomic on the CLOB. Two FOK orders can leave one-leg exposure if one succeeds and the other fails.
- No P&L is fabricated from merely observing the book.

## Official mechanics used

- Crypto taker fee: `shares * 0.07 * price * (1-price)`, rounded to 5 decimals.
- Maker fee: zero.
- Crypto maker pool: currently 20% of eligible taker fees, distributed per-market based on fee-equivalent maker fills.
- Passive orders must be GTC/GTD with `postOnly=true`; crossing post-only orders are rejected.
- Immediate orders are FOK/FAK and pay taker fees.
- Tick size and minimum order size are read from market metadata.

Official sources:

- https://docs.polymarket.com/trading/fees
- https://docs.polymarket.com/market-makers/maker-rebates
- https://docs.polymarket.com/market-makers/liquidity-rewards
- https://docs.polymarket.com/trading/orders
- https://docs.polymarket.com/developers/CLOB/websocket/wss-overview

## Run

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env
.venv/bin/python -m unittest discover -s tests -v
.venv/bin/python -m polybot --once
.venv/bin/python -m polybot
```

The continuously updated status is in `state/status.json`.

## Safety gate

`MODE` must equal `dry_run`. Any other value stops startup with `LIVE TRADING IS DISABLED`.

The API key, secret, passphrase and private-looking key pasted into chat are not stored by this project. They should be rotated before any live implementation. L2 API credentials alone cannot sign orders; live trading also requires correct EIP-712 signer/funder/signature-type configuration, wallet balances/allowances, and explicit risk limits.
