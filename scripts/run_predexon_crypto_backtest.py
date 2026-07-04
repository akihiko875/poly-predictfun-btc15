#!/usr/bin/env python3
from __future__ import annotations

import argparse
import csv
import datetime as dt
import hashlib
import json
import os
import re
import sys
import time
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


BASE_URL = "https://api.predexon.com"
ROOT = Path(__file__).resolve().parents[1]
DEFAULT_REPORT_DIR = ROOT / "reports" / "backtest"
DEFAULT_LOG_DIR = ROOT / "logs" / "backtest"
DEFAULT_CACHE_DIR = DEFAULT_REPORT_DIR / "predexon_backtest_cache"

ASSET_ALIASES: Dict[str, Tuple[str, ...]] = {
    "btc": ("btc", "bitcoin"),
    "eth": ("eth", "ethereum", "ether"),
    "sol": ("sol", "solana"),
    "xrp": ("xrp", "ripple"),
    "doge": ("doge", "dogecoin"),
    "bnb": ("bnb", "binance"),
    "hype": ("hype", "hyperliquid"),
}

TIMEFRAME_ALIASES: Dict[str, Tuple[str, ...]] = {
    "15m": ("15m", "15 min", "15-min", "15 minute", "15-minute", "15 minutes", "minutes 15"),
    "1h": ("1h", "1 h", "1hr", "1 hr", "1 hour", "1-hour", "hourly", "60 min", "60 minutes", "minutes 60"),
}

MONTHS: Dict[str, int] = {
    "january": 1,
    "february": 2,
    "march": 3,
    "april": 4,
    "may": 5,
    "june": 6,
    "july": 7,
    "august": 8,
    "september": 9,
    "october": 10,
    "november": 11,
    "december": 12,
}


@dataclass(frozen=True)
class PolyMarket:
    asset: str
    timeframe: str
    title: str
    condition_id: str
    market_slug: str
    up_token_id: str
    down_token_id: str
    start_ms: Optional[int]
    end_ms: int
    winning_side: Optional[str]
    raw: Dict[str, Any]


@dataclass(frozen=True)
class TargetMarket:
    venue: str
    key: str
    title: str
    asset: str
    timeframe: str
    end_ms: int
    end_source: str
    yes_side: str
    yes_winner: bool
    raw: Dict[str, Any]


@dataclass(frozen=True)
class OrderbookPoint:
    timestamp_ms: int
    bid: Optional[Decimal]
    bid_size: Decimal
    ask: Optional[Decimal]
    ask_size: Decimal


def decimal_value(value: Any) -> Optional[Decimal]:
    if value is None:
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None


def parse_time_ms(value: Any) -> Optional[int]:
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        number = int(value)
        return number if number > 10_000_000_000 else number * 1000
    text = str(value).strip()
    if not text:
        return None
    if text.isdigit():
        number = int(text)
        return number if number > 10_000_000_000 else number * 1000
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return int(parsed.timestamp() * 1000)


def iso_from_ms(value: Optional[int]) -> Optional[str]:
    if value is None:
        return None
    return dt.datetime.fromtimestamp(value / 1000, tz=dt.timezone.utc).isoformat()


def csv_items(value: str) -> List[str]:
    return [item.strip().lower() for item in str(value or "").split(",") if item.strip()]


def text_blob(market: Dict[str, Any]) -> str:
    pieces: List[str] = []
    for key in ("title", "description", "market_slug", "event_slug", "status", "market_variant"):
        if market.get(key):
            pieces.append(str(market[key]))
    for key in ("categories", "tags"):
        raw = market.get(key)
        if isinstance(raw, list):
            pieces.extend(str(item) for item in raw)
    for outcome in market.get("outcomes") or []:
        if isinstance(outcome, dict) and outcome.get("label"):
            pieces.append(str(outcome["label"]))
    return " ".join(pieces).lower().replace("_", " ").replace("-", " ")


def text_contains_alias(blob: str, alias: str) -> bool:
    cleaned = alias.lower().replace("-", " ")
    if len(cleaned) <= 4 and cleaned.isalnum():
        return re.search(rf"(?<![a-z0-9]){re.escape(cleaned)}(?![a-z0-9])", blob) is not None
    return cleaned in blob


def infer_asset(market: Dict[str, Any], allowed: Sequence[str]) -> Optional[str]:
    direct = str(market.get("asset") or "").strip().lower()
    if direct in allowed:
        return direct
    blob = text_blob(market)
    for asset in allowed:
        if any(text_contains_alias(blob, alias) for alias in ASSET_ALIASES.get(asset, (asset,))):
            return asset
    return None


def infer_timeframe(market: Dict[str, Any], allowed: Sequence[str]) -> Optional[str]:
    direct = str(market.get("timeframe") or "").strip().lower()
    if direct in allowed:
        return direct
    blob = text_blob(market)
    for timeframe in allowed:
        if any(alias in blob for alias in TIMEFRAME_ALIASES.get(timeframe, (timeframe,))):
            return timeframe
    return None


def timeframe_ms(timeframe: str) -> int:
    if timeframe == "15m":
        return 15 * 60 * 1000
    if timeframe == "1h":
        return 60 * 60 * 1000
    raise ValueError(f"unsupported timeframe: {timeframe}")


