import json
from datetime import datetime
from decimal import Decimal
from typing import Any

import requests

from .core import Book, Level, Market


GAMMA = "https://gamma-api.polymarket.com"
CLOB = "https://clob.polymarket.com"


def parse_book(payload: dict[str, Any]) -> Book:
    bids = tuple(sorted(
        (Level(Decimal(str(x["price"])), Decimal(str(x["size"]))) for x in payload.get("bids", [])),
        key=lambda x: x.price,
        reverse=True,
    ))
    asks = tuple(sorted(
        (Level(Decimal(str(x["price"])), Decimal(str(x["size"]))) for x in payload.get("asks", [])),
        key=lambda x: x.price,
    ))
    return Book(bids=bids, asks=asks)


def parse_market(payload: dict[str, Any]) -> Market:
    tokens = json.loads(payload["clobTokenIds"]) if isinstance(payload["clobTokenIds"], str) else payload["clobTokenIds"]
    outcomes = json.loads(payload.get("outcomes", '["Up", "Down"]')) if isinstance(payload.get("outcomes", []), str) else payload.get("outcomes", ["Up", "Down"])
    mapping = {str(outcome).lower(): str(token) for outcome, token in zip(outcomes, tokens)}
    end_ts = datetime.fromisoformat(payload["endDate"].replace("Z", "+00:00")).timestamp()
    return Market(
        slug=payload["slug"],
        question=payload["question"],
        up_token=mapping["up"],
        down_token=mapping["down"],
        tick=Decimal(str(payload.get("orderPriceMinTickSize", "0.01"))),
        min_size=Decimal(str(payload.get("orderMinSize", "5"))),
        end_ts=end_ts,
    )


class PolymarketPublicClient:
    def __init__(self, timeout: float = 5.0):
        self.timeout = timeout
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": "poly-mm-arb-bot/1.0"})

    def market_by_slug(self, slug: str) -> tuple[Market, dict[str, Any]] | None:
        response = self.session.get(f"{GAMMA}/markets", params={"slug": slug}, timeout=self.timeout)
        response.raise_for_status()
        rows = response.json()
        if not rows:
            return None
        raw = rows[0]
        return parse_market(raw), raw

    def book(self, token_id: str) -> Book:
        response = self.session.get(f"{CLOB}/book", params={"token_id": token_id}, timeout=self.timeout)
        response.raise_for_status()
        return parse_book(response.json())
