"""One-market Polymarket-anchor quote-follow bot for predict.fun BTC 15-minute markets.

Shared idea (same as the limitless one-market bot):
- Polymarket is the anchor price source.
- One target market (the active predict.fun BTC 15-minute up/down market) is evaluated.
- The target order price must be profitable after venue fees.
- Dry-run emits intended order diagnostics only; live submission is opt-in.

predict.fun venue notes (verified against dev.predict.fun and PredictDotFun/sdk-python):
- REST base: https://api.predict.fun (mainnet, requires x-api-key) or
  https://api-testnet.predict.fun (no key needed).
- Market discovery: GET /v1/markets?marketVariant=CRYPTO_UP_DOWN&status=OPEN.
- Orderbook: GET /v1/markets/{id}/orderbook, prices quoted on the first ("Up") outcome.
- Orders: EIP-712 signed CTF exchange orders on BNB Chain (chainId 56), amounts in
  18-decimal wei, POSTed to /v1/orders with a JWT bearer token.
- JWT auth: GET /v1/auth/message -> EIP-191 personal sign -> POST /v1/auth.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import secrets
import time
from dataclasses import dataclass, replace
from decimal import Decimal, ROUND_FLOOR, getcontext
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.error import HTTPError
from urllib.parse import urlencode, urlparse
from urllib.request import Request, urlopen

import yaml

getcontext().prec = 28
CENT = Decimal("0.01")
WEI = Decimal("1000000000000000000")
ZERO_ADDRESS = "0x0000000000000000000000000000000000000000"

PREDICT_MAINNET_API = "https://api.predict.fun"
PREDICT_TESTNET_API = "https://api-testnet.predict.fun"
PREDICT_SIGNATURE_TYPE_EOA = 0
# The official SDK keeps salts below 2**31 so the backend can round-trip them
# through IEEE-754 doubles without precision loss.
PREDICT_MAX_SALT = 2_147_483_648
PREDICT_PROTOCOL_NAME = "predict.fun CTF Exchange"
PREDICT_PROTOCOL_VERSION = "1"
# SDK grid: prices are truncated to 3 significant digits of wei, quantities to 5,
# and quantities below 0.01 shares are rejected.
PREDICT_PRICE_SIGNIFICANT_DIGITS = 3
PREDICT_QUANTITY_SIGNIFICANT_DIGITS = 5
PREDICT_MIN_QUANTITY_WEI = 10**16

# Exchange (EIP-712 verifyingContract) addresses from PredictDotFun/sdk-python
# constants.py, keyed by chain id -> (is_neg_risk, is_yield_bearing).
PREDICT_EXCHANGES: Dict[int, Dict[tuple[bool, bool], str]] = {
    56: {
        (False, False): "0x8BC070BEdAB741406F4B1Eb65A72bee27894B689",
        (False, True): "0x6bEb5a40C032AFc305961162d8204CDA16DECFa5",
        (True, False): "0x365fb81bd4A24D6303cd2F19c349dE6894D8d58A",
        (True, True): "0x8A289d458f5a134bA40015085A8F50Ffb681B41d",
    },
    97: {
        (False, False): "0x2A6413639BD3d73a20ed8C95F634Ce198ABbd2d7",
        (False, True): "0x8a6B4Fa700A1e310b106E7a48bAFa29111f66e89",
        (True, False): "0xd690b2bd441bE36431F6F6639D7Ad351e7B29680",
        (True, True): "0x95D5113bc50eD201e319101bbca3e0E250662fCC",
    },
}


def D(value: Any) -> Decimal:
    return Decimal(str(value))


def floor_to_tick(value: Decimal, tick: Decimal = CENT) -> Decimal:
    if tick <= 0:
        raise ValueError("tick must be positive")
    return (value / tick).to_integral_value(rounding=ROUND_FLOOR) * tick


def optional_int(value: Any) -> Optional[int]:
    if value is None or is_placeholder(str(value)):
        return None
    return int(value)


@dataclass(frozen=True)
class PredictApiConfig:
    base_url: str
    chain_id: int


@dataclass(frozen=True)
class PredictAccountConfig:
    signing_model: str
    signature_type: int
    maker_address: str
    fee_rate_bps: Optional[int]
    predict_account: str = ""


@dataclass(frozen=True)
class MarketConfig:
    name: str
    venue: str
    target_url: str
    target_market_id: str
    target_outcome: str
    target_asset: str
    target_minutes: int
    polymarket_url: str
    polymarket_slug: str
    polymarket_series_slug: str
    polymarket_condition_id: str
    polymarket_yes_token_id: str
    polymarket_no_token_id: str
    dry_run: bool
    shares: Decimal
    min_expected_edge: Decimal
    edge_cents: Decimal
    tick_size: Decimal
    max_notional_per_order: Decimal
    quote_ttl_ms: int
    fee: Dict[str, Any]
    sample_quotes: Dict[str, Any]
    predict_api: PredictApiConfig
    predict_account: PredictAccountConfig


def load_config(path: Path) -> MarketConfig:
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    market = raw.get("market", {})
    risk = raw.get("risk", {})
    fee = raw.get("fee", {})
    sample_quotes = raw.get("sample_quotes", {})
    api = raw.get("predict_api", {}) or {}
    account = raw.get("predictfun_account", {}) or {}
    return MarketConfig(
        name=str(market.get("name", "one_market")),
        venue=str(raw.get("venue", "predictfun")).lower(),
        target_url=str(market.get("target_url", "")),
        target_market_id=str(market.get("target_market_id", "")),
        target_outcome=str(market.get("target_outcome", "up")).lower(),
        target_asset=str(market.get("target_asset", "btc")).lower(),
        target_minutes=int(market.get("target_minutes", 15)),
        polymarket_url=str(market.get("polymarket_url", "")),
        polymarket_slug=str(market.get("polymarket_slug", "")),
        polymarket_series_slug=str(market.get("polymarket_series_slug", "btc-up-or-down-15m")),
        polymarket_condition_id=str(market.get("polymarket_condition_id", "")),
        polymarket_yes_token_id=str(market.get("polymarket_yes_token_id", "")),
        polymarket_no_token_id=str(market.get("polymarket_no_token_id", "")),
        dry_run=bool(raw.get("dry_run", True)),
        shares=D(risk.get("shares", "1")),
        min_expected_edge=D(risk.get("min_expected_edge", "0.005")),
        edge_cents=D(risk.get("edge_cents", "0.01")),
        tick_size=D(risk.get("tick_size", "0.01")),
        max_notional_per_order=D(risk.get("max_notional_per_order", "5.00")),
        quote_ttl_ms=int(risk.get("quote_ttl_ms", 1000)),
        fee=fee,
        sample_quotes=sample_quotes,
        predict_api=PredictApiConfig(
            base_url=str(api.get("base_url", PREDICT_MAINNET_API)).rstrip("/"),
            chain_id=int(api.get("chain_id", 56)),
        ),
        predict_account=PredictAccountConfig(
            signing_model=str(account.get("signing_model", "eoa")).lower(),
            signature_type=int(account.get("signature_type", PREDICT_SIGNATURE_TYPE_EOA)),
            maker_address=str(account.get("maker_address", "")),
            fee_rate_bps=optional_int(account.get("fee_rate_bps")),
            predict_account=str(account.get("predict_account", "")),
        ),
    )


@dataclass(frozen=True)
class OrderbookLevel:
    price: Decimal
    size: Decimal


@dataclass(frozen=True)
class PredictOrderbook:
    market_id: str
    bids: list[OrderbookLevel]
    asks: list[OrderbookLevel]
    update_timestamp_ms: Optional[int]
    last_price: Optional[Decimal]


@dataclass(frozen=True)
class PredictMarketSnapshot:
    market: Dict[str, Any]
    up_book: PredictOrderbook


@dataclass(frozen=True)
class PolymarketOrderbook:
    token_id: str
    bids: list[OrderbookLevel]
    asks: list[OrderbookLevel]
    condition_id: str = ""
    timestamp: Optional[int] = None
    min_order_size: Optional[Decimal] = None
    tick_size: Optional[Decimal] = None


@dataclass(frozen=True)
class PolymarketMarketSnapshot:
    event: Dict[str, Any]
    market: Dict[str, Any]
    up_book: Optional[PolymarketOrderbook]
    down_book: Optional[PolymarketOrderbook]
    source: str


def predictfun_taker_fee(price: Decimal, shares: Decimal, fee_cfg: Dict[str, Any]) -> Decimal:
    base_fee_pct = D(fee_cfg.get("base_fee_pct", "0.02"))
    discount_multiplier = D(fee_cfg.get("discount_multiplier", "1.0"))
    return base_fee_pct * min(price, Decimal("1") - price) * shares * discount_multiplier


def interpolate_rate(price: Decimal, points: list[tuple[Decimal, Decimal]]) -> Decimal:
    points = sorted(points, key=lambda item: item[0])
    if price <= points[0][0]:
        return points[0][1]
    if price >= points[-1][0]:
        return points[-1][1]
    for (x0, y0), (x1, y1) in zip(points, points[1:]):
        if x0 <= price <= x1:
            ratio = (price - x0) / (x1 - x0)
            return y0 + ratio * (y1 - y0)
    return points[-1][1]


def limitless_taker_fee(price: Decimal, shares: Decimal, fee_cfg: Dict[str, Any], side: str = "buy") -> Decimal:
    market_type = str(fee_cfg.get("market_type", "clob")).lower()
    if market_type == "amm":
        return D(fee_cfg.get("amm_fee_rate", "0.004")) * price * shares

    if side == "buy":
        points = [
            (D("0.01"), D("0.0300")),
            (D("0.50"), D("0.0300")),
            (D("0.55"), D("0.0252")),
            (D("0.60"), D("0.0213")),
            (D("0.65"), D("0.0180")),
            (D("0.70"), D("0.0151")),
            (D("0.75"), D("0.0126")),
            (D("0.80"), D("0.0105")),
            (D("0.85"), D("0.0085")),
            (D("0.90"), D("0.0068")),
            (D("0.95"), D("0.0053")),
            (D("0.99"), D("0.0042")),
        ]
    else:
        points = [
            (D("0.01"), D("0.0042")),
            (D("0.05"), D("0.0060")),
            (D("0.10"), D("0.0078")),
            (D("0.20"), D("0.0111")),
            (D("0.30"), D("0.0132")),
            (D("0.40"), D("0.0144")),
            (D("0.50"), D("0.0150")),
            (D("0.60"), D("0.0144")),
            (D("0.70"), D("0.0132")),
            (D("0.80"), D("0.0111")),
            (D("0.90"), D("0.0078")),
            (D("0.95"), D("0.0060")),
            (D("0.99"), D("0.0045")),
        ]
    rate = interpolate_rate(price, points)
    return rate * price * shares


def estimate_taker_fee(venue: str, price: Decimal, shares: Decimal, fee_cfg: Dict[str, Any], side: str = "buy") -> Decimal:
    if venue == "predictfun":
        return predictfun_taker_fee(price, shares, fee_cfg)
    if venue == "limitless":
        return limitless_taker_fee(price, shares, fee_cfg, side=side)
    raise ValueError(f"unsupported venue: {venue}")


def conservative_poly_reference_bid(poly_direct_bid: Optional[Decimal], poly_opposite_ask: Optional[Decimal]) -> Decimal:
    candidates = []
    if poly_direct_bid is not None:
        candidates.append(poly_direct_bid)
    if poly_opposite_ask is not None:
        candidates.append(Decimal("1") - poly_opposite_ask)
    if not candidates:
        raise ValueError("missing Polymarket reference quotes")
    return min(candidates)


def is_placeholder(value: str) -> bool:
    return not value or value.startswith("REPLACE_WITH_") or value.startswith("AUTO_DISCOVER_")


def polymarket_slug_from_url(url: str) -> str:
    path = urlparse(url).path.rstrip("/")
    parts = [part for part in path.split("/") if part]
    if "event" in parts:
        index = parts.index("event")
        if index + 1 < len(parts):
            return parts[index + 1]
    return ""


def parse_json_field(value: Any, fallback: Any) -> Any:
    if value is None:
        return fallback
    if isinstance(value, str):
        return json.loads(value)
    return value


def _json_get(url: str, timeout: float = 10.0, headers: Optional[Dict[str, str]] = None) -> Any:
    merged = {"Accept": "application/json", "User-Agent": "poly-predictfun-one-market/0.1"}
    if headers:
        merged.update(headers)
    request = Request(url, headers=merged)
    with urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


class PredictAPIError(RuntimeError):
    def __init__(self, *, method: str, path_with_query: str, status: int, reason: str, response_body: str) -> None:
        self.method = method.upper()
        self.path_with_query = path_with_query
        self.status = status
        self.reason = reason
        self.response_body = response_body
        preview = response_body[:1000] if response_body else "<empty>"
        super().__init__(f"{self.method} {path_with_query} HTTP {status} {reason}: {preview}")


def _read_json_response(request: Request, *, timeout: float, method: str, path_with_query: str) -> Dict[str, Any]:
    try:
        with urlopen(request, timeout=timeout) as response:
            body = response.read().decode("utf-8")
            return dict(json.loads(body)) if body else {}
    except HTTPError as exc:
        response_body = exc.read().decode("utf-8", errors="replace")
        raise PredictAPIError(
            method=method,
            path_with_query=path_with_query,
            status=exc.code,
            reason=exc.reason,
            response_body=response_body,
        ) from exc


class PredictPublicClient:
    """Read-only predict.fun REST client. Mainnet requires an x-api-key header."""

    def __init__(self, base_url: str = PREDICT_MAINNET_API, api_key: str = "", timeout: float = 10.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout

    def _headers(self) -> Dict[str, str]:
        return {"x-api-key": self.api_key} if self.api_key else {}

    def get_crypto_up_down_markets(self, *, first: int = 100, status: str = "OPEN") -> list[Dict[str, Any]]:
        query = urlencode({"marketVariant": "CRYPTO_UP_DOWN", "status": status, "first": first})
        payload = _json_get(f"{self.base_url}/v1/markets?{query}", timeout=self.timeout, headers=self._headers())
        return list(payload.get("data", []))

    def get_market(self, market_id: str) -> Dict[str, Any]:
        payload = _json_get(f"{self.base_url}/v1/markets/{market_id}", timeout=self.timeout, headers=self._headers())
        return dict(payload.get("data", {}))

    def get_orderbook(self, market_id: str) -> PredictOrderbook:
        payload = _json_get(
            f"{self.base_url}/v1/markets/{market_id}/orderbook",
            timeout=self.timeout,
            headers=self._headers(),
        )
        return parse_predict_orderbook(payload)


class PredictPrivateClient:
    """Authenticated predict.fun REST client (x-api-key + JWT bearer)."""

    def __init__(self, base_url: str, api_key: str, jwt_token: str = "", timeout: float = 10.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.jwt_token = jwt_token
        self.timeout = timeout

    def _headers(self, *, with_bearer: bool = True) -> Dict[str, str]:
        headers = {"Accept": "application/json", "User-Agent": "poly-predictfun-one-market/0.1"}
        if self.api_key:
            headers["x-api-key"] = self.api_key
        if with_bearer:
            if not self.jwt_token:
                raise ValueError("missing predict.fun JWT; run predictfun-auth or set PREDICT_JWT")
            headers["Authorization"] = f"Bearer {self.jwt_token}"
        return headers

    def get_auth_message(self) -> str:
        request = Request(f"{self.base_url}/v1/auth/message", headers=self._headers(with_bearer=False), method="GET")
        payload = _read_json_response(request, timeout=self.timeout, method="GET", path_with_query="/v1/auth/message")
        return str((payload.get("data") or {}).get("message", ""))

    def authenticate(self, *, signer: str, message: str, signature: str) -> str:
        body = json.dumps({"signer": signer, "message": message, "signature": signature}, ensure_ascii=False)
        headers = {**self._headers(with_bearer=False), "Content-Type": "application/json"}
        request = Request(f"{self.base_url}/v1/auth", data=body.encode("utf-8"), headers=headers, method="POST")
        payload = _read_json_response(request, timeout=self.timeout, method="POST", path_with_query="/v1/auth")
        token = str((payload.get("data") or {}).get("token", ""))
        if not token:
            raise ValueError(f"predict.fun auth did not return a token: {payload}")
        self.jwt_token = token
        return token

    def get_json(self, path_with_query: str) -> Dict[str, Any]:
        request = Request(f"{self.base_url}{path_with_query}", headers=self._headers(), method="GET")
        return _read_json_response(request, timeout=self.timeout, method="GET", path_with_query=path_with_query)

    def post_json(self, path_with_query: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        headers = {**self._headers(), "Content-Type": "application/json"}
        request = Request(f"{self.base_url}{path_with_query}", data=body.encode("utf-8"), headers=headers, method="POST")
        return _read_json_response(request, timeout=self.timeout, method="POST", path_with_query=path_with_query)


def parse_predict_orderbook(payload: Dict[str, Any]) -> PredictOrderbook:
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload

    def levels(name: str, *, reverse: bool = False) -> list[OrderbookLevel]:
        parsed = [OrderbookLevel(price=D(item[0]), size=D(item[1])) for item in data.get(name, [])]
        return sorted(parsed, key=lambda level: level.price, reverse=reverse)

    last = data.get("lastOrderSettled") if isinstance(data.get("lastOrderSettled"), dict) else None
    return PredictOrderbook(
        market_id=str(data.get("marketId", "")),
        bids=levels("bids", reverse=True),
        asks=levels("asks"),
        update_timestamp_ms=int(data["updateTimestampMs"]) if data.get("updateTimestampMs") is not None else None,
        last_price=D(last["price"]) if last and last.get("price") is not None else None,
    )


def derive_down_orderbook(up_book: PredictOrderbook) -> PredictOrderbook:
    def invert(level: OrderbookLevel) -> OrderbookLevel:
        return OrderbookLevel(price=Decimal("1") - level.price, size=level.size)

    bids = sorted((invert(level) for level in up_book.asks), key=lambda level: level.price, reverse=True)
    asks = sorted((invert(level) for level in up_book.bids), key=lambda level: level.price)
    return PredictOrderbook(
        market_id=up_book.market_id,
        bids=bids,
        asks=asks,
        update_timestamp_ms=up_book.update_timestamp_ms,
        last_price=(Decimal("1") - up_book.last_price) if up_book.last_price is not None else None,
    )


def target_book_for_outcome(up_book: PredictOrderbook, outcome: str) -> PredictOrderbook:
    normalized = outcome.lower()
    if normalized in {"yes", "up"}:
        return up_book
    if normalized in {"no", "down"}:
        return derive_down_orderbook(up_book)
    raise ValueError(f"unsupported target_outcome: {outcome}")


def best_ask(book: PredictOrderbook) -> Optional[Decimal]:
    return book.asks[0].price if book.asks else None


# --- predict.fun market window parsing -------------------------------------
# 15-minute markets carry the window in categorySlug, e.g.
# "btc-usd-up-down-2026-04-03-04-15-15-minutes" (start in US Eastern local time)
# and the web slug form "btc-updown-15m-1782534600" (start as epoch seconds).


def nth_weekday_of_month(year: int, month: int, weekday: int, nth: int) -> int:
    first = dt.date(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    return 1 + offset + (nth - 1) * 7


def eastern_offset_hours(local_time: dt.datetime) -> int:
    # US Eastern daylight time runs from the second Sunday in March to the
    # first Sunday in November. predict.fun slugs/titles say "ET", not EST/EDT.
    start_day = nth_weekday_of_month(local_time.year, 3, 6, 2)
    end_day = nth_weekday_of_month(local_time.year, 11, 6, 1)
    dst_start = dt.datetime(local_time.year, 3, start_day, 2, 0)
    dst_end = dt.datetime(local_time.year, 11, end_day, 2, 0)
    return -4 if dst_start <= local_time < dst_end else -5


def eastern_local_to_ms(year: int, month: int, day: int, hour: int, minute: int) -> int:
    local_time = dt.datetime(year, month, day, hour, minute)
    offset = dt.timezone(dt.timedelta(hours=eastern_offset_hours(local_time)))
    return int(local_time.replace(tzinfo=offset).timestamp() * 1000)


def parse_predict_market_window(market: Dict[str, Any]) -> tuple[Optional[int], Optional[int], str]:
    """Return (start_ms, end_ms, source) for a CRYPTO_UP_DOWN market."""
    slug = str(market.get("categorySlug") or "").strip().lower()

    dated_match = re.search(r"(\d{4})-(\d{2})-(\d{2})-(\d{1,2})-(\d{2})-(\d+)-minutes$", slug)
    if dated_match:
        year, month, day, hour, minute, duration = (int(value) for value in dated_match.groups())
        start_ms = eastern_local_to_ms(year, month, day, hour, minute)
        return start_ms, start_ms + duration * 60 * 1000, "category_slug_et"

    epoch_match = re.search(r"(?:^|-)(\d{10})(?:$|-)", slug)
    if epoch_match:
        minutes_match = re.search(r"(\d+)m(?:$|-)", slug)
        duration = int(minutes_match.group(1)) if minutes_match else 15
        start_ms = int(epoch_match.group(1)) * 1000
        return start_ms, start_ms + duration * 60 * 1000, "category_slug_epoch"

    return None, None, "missing"


def predict_market_duration_minutes(market: Dict[str, Any]) -> Optional[int]:
    slug = str(market.get("categorySlug") or "").strip().lower()
    match = re.search(r"(\d+)-minutes$", slug)
    if match:
        return int(match.group(1))
    match = re.search(r"(?:^|-)(\d+)m(?:$|-)", slug)
    if match:
        return int(match.group(1))
    return None


def predict_market_matches_asset(market: Dict[str, Any], asset: str) -> bool:
    symbol = asset.lower()
    variant = market.get("variantData") or {}
    feed_symbol = str(variant.get("priceFeedSymbol", "")).lower()
    if feed_symbol.startswith(symbol):
        return True
    slug = str(market.get("categorySlug", "")).lower()
    title = str(market.get("title", "")).lower()
    return slug.startswith(f"{symbol}-") or re.search(rf"\b{re.escape(symbol)}\b", title) is not None


def select_active_predict_market(
    markets: list[Dict[str, Any]],
    *,
    asset: str,
    minutes: int,
    now_ms: Optional[int] = None,
) -> Optional[Dict[str, Any]]:
    now_ms = now_ms if now_ms is not None else int(time.time() * 1000)
    candidates: list[tuple[Optional[int], int, Dict[str, Any]]] = []
    for market in markets:
        if str(market.get("tradingStatus", "")).upper() != "OPEN":
            continue
        if str(market.get("marketVariant", "")).upper() != "CRYPTO_UP_DOWN":
            continue
        if not predict_market_matches_asset(market, asset):
            continue
        if predict_market_duration_minutes(market) != minutes:
            continue
        variant = market.get("variantData") or {}
        if variant.get("endPrice") is not None:
            continue  # window already ended, awaiting resolution
        start_ms, end_ms, _ = parse_predict_market_window(market)
        if end_ms is None or end_ms <= now_ms:
            continue
        candidates.append((start_ms, end_ms, market))

    live = [item for item in candidates if item[0] is not None and item[0] <= now_ms]
    if live:
        return min(live, key=lambda item: item[1])[2]
    return min(candidates, key=lambda item: item[1])[2] if candidates else None


def predict_outcome_entry(market: Dict[str, Any], outcome: str) -> Dict[str, Any]:
    normalized = outcome.lower()
    wanted = {"up", "yes"} if normalized in {"yes", "up"} else {"down", "no"}
    for entry in market.get("outcomes") or []:
        if str(entry.get("name", "")).lower() in wanted:
            return dict(entry)
    raise ValueError(f"predict.fun outcome not found: {outcome}")


def predict_token_for_outcome(market: Dict[str, Any], outcome: str) -> str:
    token_id = predict_outcome_entry(market, outcome).get("onChainId")
    if not token_id:
        raise ValueError(f"predict.fun market is missing onChainId for outcome: {outcome}")
    return str(token_id)


def predict_exchange_address(chain_id: int, *, is_neg_risk: bool, is_yield_bearing: bool) -> str:
    exchanges = PREDICT_EXCHANGES.get(chain_id)
    if not exchanges:
        raise ValueError(f"unsupported predict.fun chain id: {chain_id}")
    return exchanges[(is_neg_risk, is_yield_bearing)]


def predict_api_key(env_file: Path) -> str:
    return env_or_file_value("PREDICT_API_KEY", env_file)


def fetch_predict_snapshot(cfg: MarketConfig, client: Optional[PredictPublicClient] = None, *, env_file: Path = Path(".env.local")) -> PredictMarketSnapshot:
    client = client or PredictPublicClient(base_url=cfg.predict_api.base_url, api_key=predict_api_key(env_file))
    configured_id = cfg.target_market_id
    if is_placeholder(configured_id):
        configured_id = ""

    if configured_id:
        market = client.get_market(configured_id)
    else:
        market = select_active_predict_market(
            client.get_crypto_up_down_markets(),
            asset=cfg.target_asset,
            minutes=cfg.target_minutes,
        )
        if market is None:
            raise ValueError(f"no active predict.fun {cfg.target_asset.upper()} {cfg.target_minutes} min CRYPTO_UP_DOWN market found")

    up_book = client.get_orderbook(str(market["id"]))
    return PredictMarketSnapshot(market=market, up_book=up_book)


def predict_snapshot_json(cfg: MarketConfig, client: Optional[PredictPublicClient] = None, *, env_file: Path = Path(".env.local")) -> Dict[str, Any]:
    snapshot = fetch_predict_snapshot(cfg, client=client, env_file=env_file)
    market = snapshot.market
    up_book = snapshot.up_book
    down_book = derive_down_orderbook(up_book)
    target_book = target_book_for_outcome(up_book, cfg.target_outcome)
    start_ms, end_ms, window_source = parse_predict_market_window(market)
    variant = market.get("variantData") or {}

    return {
        "event_type": "predictfun_snapshot",
        "market_id": market.get("id"),
        "category_slug": market.get("categorySlug"),
        "title": market.get("title"),
        "trading_status": market.get("tradingStatus"),
        "status": market.get("status"),
        "condition_id": market.get("conditionId"),
        "is_neg_risk": market.get("isNegRisk"),
        "is_yield_bearing": market.get("isYieldBearing"),
        "fee_rate_bps": market.get("feeRateBps"),
        "price_feed_symbol": variant.get("priceFeedSymbol"),
        "start_price": variant.get("startPrice"),
        "end_price": variant.get("endPrice"),
        "window_start_ms": start_ms,
        "window_end_ms": end_ms,
        "window_source": window_source,
        "target_outcome": cfg.target_outcome,
        "up_token_id": predict_token_for_outcome(market, "up"),
        "down_token_id": predict_token_for_outcome(market, "down"),
        "up_best_bid": str(up_book.bids[0].price) if up_book.bids else None,
        "up_best_ask": str(up_book.asks[0].price) if up_book.asks else None,
        "down_best_bid": str(down_book.bids[0].price) if down_book.bids else None,
        "down_best_ask": str(down_book.asks[0].price) if down_book.asks else None,
        "target_ask": str(best_ask(target_book)) if best_ask(target_book) is not None else None,
        "book_update_timestamp_ms": up_book.update_timestamp_ms,
    }


# --- predict.fun order building ---------------------------------------------


def retain_significant_wei(value: int, significant_digits: int) -> int:
    if value == 0:
        return 0
    digits = len(str(abs(value)))
    if digits <= significant_digits:
        return value
    factor = 10 ** (digits - significant_digits)
    return (value // factor) * factor


def predict_price_wei(price: Decimal) -> int:
    if price <= 0 or price >= 1:
        raise ValueError("price must be between 0 and 1")
    raw = price * WEI
    if raw != raw.to_integral_value():
        raise ValueError(f"price {price} has more than 18 decimal places")
    price_wei = int(raw)
    if retain_significant_wei(price_wei, PREDICT_PRICE_SIGNIFICANT_DIGITS) != price_wei:
        raise ValueError(
            f"price {price} exceeds predict.fun's 3-significant-digit price grid; "
            "align it to the venue tick before building the order"
        )
    return price_wei


def predict_quantity_wei(shares: Decimal) -> int:
    if shares <= 0:
        raise ValueError("shares must be positive")
    raw = shares * WEI
    if raw != raw.to_integral_value():
        raise ValueError(f"shares {shares} has more than 18 decimal places")
    quantity_wei = int(raw)
    if quantity_wei < PREDICT_MIN_QUANTITY_WEI:
        raise ValueError("shares are below predict.fun's 0.01 minimum")
    if retain_significant_wei(quantity_wei, PREDICT_QUANTITY_SIGNIFICANT_DIGITS) != quantity_wei:
        raise ValueError(
            f"shares {shares} exceed predict.fun's 5-significant-digit quantity grid"
        )
    return quantity_wei


def predict_limit_order_amounts(side: str, price: Decimal, shares: Decimal) -> tuple[int, int]:
    """Mirror of the official SDK's get_limit_order_amounts (18-decimal wei).

    BUY: makerAmount = price * quantity / 1e18 (floor), takerAmount = quantity.
    SELL: makerAmount = quantity, takerAmount = price * quantity / 1e18 (floor).
    """
    price_wei = predict_price_wei(price)
    quantity_wei = predict_quantity_wei(shares)
    notional_wei = (price_wei * quantity_wei) // int(WEI)

    side_normalized = side.lower()
    if side_normalized == "buy":
        return notional_wei, quantity_wei
    if side_normalized == "sell":
        return quantity_wei, notional_wei
    raise ValueError(f"unsupported side: {side}")


def predict_side_code(side: str) -> int:
    if side.lower() == "buy":
        return 0
    if side.lower() == "sell":
        return 1
    raise ValueError(f"unsupported side: {side}")


def new_predict_salt() -> int:
    return secrets.randbelow(PREDICT_MAX_SALT - 1) + 1


def build_predict_order(
    *,
    maker: str,
    token_id: str,
    price: Decimal,
    shares: Decimal,
    side: str = "buy",
    signature: str = "0xSIGNATURE_REQUIRED",
    signature_type: int = PREDICT_SIGNATURE_TYPE_EOA,
    salt: Optional[int] = None,
    fee_rate_bps: int = 0,
    expiration: Optional[int] = None,
    nonce: int = 0,
    taker: str = ZERO_ADDRESS,
) -> Dict[str, Any]:
    maker_amount, taker_amount = predict_limit_order_amounts(side, price, shares)
    salt_value = salt if salt is not None else new_predict_salt()
    if not 0 < salt_value < PREDICT_MAX_SALT:
        raise ValueError(
            f"salt {salt_value} is outside the SDK-compatible 31-bit range; "
            "large salts lose precision in the backend's IEEE-754 handling"
        )
    # Take-style orders should not be valid long after the signal; default to a
    # 5-minute expiry (same horizon the SDK uses for MARKET orders).
    expiration_value = expiration if expiration is not None else int(time.time()) + 300
    return {
        "salt": str(salt_value),
        "maker": maker,
        "signer": maker,
        "taker": taker,
        "tokenId": str(token_id),
        "makerAmount": str(maker_amount),
        "takerAmount": str(taker_amount),
        "expiration": expiration_value,
        "nonce": str(nonce),
        "feeRateBps": str(fee_rate_bps),
        "side": predict_side_code(side),
        "signatureType": signature_type,
        "signature": signature,
    }


def predict_eip712_typed_data(order: Dict[str, Any], *, chain_id: int, verifying_contract: str) -> Dict[str, Any]:
    int_fields = {"salt", "tokenId", "makerAmount", "takerAmount", "expiration", "nonce", "feeRateBps", "side", "signatureType"}
    message_fields = [
        "salt",
        "maker",
        "signer",
        "taker",
        "tokenId",
        "makerAmount",
        "takerAmount",
        "expiration",
        "nonce",
        "feeRateBps",
        "side",
        "signatureType",
    ]
    return {
        "types": {
            "EIP712Domain": [
                {"name": "name", "type": "string"},
                {"name": "version", "type": "string"},
                {"name": "chainId", "type": "uint256"},
                {"name": "verifyingContract", "type": "address"},
            ],
            "Order": [
                {"name": "salt", "type": "uint256"},
                {"name": "maker", "type": "address"},
                {"name": "signer", "type": "address"},
                {"name": "taker", "type": "address"},
                {"name": "tokenId", "type": "uint256"},
                {"name": "makerAmount", "type": "uint256"},
                {"name": "takerAmount", "type": "uint256"},
                {"name": "expiration", "type": "uint256"},
                {"name": "nonce", "type": "uint256"},
                {"name": "feeRateBps", "type": "uint256"},
                {"name": "side", "type": "uint8"},
                {"name": "signatureType", "type": "uint8"},
            ],
        },
        "primaryType": "Order",
        "domain": {
            "name": PREDICT_PROTOCOL_NAME,
            "version": PREDICT_PROTOCOL_VERSION,
            "chainId": chain_id,
            "verifyingContract": verifying_contract,
        },
        "message": {
            key: (int(order[key]) if key in int_fields else order[key])
            for key in message_fields
        },
    }


def build_predict_create_order_payload(
    *,
    order: Dict[str, Any],
    price: Decimal,
    strategy: str = "LIMIT",
    is_fill_or_kill: bool = True,
    is_post_only: bool = False,
    slippage_bps: Optional[int] = None,
) -> Dict[str, Any]:
    strategy_normalized = strategy.upper()
    if strategy_normalized not in {"LIMIT", "MARKET"}:
        raise ValueError(f"unsupported strategy: {strategy}")
    if is_fill_or_kill and is_post_only:
        raise ValueError("isFillOrKill and isPostOnly are mutually exclusive")
    data: Dict[str, Any] = {
        "pricePerShare": str(predict_price_wei(price)),
        "strategy": strategy_normalized,
        "order": order,
    }
    if is_fill_or_kill:
        data["isFillOrKill"] = True
    if is_post_only:
        data["isPostOnly"] = True
    if slippage_bps is not None:
        data["slippageBps"] = str(slippage_bps)
    return {"data": data}


def build_predict_cancel_payload(order_ids: list[str]) -> Dict[str, Any]:
    ids = [str(order_id) for order_id in order_ids if str(order_id)]
    if not ids:
        raise ValueError("at least one order id is required")
    if len(ids) > 100:
        raise ValueError("predict.fun cancels at most 100 orders per request")
    return {"data": {"ids": ids}}


# --- Polymarket public side (identical logic to the limitless bot) ----------


class PolymarketPublicClient:
    def __init__(
        self,
        gamma_url: str = "https://gamma-api.polymarket.com",
        clob_url: str = "https://clob.polymarket.com",
        timeout: float = 10.0,
    ) -> None:
        self.gamma_url = gamma_url.rstrip("/")
        self.clob_url = clob_url.rstrip("/")
        self.timeout = timeout

    def get_event_by_slug(self, slug: str) -> Dict[str, Any]:
        return dict(_json_get(f"{self.gamma_url}/events/slug/{slug}", timeout=self.timeout))

    def get_events_by_series(self, series_slug: str, *, limit: int = 100) -> list[Dict[str, Any]]:
        query = urlencode(
            {
                "active": "true",
                "closed": "false",
                "limit": limit,
                "order": "endDate",
                "ascending": "true",
                "series_slug": series_slug,
            }
        )
        return list(_json_get(f"{self.gamma_url}/events?{query}", timeout=self.timeout))

    def get_orderbook(self, token_id: str) -> Optional[PolymarketOrderbook]:
        query = urlencode({"token_id": token_id})
        try:
            payload = _json_get(f"{self.clob_url}/book?{query}", timeout=self.timeout)
        except HTTPError:
            return None
        return parse_polymarket_orderbook(payload)


def parse_polymarket_orderbook(payload: Dict[str, Any]) -> PolymarketOrderbook:
    def levels(name: str, *, reverse: bool = False) -> list[OrderbookLevel]:
        parsed = [OrderbookLevel(price=D(item["price"]), size=D(item["size"])) for item in payload.get(name, [])]
        return sorted(parsed, key=lambda level: level.price, reverse=reverse)

    return PolymarketOrderbook(
        token_id=str(payload.get("asset_id", "")),
        condition_id=str(payload.get("market", "")),
        timestamp=int(payload["timestamp"]) if payload.get("timestamp") is not None else None,
        bids=levels("bids", reverse=True),
        asks=levels("asks"),
        min_order_size=D(payload["min_order_size"]) if payload.get("min_order_size") is not None else None,
        tick_size=D(payload["tick_size"]) if payload.get("tick_size") is not None else None,
    )


def first_gamma_market(event: Dict[str, Any]) -> Dict[str, Any]:
    markets = event.get("markets") or []
    if not markets:
        raise ValueError("Polymarket event has no markets")
    return dict(markets[0])


def iso_ms(value: Any) -> Optional[int]:
    if not value:
        return None
    text = str(value)
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    return int(dt.datetime.fromisoformat(text).timestamp() * 1000)


def select_active_polymarket_event(events: list[Dict[str, Any]], *, now_ms: Optional[int] = None) -> Optional[Dict[str, Any]]:
    now_ms = now_ms if now_ms is not None else int(time.time() * 1000)
    candidates = []
    for event in events:
        if event.get("closed") is True or event.get("active") is False:
            continue
        market = first_gamma_market(event)
        if market.get("acceptingOrders") is False:
            continue
        start_ms = iso_ms(event.get("startTime") or market.get("eventStartTime") or market.get("startDate"))
        end_ms = iso_ms(event.get("endDate") or market.get("endDate"))
        if end_ms is None:
            continue
        candidates.append((start_ms, end_ms, event))

    live = [item for item in candidates if item[0] is not None and item[0] <= now_ms < item[1]]
    if live:
        return min(live, key=lambda item: item[1])[2]

    future = [item for item in candidates if item[1] >= now_ms]
    return min(future, key=lambda item: item[1])[2] if future else None


def gamma_tokens(market: Dict[str, Any]) -> tuple[list[str], list[str]]:
    outcomes = [str(item).lower() for item in parse_json_field(market.get("outcomes"), [])]
    token_ids = [str(item) for item in parse_json_field(market.get("clobTokenIds"), [])]
    if len(outcomes) < 2 or len(token_ids) < 2:
        raise ValueError("Polymarket market is missing outcomes or CLOB token IDs")
    return outcomes, token_ids


def token_for_outcome(market: Dict[str, Any], outcome: str) -> str:
    outcomes, token_ids = gamma_tokens(market)
    normalized = outcome.lower()
    wanted = "up" if normalized in {"yes", "up"} else "down"
    for label, token_id in zip(outcomes, token_ids):
        if label == wanted:
            return token_id
    raise ValueError(f"Polymarket outcome token not found: {outcome}")


def fetch_polymarket_snapshot(cfg: MarketConfig, client: Optional[PolymarketPublicClient] = None) -> PolymarketMarketSnapshot:
    client = client or PolymarketPublicClient()
    configured_slug = cfg.polymarket_slug
    if is_placeholder(configured_slug):
        configured_slug = ""
    configured_slug = configured_slug or polymarket_slug_from_url(cfg.polymarket_url)

    if configured_slug:
        event = client.get_event_by_slug(configured_slug)
    else:
        events = client.get_events_by_series(cfg.polymarket_series_slug)
        event = select_active_polymarket_event(events)
        if event is None:
            raise ValueError(f"no active Polymarket event found for series {cfg.polymarket_series_slug}")

    market = first_gamma_market(event)
    outcomes, token_ids = gamma_tokens(market)
    books = {outcome: client.get_orderbook(token_id) for outcome, token_id in zip(outcomes, token_ids)}
    source = "polymarket_clob_orderbook" if books.get("up") is not None and books.get("down") is not None else "polymarket_gamma_best_bid_ask"
    return PolymarketMarketSnapshot(
        event=event,
        market=market,
        up_book=books.get("up"),
        down_book=books.get("down"),
        source=source,
    )


def book_best_bid(book: Optional[PolymarketOrderbook]) -> Optional[Decimal]:
    return book.bids[0].price if book and book.bids else None


def book_best_ask(book: Optional[PolymarketOrderbook]) -> Optional[Decimal]:
    return book.asks[0].price if book and book.asks else None


def polymarket_quote_pair(snapshot: PolymarketMarketSnapshot, target_outcome: str) -> tuple[Optional[Decimal], Optional[Decimal]]:
    normalized = target_outcome.lower()
    target_is_up = normalized in {"yes", "up"}
    direct_book = snapshot.up_book if target_is_up else snapshot.down_book
    opposite_book = snapshot.down_book if target_is_up else snapshot.up_book
    direct_bid = book_best_bid(direct_book)
    opposite_ask = book_best_ask(opposite_book)
    if direct_bid is not None and opposite_ask is not None:
        return direct_bid, opposite_ask

    market = snapshot.market
    up_best_bid = D(market["bestBid"]) if market.get("bestBid") is not None else None
    up_best_ask = D(market["bestAsk"]) if market.get("bestAsk") is not None else None
    if target_is_up:
        derived_opposite_ask = (Decimal("1") - up_best_bid) if up_best_bid is not None else None
        return up_best_bid, derived_opposite_ask

    derived_down_bid = (Decimal("1") - up_best_ask) if up_best_ask is not None else None
    return derived_down_bid, up_best_ask


def polymarket_snapshot_json(cfg: MarketConfig, client: Optional[PolymarketPublicClient] = None) -> Dict[str, Any]:
    snapshot = fetch_polymarket_snapshot(cfg, client=client)
    market = snapshot.market
    up_token_id = token_for_outcome(market, "up")
    down_token_id = token_for_outcome(market, "down")
    direct_bid, opposite_ask = polymarket_quote_pair(snapshot, cfg.target_outcome)
    return {
        "event_type": "polymarket_snapshot",
        "event_id": snapshot.event.get("id"),
        "event_slug": snapshot.event.get("slug"),
        "market_id": market.get("id"),
        "market_slug": market.get("slug"),
        "condition_id": market.get("conditionId"),
        "title": market.get("question") or snapshot.event.get("title"),
        "active": market.get("active"),
        "closed": market.get("closed"),
        "accepting_orders": market.get("acceptingOrders"),
        "start_time": snapshot.event.get("startTime") or market.get("eventStartTime"),
        "end_date": market.get("endDate") or snapshot.event.get("endDate"),
        "target_outcome": cfg.target_outcome,
        "up_token_id": up_token_id,
        "down_token_id": down_token_id,
        "up_best_bid": str(book_best_bid(snapshot.up_book)) if book_best_bid(snapshot.up_book) is not None else str(market.get("bestBid")) if market.get("bestBid") is not None else None,
        "up_best_ask": str(book_best_ask(snapshot.up_book)) if book_best_ask(snapshot.up_book) is not None else str(market.get("bestAsk")) if market.get("bestAsk") is not None else None,
        "down_best_bid": str(book_best_bid(snapshot.down_book)) if book_best_bid(snapshot.down_book) is not None else None,
        "down_best_ask": str(book_best_ask(snapshot.down_book)) if book_best_ask(snapshot.down_book) is not None else None,
        "poly_direct_target_bid": str(direct_bid) if direct_bid is not None else None,
        "poly_opposite_outcome_ask": str(opposite_ask) if opposite_ask is not None else None,
        "quote_source": snapshot.source,
    }


# --- signal evaluation -------------------------------------------------------


def max_profitable_buy_price(cfg: MarketConfig, poly_ref_bid: Decimal) -> Optional[Decimal]:
    # Search from 99c down to 1c on the venue tick grid. For a buy/take-style
    # limit, this returns the highest limit price that still preserves net edge.
    price = floor_to_tick(min(poly_ref_bid - cfg.edge_cents, Decimal("0.99")), cfg.tick_size)
    while price >= cfg.tick_size:
        fee_per_share = estimate_taker_fee(cfg.venue, price, cfg.shares, cfg.fee, side="buy") / cfg.shares
        net_edge = poly_ref_bid - price - fee_per_share
        notional = price * cfg.shares
        if net_edge >= cfg.min_expected_edge and notional <= cfg.max_notional_per_order:
            return floor_to_tick(price, cfg.tick_size)
        price -= cfg.tick_size
    return None


def evaluate_once(cfg: MarketConfig) -> Dict[str, Any]:
    quotes = cfg.sample_quotes
    poly_direct_bid = D(quotes["poly_direct_target_bid"]) if quotes.get("poly_direct_target_bid") is not None else None
    poly_opposite_ask = D(quotes["poly_opposite_outcome_ask"]) if quotes.get("poly_opposite_outcome_ask") is not None else None
    target_ask = D(quotes["target_ask"]) if quotes.get("target_ask") is not None else None

    poly_ref = conservative_poly_reference_bid(poly_direct_bid, poly_opposite_ask)
    max_price = max_profitable_buy_price(cfg, poly_ref)
    blocked_reason = None
    if target_ask is None:
        blocked_reason = "target_ask_missing"
    elif max_price is None:
        blocked_reason = "no_fee_adjusted_profitable_price"
    elif target_ask > max_price:
        blocked_reason = "target_ask_above_fee_adjusted_limit"

    order_price = max_price if max_price is not None else None
    fee = estimate_taker_fee(cfg.venue, order_price, cfg.shares, cfg.fee, side="buy") if order_price is not None else None
    net_edge_at_limit = (poly_ref - order_price - (fee / cfg.shares)) if order_price is not None else None

    result = {
        "event_type": "signal_check",
        "market_name": cfg.name,
        "venue": cfg.venue,
        "target_market_id": cfg.target_market_id,
        "target_outcome": cfg.target_outcome,
        "dry_run": cfg.dry_run,
        "poly_direct_target_bid": str(poly_direct_bid) if poly_direct_bid is not None else None,
        "poly_opposite_implied_bid": str(Decimal("1") - poly_opposite_ask) if poly_opposite_ask is not None else None,
        "poly_reference_bid": str(poly_ref),
        "target_ask": str(target_ask) if target_ask is not None else None,
        "max_fee_adjusted_buy_price": str(max_price) if max_price is not None else None,
        "estimated_taker_fee": str(fee) if fee is not None else None,
        "net_edge_at_limit": str(net_edge_at_limit) if net_edge_at_limit is not None else None,
        "min_expected_edge": str(cfg.min_expected_edge),
        "shares": str(cfg.shares),
        "quote_ttl_ms": cfg.quote_ttl_ms,
        "blocked_reason": blocked_reason,
    }
    if blocked_reason is None:
        result["event_type"] = "intended_order"
        result["side"] = "buy"
        result["price"] = str(order_price)
        result["reason"] = "fee_adjusted_target_take_limit"
    return result


def evaluate_with_public_books(
    cfg: MarketConfig,
    *,
    use_polymarket_book: bool,
    use_predict_book: bool,
    env_file: Path = Path(".env.local"),
) -> Dict[str, Any]:
    quotes = dict(cfg.sample_quotes)
    fee_cfg = dict(cfg.fee)
    extra: Dict[str, Any] = {}
    target_market_id = cfg.target_market_id
    poly_slug = cfg.polymarket_slug
    poly_condition_id = cfg.polymarket_condition_id
    poly_yes_token_id = cfg.polymarket_yes_token_id
    poly_no_token_id = cfg.polymarket_no_token_id

    if use_polymarket_book:
        poly = polymarket_snapshot_json(cfg)
        quotes["poly_direct_target_bid"] = poly["poly_direct_target_bid"]
        quotes["poly_opposite_outcome_ask"] = poly["poly_opposite_outcome_ask"]
        poly_slug = str(poly["market_slug"])
        poly_condition_id = str(poly["condition_id"])
        poly_yes_token_id = str(poly["up_token_id"])
        poly_no_token_id = str(poly["down_token_id"])
        extra.update(
            {
                "polymarket_event_slug": poly["event_slug"],
                "polymarket_market_slug": poly["market_slug"],
                "polymarket_condition_id": poly["condition_id"],
                "polymarket_yes_token_id": poly["up_token_id"],
                "polymarket_no_token_id": poly["down_token_id"],
                "polymarket_quote_source": poly["quote_source"],
                "polymarket_end_date": poly["end_date"],
            }
        )

    if use_predict_book:
        target = predict_snapshot_json(cfg, env_file=env_file)
        quotes["target_ask"] = target["target_ask"]
        target_market_id = str(target["market_id"])
        if target.get("fee_rate_bps") is not None:
            # Sign/evaluate with the venue-reported fee so the edge is conservative.
            fee_cfg["base_fee_pct"] = str(D(target["fee_rate_bps"]) / Decimal("10000"))
        extra.update(
            {
                "target_market_id": str(target["market_id"]),
                "target_category_slug": target["category_slug"],
                "target_title": target["title"],
                "target_window_start_ms": target["window_start_ms"],
                "target_window_end_ms": target["window_end_ms"],
                "target_fee_rate_bps": target["fee_rate_bps"],
                "target_is_neg_risk": target["is_neg_risk"],
                "target_is_yield_bearing": target["is_yield_bearing"],
                "target_up_token_id": target["up_token_id"],
                "target_down_token_id": target["down_token_id"],
                "target_quote_source": "predictfun_orderbook",
            }
        )

    live_cfg = replace(
        cfg,
        target_market_id=target_market_id,
        polymarket_slug=poly_slug,
        polymarket_condition_id=poly_condition_id,
        polymarket_yes_token_id=poly_yes_token_id,
        polymarket_no_token_id=poly_no_token_id,
        fee=fee_cfg,
        sample_quotes=quotes,
    )
    result = evaluate_once(live_cfg)
    result.update(extra)
    return result


# --- env/auth helpers --------------------------------------------------------


def read_json_file(path: Path) -> Dict[str, Any]:
    return dict(json.loads(path.read_text(encoding="utf-8-sig")))


def read_key_value_file(path: Path) -> Dict[str, str]:
    values: Dict[str, str] = {}
    if not path.exists():
        return values
    for raw_line in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def env_or_file_value(name: str, env_file: Path) -> str:
    file_values = read_key_value_file(env_file)
    return os.environ.get(name) or file_values.get(name) or ""


def normalize_private_key(value: str) -> str:
    if not value:
        raise ValueError("missing EOA private key")
    return value if value.startswith("0x") else f"0x{value}"


def sign_predict_typed_data_with_private_key(typed_data: Dict[str, Any], private_key: str, expected_signer: str = "") -> tuple[str, str]:
    try:
        from eth_account import Account
        from eth_account.messages import encode_typed_data
    except ImportError as exc:
        raise RuntimeError("eth-account is required for EIP-712 signing") from exc

    key = normalize_private_key(private_key)
    account = Account.from_key(key)
    if expected_signer and account.address.lower() != expected_signer.lower():
        raise ValueError(f"private key address {account.address} does not match expected signer {expected_signer}")
    signable = encode_typed_data(full_message=typed_data)
    signed = Account.sign_message(signable, account.key)
    return f"0x{signed.signature.hex()}", account.address


def sign_predict_auth_message(message: str, private_key: str) -> tuple[str, str]:
    try:
        from eth_account import Account
        from eth_account.messages import encode_defunct
    except ImportError as exc:
        raise RuntimeError("eth-account is required for auth message signing") from exc

    key = normalize_private_key(private_key)
    account = Account.from_key(key)
    signed = Account.sign_message(encode_defunct(text=message), account.key)
    return f"0x{signed.signature.hex()}", account.address


def predict_private_client_from_env(cfg: MarketConfig, env_file: Path, *, require_jwt: bool = True, auto_auth: bool = True) -> PredictPrivateClient:
    api_key = predict_api_key(env_file)
    jwt_token = env_or_file_value("PREDICT_JWT", env_file)
    client = PredictPrivateClient(base_url=cfg.predict_api.base_url, api_key=api_key, jwt_token=jwt_token)
    if require_jwt and not jwt_token and auto_auth:
        private_key = env_or_file_value("EOA_PRIVATE_KEY", env_file)
        if not private_key:
            raise ValueError("missing PREDICT_JWT and EOA_PRIVATE_KEY; cannot authenticate to predict.fun")
        message = client.get_auth_message()
        signature, signer = sign_predict_auth_message(message, private_key)
        client.authenticate(signer=signer, message=message, signature=signature)
    return client


def predict_auth_json(cfg: MarketConfig, *, env_file: Path) -> Dict[str, Any]:
    private_key = env_or_file_value("EOA_PRIVATE_KEY", env_file)
    if not private_key:
        raise ValueError(f"missing EOA_PRIVATE_KEY in environment or {env_file}")
    client = PredictPrivateClient(base_url=cfg.predict_api.base_url, api_key=predict_api_key(env_file))
    message = client.get_auth_message()
    signature, signer = sign_predict_auth_message(message, private_key)
    token = client.authenticate(signer=signer, message=message, signature=signature)
    return {
        "event_type": "predictfun_auth",
        "signer": signer,
        "jwt": token,
        "note": "store as PREDICT_JWT in your ignored env file",
    }


# --- preflight / order draft / order management ------------------------------


def predict_preflight_json(
    cfg: MarketConfig,
    *,
    env_file: Path,
    fetch_private: bool = False,
) -> Dict[str, Any]:
    checks: list[Dict[str, Any]] = []
    blocked_reasons: list[str] = []

    def check(name: str, ok: bool, detail: str, reason: str = "") -> None:
        checks.append({"name": name, "ok": ok, "detail": detail})
        if not ok:
            blocked_reasons.append(reason or name)

    account = cfg.predict_account
    check("signing_model_eoa", account.signing_model == "eoa", account.signing_model, "signing_model_not_eoa")
    check("signature_type_eoa", account.signature_type == PREDICT_SIGNATURE_TYPE_EOA, str(account.signature_type), "signature_type_not_eoa")
    check("maker_address_present", bool(account.maker_address) and not is_placeholder(account.maker_address), account.maker_address or "missing", "maker_address_missing")
    api_key = predict_api_key(env_file)
    needs_key = cfg.predict_api.base_url.rstrip("/") == PREDICT_MAINNET_API
    check("api_key_present", bool(api_key) or not needs_key, "present" if api_key else "missing (mainnet requires PREDICT_API_KEY)", "api_key_missing")
    check("chain_id_supported", cfg.predict_api.chain_id in PREDICT_EXCHANGES, str(cfg.predict_api.chain_id), "chain_id_unsupported")

    account_payload = None
    open_orders = None
    private_error = ""
    if fetch_private:
        try:
            client = predict_private_client_from_env(cfg, env_file)
            account_payload = client.get_json("/v1/account")
            orders_payload = client.get_json("/v1/orders")
            orders = orders_payload.get("data") or []
            open_orders = {
                "order_count": len(orders),
                "order_ids": [str(order.get("id", "")) for order in orders if isinstance(order, dict) and order.get("id")],
            }
            check("no_open_orders", open_orders["order_count"] == 0, f'{open_orders["order_count"]} open orders', "open_orders_present")
        except Exception as exc:
            private_error = str(exc)
            check("private_fetch", False, private_error, "private_fetch_failed")

    result = {
        "event_type": "predictfun_preflight",
        "dry_run": True,
        "ready_for_live_order": not blocked_reasons,
        "blocked_reasons": blocked_reasons,
        "base_url": cfg.predict_api.base_url,
        "chain_id": cfg.predict_api.chain_id,
        "account": {
            "signing_model": account.signing_model,
            "signature_type": account.signature_type,
            "maker_address": account.maker_address,
            "fee_rate_bps": account.fee_rate_bps,
        },
        "connected_account": account_payload,
        "open_orders": open_orders,
        "checks": checks,
        "note": "on-chain USDT allowance/ERC-1155 approvals are not checked here; set them once via the official SDK or UI",
    }
    if private_error:
        result["private_fetch_error"] = private_error
    return result


def predict_order_draft_json(
    cfg: MarketConfig,
    *,
    maker: str,
    side: str = "buy",
    strategy: str = "LIMIT",
    is_fill_or_kill: bool = True,
    price: Optional[Decimal] = None,
    shares: Optional[Decimal] = None,
    signature: str = "0xSIGNATURE_REQUIRED",
    signature_type: int = PREDICT_SIGNATURE_TYPE_EOA,
    fee_rate_bps: Optional[int] = None,
    salt: Optional[int] = None,
    expiration: Optional[int] = None,
    private_key: str = "",
    submit: bool = False,
    env_file: Path = Path(".env.local"),
) -> Dict[str, Any]:
    snapshot = fetch_predict_snapshot(cfg, env_file=env_file)
    market = snapshot.market
    evaluation = evaluate_with_public_books(cfg, use_polymarket_book=True, use_predict_book=True, env_file=env_file)
    if price is None:
        if evaluation.get("event_type") != "intended_order":
            return {
                "event_type": "predictfun_order_draft_blocked",
                "dry_run": True,
                "submitted": False,
                "blocked_reason": evaluation.get("blocked_reason") or "no_intended_order",
                "evaluation": evaluation,
            }
        price = D(evaluation["price"])

    effective_fee_bps = fee_rate_bps
    if effective_fee_bps is None:
        effective_fee_bps = cfg.predict_account.fee_rate_bps
    if effective_fee_bps is None:
        effective_fee_bps = int(market.get("feeRateBps") or 0)

    order = build_predict_order(
        maker=maker,
        token_id=predict_token_for_outcome(market, cfg.target_outcome),
        price=price,
        shares=shares or cfg.shares,
        side=side,
        signature=signature,
        signature_type=signature_type,
        salt=salt,
        fee_rate_bps=effective_fee_bps,
        expiration=expiration,
    )
    verifying_contract = predict_exchange_address(
        cfg.predict_api.chain_id,
        is_neg_risk=bool(market.get("isNegRisk")),
        is_yield_bearing=bool(market.get("isYieldBearing")),
    )
    typed_data = predict_eip712_typed_data(order, chain_id=cfg.predict_api.chain_id, verifying_contract=verifying_contract)
    signed_by = ""
    if private_key:
        order_signature, signed_by = sign_predict_typed_data_with_private_key(typed_data, private_key, expected_signer=maker)
        order["signature"] = order_signature

    payload = build_predict_create_order_payload(
        order=order,
        price=price,
        strategy=strategy,
        is_fill_or_kill=is_fill_or_kill,
    )
    result = {
        "event_type": "predictfun_order_draft",
        "dry_run": True,
        "submitted": False,
        "method": "POST",
        "path": "/v1/orders",
        "strategy": strategy.upper(),
        "is_fill_or_kill": is_fill_or_kill,
        "market_id": market.get("id"),
        "category_slug": market.get("categorySlug"),
        "target_outcome": cfg.target_outcome,
        "side": side,
        "price": str(price),
        "shares": str(shares or cfg.shares),
        "fee_rate_bps": effective_fee_bps,
        "verifying_contract": verifying_contract,
        "chain_id": cfg.predict_api.chain_id,
        "signed": bool(private_key),
        "signed_by": signed_by,
        "create_order_payload": payload,
        "eip712_typed_data": typed_data,
        "evaluation": evaluation,
    }
    if submit:
        if order.get("signature") == "0xSIGNATURE_REQUIRED":
            raise ValueError("cannot submit order without a real EIP-712 signature")
        client = predict_private_client_from_env(cfg, env_file)
        response = client.post_json("/v1/orders", payload)
        result["event_type"] = "predictfun_order_submit"
        result["dry_run"] = False
        result["submitted"] = True
        result["response"] = response
    return result


def predict_open_orders_json(cfg: MarketConfig, *, env_file: Path) -> Dict[str, Any]:
    client = predict_private_client_from_env(cfg, env_file)
    payload = client.get_json("/v1/orders")
    orders = payload.get("data") or []
    return {
        "event_type": "predictfun_open_orders",
        "order_count": len(orders),
        "orders": orders,
    }


def predict_cancel_json(cfg: MarketConfig, *, order_ids: list[str], submit: bool, env_file: Path) -> Dict[str, Any]:
    payload = build_predict_cancel_payload(order_ids)
    result: Dict[str, Any] = {
        "event_type": "predictfun_cancel",
        "dry_run": not submit,
        "submitted": submit,
        "method": "POST",
        "path": "/v1/orders/remove",
        "request_payload": payload,
        "note": "removes orders from the off-chain orderbook only; on-chain cancel is separate",
    }
    if submit:
        client = predict_private_client_from_env(cfg, env_file)
        result["response"] = client.post_json("/v1/orders/remove", payload)
    return result


# --- CLI ----------------------------------------------------------------------


def emit(result: Dict[str, Any], out: str) -> None:
    line = json.dumps(result, ensure_ascii=False)
    if out:
        out_path = Path(out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(line + "\n", encoding="utf-8")
    else:
        print(line)


def main() -> int:
    parser = argparse.ArgumentParser(description="One-market Polymarket-anchor predict.fun BTC15 starter")
    sub = parser.add_subparsers(dest="cmd", required=True)

    dry = sub.add_parser("dry-run", help="Evaluate one configured market using sample quotes")
    dry.add_argument("--config", default="config.example.yaml")
    dry.add_argument("--out", default="")
    dry.add_argument("--use-predictfun-book", action="store_true", help="Use the live predict.fun orderbook for target_ask")
    dry.add_argument("--use-polymarket-book", action="store_true", help="Use live Polymarket public quotes for reference prices")
    dry.add_argument("--env-file", default=".env.local")

    snap = sub.add_parser("predictfun-snapshot", help="Fetch the active predict.fun market and public orderbook")
    snap.add_argument("--config", default="config.example.yaml")
    snap.add_argument("--out", default="")
    snap.add_argument("--env-file", default=".env.local")

    psnap = sub.add_parser("polymarket-snapshot", help="Fetch the configured or active Polymarket event and public quotes")
    psnap.add_argument("--config", default="config.example.yaml")
    psnap.add_argument("--out", default="")

    auth = sub.add_parser("predictfun-auth", help="Sign the predict.fun auth message and print a JWT")
    auth.add_argument("--config", default="config.example.yaml")
    auth.add_argument("--out", default="")
    auth.add_argument("--env-file", default=".env.local")

    preflight = sub.add_parser("predictfun-preflight", help="Check EOA account config and optional private API state without trading")
    preflight.add_argument("--config", default="config.example.yaml")
    preflight.add_argument("--out", default="")
    preflight.add_argument("--fetch-private", action="store_true", help="Fetch /v1/account and /v1/orders using PREDICT_API_KEY + JWT")
    preflight.add_argument("--env-file", default=".env.local")

    draft = sub.add_parser("predictfun-order-draft", help="Build an unsigned predict.fun create-order payload without submitting")
    draft.add_argument("--config", default="config.example.yaml")
    draft.add_argument("--out", default="")
    draft.add_argument("--maker", default="", help="Wallet address that will sign/make the order; defaults to config predictfun_account.maker_address")
    draft.add_argument("--side", default="buy", choices=["buy", "sell"])
    draft.add_argument("--strategy", default="LIMIT", choices=["LIMIT", "MARKET"])
    draft.add_argument("--no-fok", action="store_true", help="Do not set isFillOrKill (order may rest or partially fill)")
    draft.add_argument("--price", default="", help="Optional explicit price; otherwise uses the dry-run intended order price")
    draft.add_argument("--shares", default="", help="Optional explicit share quantity; otherwise uses config risk.shares")
    draft.add_argument("--signature", default="0xSIGNATURE_REQUIRED")
    draft.add_argument("--signature-type", type=int, default=None, help="predict.fun signature type; defaults to config, 0 is EOA")
    draft.add_argument("--fee-rate-bps", type=int, default=None, help="Defaults to config predictfun_account.fee_rate_bps or the market's feeRateBps")
    draft.add_argument("--salt", type=int, default=None)
    draft.add_argument("--expiration", type=int, default=None, help="Unix seconds; defaults to now + 300")
    draft.add_argument("--sign-env", action="store_true", help="Sign the EIP-712 order with EOA_PRIVATE_KEY from env or ignored env file")
    draft.add_argument("--env-file", default=".env.local")
    draft.add_argument("--private-key-env", default="EOA_PRIVATE_KEY")
    draft.add_argument("--submit", action="store_true", help="POST the signed order to predict.fun; requires --sign-env or a real --signature")

    orders = sub.add_parser("predictfun-open-orders", help="List open predict.fun orders (requires auth)")
    orders.add_argument("--config", default="config.example.yaml")
    orders.add_argument("--out", default="")
    orders.add_argument("--env-file", default=".env.local")

    cancel = sub.add_parser("predictfun-cancel", help="Build or submit a predict.fun order removal request")
    cancel.add_argument("--config", default="config.example.yaml")
    cancel.add_argument("--out", default="")
    cancel.add_argument("--order-ids", required=True, help="Comma-separated order ids")
    cancel.add_argument("--submit", action="store_true", help="POST /v1/orders/remove using auth credentials")
    cancel.add_argument("--env-file", default=".env.local")

    fee = sub.add_parser("fee-check", help="Print estimated target taker fee")
    fee.add_argument("--venue", required=True, choices=["limitless", "predictfun"])
    fee.add_argument("--price", required=True)
    fee.add_argument("--shares", default="1")
    fee.add_argument("--side", default="buy", choices=["buy", "sell"])
    fee.add_argument("--base-fee-pct", default="0.02")
    fee.add_argument("--discount-multiplier", default="1.0")
    fee.add_argument("--market-type", default="clob")

    args = parser.parse_args()
    if args.cmd == "fee-check":
        fee_cfg = {
            "base_fee_pct": args.base_fee_pct,
            "discount_multiplier": args.discount_multiplier,
            "market_type": args.market_type,
        }
        fee_value = estimate_taker_fee(args.venue, D(args.price), D(args.shares), fee_cfg, side=args.side)
        print(json.dumps({"venue": args.venue, "price": args.price, "shares": args.shares, "side": args.side, "estimated_fee": str(fee_value)}, ensure_ascii=False))
        return 0

    cfg = load_config(Path(args.config))
    if args.cmd == "predictfun-snapshot":
        result = predict_snapshot_json(cfg, env_file=Path(args.env_file))
    elif args.cmd == "polymarket-snapshot":
        result = polymarket_snapshot_json(cfg)
    elif args.cmd == "predictfun-auth":
        result = predict_auth_json(cfg, env_file=Path(args.env_file))
    elif args.cmd == "predictfun-preflight":
        result = predict_preflight_json(cfg, env_file=Path(args.env_file), fetch_private=args.fetch_private)
    elif args.cmd == "predictfun-open-orders":
        result = predict_open_orders_json(cfg, env_file=Path(args.env_file))
    elif args.cmd == "predictfun-cancel":
        order_ids = [item.strip() for item in args.order_ids.split(",") if item.strip()]
        result = predict_cancel_json(cfg, order_ids=order_ids, submit=args.submit, env_file=Path(args.env_file))
    elif args.cmd == "predictfun-order-draft":
        maker = args.maker or cfg.predict_account.maker_address
        signature_type = args.signature_type if args.signature_type is not None else cfg.predict_account.signature_type
        if not maker or is_placeholder(maker):
            parser.error("predictfun-order-draft needs --maker or predictfun_account.maker_address in config")
        private_key = ""
        if args.sign_env:
            private_key = env_or_file_value(args.private_key_env, Path(args.env_file))
            if not private_key:
                parser.error(f"--sign-env needs {args.private_key_env} in environment or {args.env_file}")
        result = predict_order_draft_json(
            cfg,
            maker=maker,
            side=args.side,
            strategy=args.strategy,
            is_fill_or_kill=not args.no_fok,
            price=D(args.price) if args.price else None,
            shares=D(args.shares) if args.shares else None,
            signature=args.signature,
            signature_type=signature_type,
            fee_rate_bps=args.fee_rate_bps,
            salt=args.salt,
            expiration=args.expiration,
            private_key=private_key,
            submit=args.submit,
            env_file=Path(args.env_file),
        )
    elif args.use_predictfun_book or args.use_polymarket_book:
        result = evaluate_with_public_books(
            cfg,
            use_polymarket_book=args.use_polymarket_book,
            use_predict_book=args.use_predictfun_book,
            env_file=Path(args.env_file),
        )
    else:
        result = evaluate_once(cfg)

    emit(result, args.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