def nth_weekday_of_month(year: int, month: int, weekday: int, nth: int) -> int:
    first = dt.date(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    return 1 + offset + (nth - 1) * 7


def eastern_offset_hours(local_time: dt.datetime) -> int:
    # US Eastern daylight time runs from the second Sunday in March to the
    # first Sunday in November. Prediction-market titles say "ET", not EST/EDT.
    start_day = nth_weekday_of_month(local_time.year, 3, 6, 2)
    end_day = nth_weekday_of_month(local_time.year, 11, 6, 1)
    dst_start = dt.datetime(local_time.year, 3, start_day, 2, 0)
    dst_end = dt.datetime(local_time.year, 11, end_day, 2, 0)
    return -4 if dst_start <= local_time < dst_end else -5


def eastern_local_to_ms(year: int, month: int, day: int, hour: int, minute: int) -> int:
    local_time = dt.datetime(year, month, day, hour, minute)
    offset = dt.timezone(dt.timedelta(hours=eastern_offset_hours(local_time)))
    return int(local_time.replace(tzinfo=offset).timestamp() * 1000)


def parse_predictfun_event_slug_end_ms(market: Dict[str, Any], timeframe: str) -> Tuple[Optional[int], str]:
    slug = str(market.get("event_slug") or "").strip().lower()
    if not slug:
        return None, "missing"

    epoch_match = re.search(r"(?:^|-)(\d{10})(?:$|-)", slug)
    if epoch_match:
        start_ms = int(epoch_match.group(1)) * 1000
        return start_ms + timeframe_ms(timeframe), "event_slug_epoch_plus_timeframe"

    dated_match = re.search(r"(\d{4})-(\d{2})-(\d{2})-(\d{1,2})-(\d{2})-(\d+)-minutes$", slug)
    if dated_match:
        year, month, day, hour, minute, duration = (int(value) for value in dated_match.groups())
        start_ms = eastern_local_to_ms(year, month, day, hour, minute)
        return start_ms + int(duration) * 60 * 1000, "event_slug_et_plus_duration"

    return None, "missing"


def parse_predictfun_title_end_ms(market: Dict[str, Any]) -> Tuple[Optional[int], str]:
    title = str(market.get("title") or "")
    created_ms = parse_time_ms(market.get("created_time"))
    updated_ms = parse_time_ms(market.get("updated_time"))
    year_source = created_ms or updated_ms
    if year_source is None:
        return None, "missing"
    year = dt.datetime.fromtimestamp(year_source / 1000, tz=dt.timezone.utc).year
    pattern = re.compile(
        r"(?P<month>january|february|march|april|may|june|july|august|september|october|november|december)"
        r"\s+(?P<day>\d{1,2}),\s+.*?-\s*(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*(?P<ampm>am|pm)\s+et",
        re.IGNORECASE,
    )
    match = pattern.search(title)
    if not match:
        return None, "missing"
    month = MONTHS[match.group("month").lower()]
    day = int(match.group("day"))
    hour = int(match.group("hour"))
    minute = int(match.group("minute") or "0")
    ampm = match.group("ampm").lower()
    if ampm == "am":
        hour = 0 if hour == 12 else hour
    else:
        hour = 12 if hour == 12 else hour + 12
    return eastern_local_to_ms(year, month, day, hour, minute), "title_et_end"


def parse_predictfun_end_ms(market: Dict[str, Any], timeframe: str) -> Tuple[Optional[int], str]:
    parsed, source = parse_predictfun_event_slug_end_ms(market, timeframe)
    if parsed is not None:
        return parsed, source
    parsed, source = parse_predictfun_title_end_ms(market)
    if parsed is not None:
        return parsed, source
    return None, "missing"


def infer_yes_side(market: Dict[str, Any]) -> str:
    blob = text_blob(market)
    outcomes = market.get("outcomes") or []
    labels = [str(outcome.get("label", "")).lower() for outcome in outcomes if isinstance(outcome, dict)]
    if any(any(word in label for word in ("down", "lower", "below")) for label in labels[:1]):
        return "down"
    if any(any(word in label for word in ("up", "higher", "above")) for label in labels[:1]):
        return "up"
    if any(phrase in blob for phrase in ("go down", "go lower", "below")):
        return "down"
    return "up"


def outcome_identity(outcome: Dict[str, Any]) -> set[str]:
    ids: set[str] = set()
    for key in ("id", "outcome_id", "predexon_id", "token_id", "label"):
        raw = outcome.get(key)
        if raw is not None and str(raw) != "":
            ids.add(str(raw).lower())
    return ids


def infer_yes_outcome_index(market: Dict[str, Any], yes_side: str) -> int:
    outcomes = [outcome for outcome in market.get("outcomes") or [] if isinstance(outcome, dict)]
    if not outcomes:
        return 0
    preferred = ("up", "higher", "above", "yes") if yes_side == "up" else ("down", "lower", "below", "yes")
    for index, outcome in enumerate(outcomes):
        label = str(outcome.get("label") or "").lower()
        if any(word in label for word in preferred):
            return index
    return 0


def infer_yes_winner(market: Dict[str, Any], yes_side: str) -> Optional[bool]:
    outcomes = [outcome for outcome in market.get("outcomes") or [] if isinstance(outcome, dict)]
    if not outcomes:
        return None
    winning = market.get("winning_outcome")
    if winning is None or winning == "":
        return None
    yes_index = infer_yes_outcome_index(market, yes_side)
    winning_text = str(winning).lower()
    for index, outcome in enumerate(outcomes):
        if winning_text in outcome_identity(outcome):
            return index == yes_index
    if isinstance(winning, int) or str(winning).isdigit():
        number = int(winning)
        if 0 <= number < len(outcomes):
            return number == yes_index
        if 1 <= number <= len(outcomes):
            return (number - 1) == yes_index
    return None


def market_end_ms(market: Dict[str, Any], venue: str, timeframe: str) -> Tuple[Optional[int], str]:
    for key in ("expiration_time", "end_time", "close_time", "closed_time", "resolution_time"):
        parsed = parse_time_ms(market.get(key))
        if parsed is not None:
            return parsed, key
    if venue == "predictfun":
        parsed_predictfun, source = parse_predictfun_end_ms(market, timeframe)
        if parsed_predictfun is not None:
            return parsed_predictfun, source
        return None, "missing"
    parsed_created = parse_time_ms(market.get("created_time"))
    if parsed_created is not None:
        return parsed_created + timeframe_ms(timeframe), "created_time_plus_timeframe_fallback"
    return None, "missing"


def best_bid_ask(snapshot: Dict[str, Any]) -> OrderbookPoint:
    timestamp = parse_time_ms(snapshot.get("timestamp")) or 0
    bids = snapshot.get("bids") or []
    asks = snapshot.get("asks") or []
    bid_price: Optional[Decimal] = None
    bid_size = Decimal("0")
    ask_price: Optional[Decimal] = None
    ask_size = Decimal("0")
    for level in bids:
        if not isinstance(level, dict):
            continue
        price = decimal_value(level.get("price"))
        size = decimal_value(level.get("size")) or Decimal("0")
        if price is not None and (bid_price is None or price > bid_price):
            bid_price = price
            bid_size = size
    for level in asks:
        if not isinstance(level, dict):
            continue
        price = decimal_value(level.get("price"))
        size = decimal_value(level.get("size")) or Decimal("0")
        if price is not None and (ask_price is None or price < ask_price):
            ask_price = price
            ask_size = size
    return OrderbookPoint(timestamp, bid_price, bid_size, ask_price, ask_size)


class PredexonClient:
    def __init__(
        self,
        api_key: str,
        *,
        base_url: str = BASE_URL,
        cache_dir: Optional[Path] = DEFAULT_CACHE_DIR,
        rate_limit_sec: float = 1.05,
        use_cache: bool = True,
        timeout_sec: float = 30.0,
        ignore_request_errors: bool = False,
        verbose: bool = False,
        cache_only: bool = False,
    ) -> None:
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.cache_dir = cache_dir
        self.rate_limit_sec = rate_limit_sec
        self.use_cache = use_cache
        self.timeout_sec = timeout_sec
        self.ignore_request_errors = ignore_request_errors
        self.verbose = verbose
        self.cache_only = cache_only
        self._last_request = 0.0
        if self.cache_dir:
            self.cache_dir.mkdir(parents=True, exist_ok=True)

    def cache_path(self, path: str, params: Dict[str, Any]) -> Optional[Path]:
        if not self.cache_dir:
            return None
        encoded = json.dumps({"path": path, "params": params}, sort_keys=True, default=str)
        digest = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
        return self.cache_dir / f"{digest}.json"

    def get(self, path: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        clean_params = {key: value for key, value in (params or {}).items() if value is not None}
        cache_path = self.cache_path(path, clean_params)
        if self.use_cache and cache_path and cache_path.exists():
            if self.verbose:
                print(f"cache hit: {path}", file=sys.stderr)
            return json.loads(cache_path.read_text(encoding="utf-8"))
        if self.cache_only:
            raise RuntimeError(f"cache miss: {path}")
        elapsed = time.monotonic() - self._last_request
        if elapsed < self.rate_limit_sec:
            time.sleep(self.rate_limit_sec - elapsed)
        query = f"?{urlencode(clean_params, doseq=True)}" if clean_params else ""
        if self.verbose:
            print(f"fetch: {path}", file=sys.stderr)
        request = Request(
            f"{self.base_url}{path}{query}",
            headers={
                "x-api-key": self.api_key,
                "accept": "application/json",
                "user-agent": "polymarket-anchor-bot/1.0 predexon-readonly-backtest",
            },
            method="GET",
        )
        try:
            with urlopen(request, timeout=self.timeout_sec) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"Predexon request failed: {path} HTTP {exc.code}: {body[:300]}") from exc
        except (URLError, TimeoutError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"Predexon request failed: {path}: {exc}") from exc
        self._last_request = time.monotonic()
        if cache_path:
            cache_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        return payload

    def cursor_pages(
        self,
        path: str,
        params: Dict[str, Any],
        *,
        items_key: str,
        max_pages: int,
    ) -> List[Dict[str, Any]]:
        items: List[Dict[str, Any]] = []
        pagination_key: Optional[str] = None
        for _ in range(max_pages):
            page_params = dict(params)
            if pagination_key:
                page_params["pagination_key"] = pagination_key
            try:
                payload = self.get(path, page_params)
            except RuntimeError as exc:
                if not self.ignore_request_errors:
                    raise
                print(f"warning: skipped {path}: {exc}", file=sys.stderr)
                break
            items.extend(payload.get(items_key) or [])
            pagination = payload.get("pagination") or {}
            if not pagination.get("has_more"):
                break
            pagination_key = pagination.get("pagination_key")
            if not pagination_key:
                break
        return items

    def offset_pages(
        self,
        path: str,
        params: Dict[str, Any],
        *,
        items_key: str,
        max_pages: int,
    ) -> List[Dict[str, Any]]:
        items: List[Dict[str, Any]] = []
        limit = int(params.get("limit") or 200)
        for page in range(max_pages):
            page_params = dict(params)
            page_params["offset"] = page * limit
            try:
                payload = self.get(path, page_params)
            except RuntimeError as exc:
                if not self.ignore_request_errors:
                    raise
                print(f"warning: skipped {path}: {exc}", file=sys.stderr)
                break
            items.extend(payload.get(items_key) or [])
            pagination = payload.get("pagination") or {}
            if not pagination.get("has_more"):
                break
        return items


def load_poly_markets(
    client: PredexonClient,
    *,
    assets: Sequence[str],
    timeframes: Sequence[str],
    since_ms: int,
    until_ms: int,
    max_pages: int,
) -> List[PolyMarket]:
    result: List[PolyMarket] = []
    for asset in assets:
        for timeframe in timeframes:
            raw_markets = client.offset_pages(
                "/v2/polymarket/crypto-updown",
                {
                    "asset": asset,
                    "timeframe": timeframe,
                    "status": "closed",
                    "end_after": since_ms // 1000,
                    "end_before": until_ms // 1000,
                    "sort": "desc",
                    "limit": 200,
                },
                items_key="markets",
                max_pages=max_pages,
            )
            for raw in raw_markets:
                end_ms = parse_time_ms(raw.get("end_time"))
                if end_ms is None or not (since_ms <= end_ms <= until_ms):
                    continue
                up_token = str(raw.get("up_token_id") or "")
                down_token = str(raw.get("down_token_id") or "")
                if not up_token or not down_token:
                    continue
                result.append(
                    PolyMarket(
                        asset=asset,
                        timeframe=timeframe,
                        title=str(raw.get("title") or ""),
                        condition_id=str(raw.get("condition_id") or ""),
                        market_slug=str(raw.get("market_slug") or ""),
                        up_token_id=up_token,
                        down_token_id=down_token,
                        start_ms=parse_time_ms(raw.get("start_time")),
                        end_ms=end_ms,
                        winning_side=str(raw.get("winning_side") or "").lower() or None,
                        raw=raw,
                    )
                )
    return result


def load_target_markets(
    client: PredexonClient,
    *,
    venues: Sequence[str],
    assets: Sequence[str],
    timeframes: Sequence[str],
    since_ms: int,
    until_ms: int,
    max_pages: int,
) -> Tuple[List[TargetMarket], Dict[str, int]]:
    markets: List[TargetMarket] = []
    skipped: Dict[str, int] = {}

    def add_skip(reason: str) -> None:
        skipped[reason] = skipped.get(reason, 0) + 1

    for venue in venues:
        raw_markets: List[Dict[str, Any]] = []
        seen_market_keys: set[str] = set()
        for search_asset in assets:
            if venue == "limitless":
                path = "/v2/limitless/markets"
                params = {
                    "status": "closed",
                    "sort": "created",
                    "search": search_asset.upper(),
                    "limit": 100,
                }
            elif venue == "predictfun":
                path = "/v2/predictfun/markets"
                params = {
                    "status": "closed",
                    "market_variant": "CRYPTO_UP_DOWN",
                    "sort": "created",
                    "search": search_asset.upper(),
                    "limit": 100,
                }
            else:
                raise ValueError(f"unsupported venue: {venue}")
            for raw_market in client.cursor_pages(path, params, items_key="markets", max_pages=max_pages):
                market_key = str(raw_market.get("market_id") or raw_market.get("market_slug") or raw_market.get("condition_id") or "")
                if market_key and market_key in seen_market_keys:
                    continue
                if market_key:
                    seen_market_keys.add(market_key)
                raw_markets.append(raw_market)

        for raw in raw_markets:
            asset = infer_asset(raw, assets)
            if asset is None:
                add_skip(f"{venue}:asset_unknown")
                continue
            timeframe = infer_timeframe(raw, timeframes)
            if timeframe is None:
                add_skip(f"{venue}:timeframe_unknown")
                continue
            end_ms, end_source = market_end_ms(raw, venue, timeframe)
            if end_ms is None:
                add_skip(f"{venue}:end_time_unknown")
                continue
            if not (since_ms <= end_ms <= until_ms):
                add_skip(f"{venue}:outside_window")
                continue
            yes_side = infer_yes_side(raw)
            yes_winner = infer_yes_winner(raw, yes_side)
            if yes_winner is None:
                add_skip(f"{venue}:winner_unknown")
                continue
            key = str(raw.get("market_slug") or raw.get("market_id") or raw.get("condition_id") or "")
            if not key:
                add_skip(f"{venue}:key_missing")
                continue
            markets.append(
                TargetMarket(
                    venue=venue,
                    key=key,
                    title=str(raw.get("title") or ""),
                    asset=asset,
                    timeframe=timeframe,
                    end_ms=end_ms,
                    end_source=end_source,
                    yes_side=yes_side,
                    yes_winner=yes_winner,
                    raw=raw,
                )
            )
    return markets, skipped


def match_poly_market(
    target: TargetMarket,
    poly_markets: Sequence[PolyMarket],
    *,
    tolerance_ms: int,
) -> Optional[Tuple[PolyMarket, int]]:
    candidates = [
        market
        for market in poly_markets
        if market.asset == target.asset and market.timeframe == target.timeframe
    ]
    if not candidates:
        return None
    best = min(candidates, key=lambda market: abs(market.end_ms - target.end_ms))
    delta = abs(best.end_ms - target.end_ms)
    if delta > tolerance_ms:
        return None
    return best, delta


def fetch_orderbooks(
    client: PredexonClient,
    *,
    venue: str,
    key: str,
    start_ms: int,
    end_ms: int,
    max_pages: int,
) -> List[OrderbookPoint]:
    if venue == "polymarket":
        path = "/v2/polymarket/orderbooks"
        params: Dict[str, Any] = {"token_id": key, "start_time": start_ms, "end_time": end_ms, "limit": 200}
    elif venue == "limitless":
        path = "/v2/limitless/orderbooks"
        params = {"market_slug": key, "start_time": start_ms, "end_time": end_ms, "limit": 200}
    elif venue == "predictfun":
        path = "/v2/predictfun/orderbooks"
        params = {"market_id": int(key), "start_time": start_ms, "end_time": end_ms, "limit": 200}
    else:
        raise ValueError(f"unsupported venue: {venue}")
    raw_snapshots = client.cursor_pages(path, params, items_key="snapshots", max_pages=max_pages)
    points = [best_bid_ask(snapshot) for snapshot in raw_snapshots]
    return sorted((point for point in points if point.timestamp_ms), key=lambda point: point.timestamp_ms)


def target_token(poly: PolyMarket, target: TargetMarket) -> str:
    return poly.up_token_id if target.yes_side == "up" else poly.down_token_id


def simulate_pair(
    *,
    target: TargetMarket,
    poly: PolyMarket,
    poly_books: Sequence[OrderbookPoint],
    target_books: Sequence[OrderbookPoint],
    latency_ms: int,
    max_target_age_ms: int,
    min_edge: Decimal,
    order_size: Decimal,
    fee_per_contract: Decimal,
    cooldown_ms: int,
    max_trades: int,
) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
    trades: List[Dict[str, Any]] = []
    skips: Dict[str, int] = {}
    target_index = -1
    last_order_ms = -10**18

    def add_skip(reason: str) -> None:
        skips[reason] = skips.get(reason, 0) + 1

    if not poly_books:
        return trades, {"poly_orderbook_empty": 1}
    if not target_books:
        return trades, {"target_orderbook_empty": 1}

    for poly_point in sorted(poly_books, key=lambda point: point.timestamp_ms):
        exec_ms = poly_point.timestamp_ms + latency_ms
        while target_index + 1 < len(target_books) and target_books[target_index + 1].timestamp_ms <= exec_ms:
            target_index += 1
        if len(trades) >= max_trades:
            break
        if exec_ms - last_order_ms < cooldown_ms:
            add_skip("cooldown")
            continue
        if poly_point.bid is None:
            add_skip("poly_bid_missing")
            continue
        if target_index < 0:
            add_skip("target_snapshot_missing")
            continue
        target_point = target_books[target_index]
        target_age_ms = exec_ms - target_point.timestamp_ms
        if target_age_ms > max_target_age_ms:
            add_skip("target_snapshot_stale")
            continue
        if target_point.ask is None:
            add_skip("target_ask_missing")
            continue
        if target_point.ask_size < order_size:
            add_skip("target_size_too_small")
            continue
        edge = poly_point.bid - target_point.ask - fee_per_contract
        if edge < min_edge:
            add_skip("edge_below_threshold")
            continue
        entry_price = target_point.ask
        payout = Decimal("1") if target.yes_winner else Decimal("0")
        pnl = (payout - entry_price - fee_per_contract) * order_size
        trades.append(
            {
                "venue": target.venue,
                "asset": target.asset,
                "timeframe": target.timeframe,
                "target_market_key": target.key,
                "target_title": target.title,
                "target_end_time": iso_from_ms(target.end_ms),
                "target_end_source": target.end_source,
                "target_yes_side": target.yes_side,
                "target_yes_winner": target.yes_winner,
                "poly_market_slug": poly.market_slug,
                "poly_condition_id": poly.condition_id,
                "poly_token_id": target_token(poly, target),
                "signal_time": iso_from_ms(poly_point.timestamp_ms),
                "execution_time": iso_from_ms(exec_ms),
                "target_book_time": iso_from_ms(target_point.timestamp_ms),
                "target_book_age_ms": target_age_ms,
                "poly_bid": str(poly_point.bid),
                "target_ask": str(entry_price),
                "target_ask_size": str(target_point.ask_size),
                "fee_per_contract": str(fee_per_contract),
                "expected_edge": str(edge),
                "order_size": str(order_size),
                "pnl": str(pnl),
            }
        )
        last_order_ms = exec_ms
    return trades, skips


def aggregate_trades(trades: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    total_pnl = sum((Decimal(str(row["pnl"])) for row in trades), Decimal("0"))
    wins = sum(1 for row in trades if Decimal(str(row["pnl"])) > 0)
    losses = sum(1 for row in trades if Decimal(str(row["pnl"])) < 0)
    grouped: Dict[str, Dict[str, Any]] = {}
    for row in trades:
        key = f"{row['venue']}:{row['asset']}:{row['timeframe']}"
        bucket = grouped.setdefault(key, {"trades": 0, "pnl": Decimal("0"), "wins": 0, "losses": 0})
        bucket["trades"] += 1
        pnl = Decimal(str(row["pnl"]))
        bucket["pnl"] += pnl
        if pnl > 0:
            bucket["wins"] += 1
        elif pnl < 0:
            bucket["losses"] += 1
    return {
        "trades": len(trades),
        "wins": wins,
        "losses": losses,
        "win_rate": float(wins / len(trades)) if trades else 0.0,
        "total_pnl": str(total_pnl),
        "by_venue_asset_timeframe": {
            key: {
                "trades": value["trades"],
                "wins": value["wins"],
                "losses": value["losses"],
                "pnl": str(value["pnl"]),
            }
            for key, value in sorted(grouped.items())
        },
    }


def write_json(path: Path, payload: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def write_csv(path: Path, rows: Sequence[Dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if not rows:
        path.write_text("", encoding="utf-8")
        return
    fieldnames = list(rows[0].keys())
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        for row in rows:
            writer.writerow(row)


def markdown_table(headers: Sequence[str], rows: Sequence[Sequence[Any]]) -> str:
    if not rows:
        return ""
    lines = ["| " + " | ".join(headers) + " |", "| " + " | ".join(["---"] * len(headers)) + " |"]
    for row in rows:
        lines.append("| " + " | ".join(str(item) for item in row) + " |")
    return "\n".join(lines)


def write_markdown(path: Path, summary: Dict[str, Any], trades: Sequence[Dict[str, Any]]) -> None:
    aggregate = summary["aggregate"]
    grouped = aggregate.get("by_venue_asset_timeframe", {})
    rows = [
        [key, value["trades"], value["wins"], value["losses"], value["pnl"]]
        for key, value in grouped.items()
    ]
    trade_rows = [
        [
            row["venue"],
            row["asset"],
            row["timeframe"],
            row["target_end_time"],
            row["expected_edge"],
            row["pnl"],
        ]
        for row in trades[:25]
    ]
    text = [
        "# Predexon Crypto Backtest",
        "",
        f"- Generated: `{summary['generated_at_utc']}`",
        f"- Window: `{summary['window']['since_utc']}` to `{summary['window']['until_utc']}`",
        f"- Trades: `{aggregate['trades']}`",
        f"- Wins/Losses: `{aggregate['wins']}` / `{aggregate['losses']}`",
        f"- Total PnL: `{aggregate['total_pnl']}`",
        "",
        "## By Venue / Asset / Timeframe",
        "",
        markdown_table(["group", "trades", "wins", "losses", "pnl"], rows) or "_No trades._",
        "",
        "## First Trades",
        "",
        markdown_table(["venue", "asset", "timeframe", "end", "edge", "pnl"], trade_rows) or "_No trades._",
        "",
        "## Notes",
        "",
        "- This is a conservative quote-replay approximation, not proof of live fill quality.",
        "- Target orderbooks are treated as executable only if a recent target snapshot is present after the configured latency.",
        "- Fees, network cost, and venue-specific settlement risk must be set explicitly with CLI options.",
    ]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(text) + "\n", encoding="utf-8")


def append_run_log(path: Optional[Path], summary: Dict[str, Any], output_paths: Dict[str, str]) -> None:
    if path is None:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    row = {
        "event_type": "predexon_backtest_run_log",
        "generated_at_utc": summary.get("generated_at_utc"),
        "window": summary.get("window"),
        "params": summary.get("params"),
        "markets": summary.get("markets"),
        "aggregate": summary.get("aggregate"),
        "outputs": output_paths,
    }
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Backtest Polymarket crypto up/down vs Limitless/Predict.fun through Predexon.")
    parser.add_argument("--api-key-env", default="PREDEXON_API_KEY", help="Environment variable containing the Predexon API key")
    parser.add_argument("--days", type=int, default=30, help="Lookback window in days")
    parser.add_argument("--assets", default="btc,eth,sol,xrp", help="Comma-separated assets")
    parser.add_argument("--timeframes", default="15m,1h", help="Comma-separated timeframes")
    parser.add_argument("--venues", default="limitless,predictfun", help="Comma-separated target venues")
    parser.add_argument("--until-utc", default="", help="Optional ISO end time; defaults to now")
    parser.add_argument("--target-pages", type=int, default=10, help="Max market-list pages per target venue")
    parser.add_argument("--poly-pages", type=int, default=20, help="Max Polymarket crypto pages per asset/timeframe")
    parser.add_argument("--orderbook-pages", type=int, default=25, help="Max orderbook pages per market")
    parser.add_argument("--max-markets-per-venue", type=int, default=25, help="Legacy alias for --max-markets-per-group")
    parser.add_argument("--max-markets-per-group", type=int, default=None, help="Limit target markets per venue/asset/timeframe group")
    parser.add_argument("--max-markets-total", type=int, default=0, help="Optional total cap after sorting target markets newest first")
    parser.add_argument("--match-tolerance-sec", type=int, default=900, help="Max target/Polymarket end-time delta")
    parser.add_argument("--latency-ms", type=int, default=600, help="Assumed signal-to-target-order latency")
    parser.add_argument("--max-target-age-ms", type=int, default=1500, help="Max age of target book at simulated execution")
    parser.add_argument("--min-edge", default="0.02", help="Minimum edge after fee, per contract")
    parser.add_argument("--order-size", default="1", help="Contracts/shares per simulated order")
    parser.add_argument("--fee-per-contract", default="0", help="Flat target-side fee/network cost per contract")
    parser.add_argument("--cooldown-sec", type=int, default=60, help="Cooldown between orders in the same market")
    parser.add_argument("--max-trades-per-market", type=int, default=1, help="Max simulated orders per target market")
    parser.add_argument("--rate-limit-sec", type=float, default=1.05, help="Delay between uncached API calls")
    parser.add_argument("--request-timeout-sec", type=float, default=30.0, help="HTTP request timeout")
    parser.add_argument("--ignore-request-errors", action="store_true", help="Skip failed API pages instead of aborting")
    parser.add_argument("--verbose", action="store_true", help="Print cache/fetch progress to stderr")
    parser.add_argument("--cache-dir", default=str(DEFAULT_CACHE_DIR), help="Response cache directory; use empty string to disable")
    parser.add_argument("--no-cache", action="store_true", help="Do not read cached responses")
    parser.add_argument("--cache-only", action="store_true", help="Use cached API responses only; missing pages are skipped")
    parser.add_argument("--out", default=str(DEFAULT_REPORT_DIR / "predexon_crypto_backtest_summary.json"))
    parser.add_argument("--csv-out", default=str(DEFAULT_REPORT_DIR / "predexon_crypto_backtest_trades.csv"))
    parser.add_argument("--markdown-out", default=str(DEFAULT_REPORT_DIR / "predexon_crypto_backtest_report.md"))
    parser.add_argument("--matches-out", default=str(DEFAULT_REPORT_DIR / "predexon_crypto_backtest_matches.json"))
    parser.add_argument("--log-out", default=str(DEFAULT_LOG_DIR / "predexon_crypto_backtest.jsonl"), help="Append a non-secret run summary log; use empty string to disable")
    return parser.parse_args(argv)


def api_key_from_env(env_name: str) -> str:
    key = os.environ.get(env_name) or os.environ.get("PREDEXSON_API_KEY")
    if not key:
        raise SystemExit(
            f"Missing Predexon API key. Set ${env_name} first; the key is read from the environment and is not written to output files."
        )
    return key


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv)
    api_key = api_key_from_env(args.api_key_env)
    assets = csv_items(args.assets)
    timeframes = csv_items(args.timeframes)
    venues = csv_items(args.venues)
    until_ms = parse_time_ms(args.until_utc) if args.until_utc else int(dt.datetime.now(dt.timezone.utc).timestamp() * 1000)
    assert until_ms is not None
    since_ms = until_ms - args.days * 24 * 60 * 60 * 1000
    cache_dir = Path(args.cache_dir) if args.cache_dir else None
    client = PredexonClient(
        api_key,
        cache_dir=cache_dir,
        rate_limit_sec=args.rate_limit_sec,
        use_cache=not args.no_cache,
        timeout_sec=args.request_timeout_sec,
        ignore_request_errors=args.ignore_request_errors,
        verbose=args.verbose,
        cache_only=args.cache_only,
    )

    poly_markets = load_poly_markets(
        client,
        assets=assets,
        timeframes=timeframes,
        since_ms=since_ms,
        until_ms=until_ms,
        max_pages=args.poly_pages,
    )
    target_markets, target_skips = load_target_markets(
        client,
        venues=venues,
        assets=assets,
        timeframes=timeframes,
        since_ms=since_ms,
        until_ms=until_ms,
        max_pages=args.target_pages,
    )

    selected_targets: List[TargetMarket] = []
    group_limit = args.max_markets_per_group if args.max_markets_per_group is not None else args.max_markets_per_venue
    per_group_count: Dict[Tuple[str, str, str], int] = {}
    for market in sorted(target_markets, key=lambda item: item.end_ms, reverse=True):
        if args.max_markets_total and len(selected_targets) >= args.max_markets_total:
            break
        group_key = (market.venue, market.asset, market.timeframe)
        count = per_group_count.get(group_key, 0)
        if count >= group_limit:
            continue
        per_group_count[group_key] = count + 1
        selected_targets.append(market)

    all_trades: List[Dict[str, Any]] = []
    match_rows: List[Dict[str, Any]] = []
    pair_skips: Dict[str, int] = {}
    tolerance_ms = args.match_tolerance_sec * 1000
    order_size = Decimal(str(args.order_size))
    min_edge = Decimal(str(args.min_edge))
    fee_per_contract = Decimal(str(args.fee_per_contract))

    def add_pair_skip(reason: str) -> None:
        pair_skips[reason] = pair_skips.get(reason, 0) + 1

    for target in selected_targets:
        matched = match_poly_market(target, poly_markets, tolerance_ms=tolerance_ms)
        if matched is None:
            add_pair_skip("poly_match_missing")
            match_rows.append(
                {
                    "venue": target.venue,
                    "target_key": target.key,
                    "target_title": target.title,
                    "asset": target.asset,
                    "timeframe": target.timeframe,
                    "target_end_time": iso_from_ms(target.end_ms),
                    "target_end_source": target.end_source,
                    "target_yes_side": target.yes_side,
                    "target_yes_winner": target.yes_winner,
                    "matched": False,
                    "reason": "poly_match_missing",
                }
            )
            continue
        poly, delta_ms = matched
        start_ms = poly.start_ms or (poly.end_ms - timeframe_ms(poly.timeframe))
        end_ms = poly.end_ms
        poly_token = target_token(poly, target)
        try:
            poly_books = fetch_orderbooks(
                client,
                venue="polymarket",
                key=poly_token,
                start_ms=start_ms,
                end_ms=end_ms,
                max_pages=args.orderbook_pages,
            )
            target_books = fetch_orderbooks(
                client,
                venue=target.venue,
                key=target.key,
                start_ms=start_ms,
                end_ms=end_ms,
                max_pages=args.orderbook_pages,
            )
        except RuntimeError as exc:
            add_pair_skip(f"orderbook_error:{target.venue}")
            match_rows.append(
                {
                    "venue": target.venue,
                    "target_key": target.key,
                    "target_title": target.title,
                    "asset": target.asset,
                    "timeframe": target.timeframe,
                    "target_end_time": iso_from_ms(target.end_ms),
                    "target_end_source": target.end_source,
                    "poly_end_time": iso_from_ms(poly.end_ms),
                    "matched": True,
                    "match_delta_ms": delta_ms,
                    "error": str(exc),
                }
            )
            continue
        trades, skips = simulate_pair(
            target=target,
            poly=poly,
            poly_books=poly_books,
            target_books=target_books,
            latency_ms=args.latency_ms,
            max_target_age_ms=args.max_target_age_ms,
            min_edge=min_edge,
            order_size=order_size,
            fee_per_contract=fee_per_contract,
            cooldown_ms=args.cooldown_sec * 1000,
            max_trades=args.max_trades_per_market,
        )
        for reason, count in skips.items():
            pair_skips[reason] = pair_skips.get(reason, 0) + count
        all_trades.extend(trades)
        match_rows.append(
            {
                "venue": target.venue,
                "target_key": target.key,
                "target_title": target.title,
                "asset": target.asset,
                "timeframe": target.timeframe,
                "target_end_time": iso_from_ms(target.end_ms),
                "target_end_source": target.end_source,
                "target_yes_side": target.yes_side,
                "target_yes_winner": target.yes_winner,
                "poly_market_slug": poly.market_slug,
                "poly_condition_id": poly.condition_id,
                "poly_end_time": iso_from_ms(poly.end_ms),
                "match_delta_ms": delta_ms,
                "poly_snapshots": len(poly_books),
                "target_snapshots": len(target_books),
                "trades": len(trades),
                "matched": True,
            }
        )

    summary = {
        "event_type": "predexon_crypto_backtest_summary",
        "generated_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
        "window": {"since_utc": iso_from_ms(since_ms), "until_utc": iso_from_ms(until_ms), "days": args.days},
        "params": {
            "assets": assets,
            "timeframes": timeframes,
            "venues": venues,
            "latency_ms": args.latency_ms,
            "max_target_age_ms": args.max_target_age_ms,
            "min_edge": str(min_edge),
            "order_size": str(order_size),
            "fee_per_contract": str(fee_per_contract),
            "max_trades_per_market": args.max_trades_per_market,
        },
        "markets": {
            "polymarket_count": len(poly_markets),
            "target_count": len(target_markets),
            "selected_target_count": len(selected_targets),
            "matched_count": sum(1 for row in match_rows if row.get("matched")),
            "unmatched_count": sum(1 for row in match_rows if not row.get("matched")),
            "selected_by_venue": {
                venue: sum(1 for market in selected_targets if market.venue == venue) for venue in sorted(set(venues))
            },
            "matched_by_venue": {
                venue: sum(1 for row in match_rows if row.get("matched") and row.get("venue") == venue)
                for venue in sorted(set(venues))
            },
        },
        "skips": {"target_market_filter": target_skips, "pair_or_signal": pair_skips},
        "aggregate": aggregate_trades(all_trades),
    }

    write_json(Path(args.out), summary)
    write_json(Path(args.matches_out), {"matches": match_rows})
    write_csv(Path(args.csv_out), all_trades)
    write_markdown(Path(args.markdown_out), summary, all_trades)
    append_run_log(
        Path(args.log_out) if args.log_out else None,
        summary,
        {
            "summary": args.out,
            "trades_csv": args.csv_out,
            "markdown": args.markdown_out,
            "matches": args.matches_out,
        },
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
