"""predict.fun WebSocket orderbook + trades feed.

Replaces REST orderbook polling with a pushed `predictOrderbook/{marketId}`
subscription over `wss://ws.predict.fun/ws`. The venue delivers a full book
snapshot on subscribe and then a full snapshot on every change (bids/asks are
`[price, size]` arrays, identical to the REST shape), so each message simply
replaces the stored book. A 15-second server heartbeat must be echoed or the
connection is dropped.

Also subscribes to `predictTrades/{marketId}`, which pushes every public match
as `{taker: {outcomeIndex, price, side, fill}, makers: [...], marketId, tsMs}`
(prices/fills in 1e18 wei). There is no REST endpoint for trades, so this feed
is the only way to tell whether a stale ask we targeted was consumed by a
competitor (a race speed could win) or cancelled by its maker (unwinnable).

Runs in a daemon thread with its own asyncio loop, reconnects forever, and
lets the engine swap the subscribed market when the 15-minute window rolls.
Thread-safe: the engine reads `latest_book()`/`trades_since()` from its own
thread.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from collections import deque
from dataclasses import dataclass
from decimal import Decimal
from typing import List, Optional, Tuple

import websockets

import bot

PREDICT_WS_URL = "wss://ws.predict.fun/ws"
ORDERBOOK_TOPIC = "predictOrderbook"
TRADES_TOPIC = "predictTrades"
_WEI = Decimal(10) ** 18


@dataclass(frozen=True)
class TradeEvent:
    """One public match, from the taker's point of view."""

    seq: int            # feed-local monotonic sequence (cursor for trades_since)
    recv_ts: float      # local wall clock at receipt (comparable to engine time)
    ts_ms: int          # venue timestamp (venue clock; may skew from ours)
    market_id: int
    outcome_index: int  # outcomes[].indexSet of the side the taker bought/sold
    side: str           # taker side: "Bid" = bought, "Ask" = sold
    price: Decimal      # probability units (0..1)
    fill: Decimal       # shares


class PredictOrderbookFeed:
    def __init__(
        self,
        *,
        api_key: str,
        ws_url: str = PREDICT_WS_URL,
        reconnect_delay_sec: float = 2.0,
        recv_timeout_sec: float = 2.0,
        wake: Optional[threading.Event] = None,
    ) -> None:
        self.api_key = api_key
        self.ws_url = ws_url.rstrip("/")
        self.reconnect_delay_sec = float(reconnect_delay_sec)
        self.recv_timeout_sec = float(recv_timeout_sec)
        # Set by the engine so a new tick can react the instant a book update
        # lands, instead of waiting out a fixed poll interval.
        self._wake = wake
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._desired_market: Optional[int] = None
        self._book_market: Optional[int] = None
        self._book: Optional[bot.PredictOrderbook] = None
        self._book_ts: float = 0.0
        self._msg_count = 0
        self._last_error = ""
        self._connected = False
        self._request_id = 0
        # Recent public trades across markets (bounded). Old-market entries stay
        # briefly after a window roll so in-flight ask-fate probes can finish.
        self._trades: deque[TradeEvent] = deque(maxlen=2000)
        self._trade_seq = 0
        self._thread = threading.Thread(target=self._run, name="predict-ws", daemon=True)

    # -- lifecycle -------------------------------------------------------------

    def start(self) -> None:
        self._thread.start()

    def stop(self, join_timeout_sec: float = 5.0) -> None:
        self._stop_event.set()
        if self._thread.is_alive():
            self._thread.join(timeout=join_timeout_sec)

    def set_market(self, market_id: Optional[int]) -> None:
        """Point the subscription at a new market (called on window rollover)."""
        with self._lock:
            if market_id == self._desired_market:
                return
            self._desired_market = market_id
            # Drop the previous market's book so the engine never reads it as fresh.
            self._book = None
            self._book_market = None
            self._book_ts = 0.0

    # -- readers (engine thread) -----------------------------------------------

    def latest_book(self, market_id: str | int) -> Tuple[Optional[bot.PredictOrderbook], float]:
        """Return (up_book, recv_ts) if a book for market_id is held, else (None, 0)."""
        try:
            wanted = int(market_id)
        except (TypeError, ValueError):
            return None, 0.0
        with self._lock:
            if self._book is not None and self._book_market == wanted:
                return self._book, self._book_ts
        return None, 0.0

    def trades_since(self, market_id: str | int, after_seq: int) -> Tuple[List[TradeEvent], int]:
        """Return (trades for market_id with seq > after_seq, latest seq seen).

        The returned cursor advances past every buffered trade (any market), so
        callers never re-scan entries they have already been shown.
        """
        try:
            wanted = int(market_id)
        except (TypeError, ValueError):
            return [], after_seq
        with self._lock:
            cursor = self._trade_seq
            out = [t for t in self._trades if t.seq > after_seq and t.market_id == wanted]
        return out, cursor

    @property
    def connected(self) -> bool:
        with self._lock:
            return self._connected

    @property
    def message_count(self) -> int:
        with self._lock:
            return self._msg_count

    @property
    def last_error(self) -> str:
        with self._lock:
            return self._last_error

    # -- feed thread -----------------------------------------------------------

    def _run(self) -> None:
        try:
            asyncio.run(self._main())
        except Exception as exc:  # pragma: no cover - defensive
            with self._lock:
                self._last_error = f"{type(exc).__name__}: {exc}"

    async def _connect(self):
        headers = {"x-api-key": self.api_key}
        for kwarg in ("additional_headers", "extra_headers"):
            try:
                return await websockets.connect(
                    self.ws_url, **{kwarg: headers}, open_timeout=15, ping_interval=None
                )
            except TypeError:
                continue
        raise RuntimeError("installed websockets lib accepts neither additional_headers nor extra_headers")

    async def _main(self) -> None:
        while not self._stop_event.is_set():
            subscribed: Optional[int] = None
            try:
                async with await self._connect() as ws:
                    with self._lock:
                        self._connected = True
                    subscribed = await self._sync_subscription(ws, subscribed)
                    while not self._stop_event.is_set():
                        subscribed = await self._sync_subscription(ws, subscribed)
                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=self.recv_timeout_sec)
                        except asyncio.TimeoutError:
                            continue
                        await self._on_message(ws, raw)
            except Exception as exc:
                with self._lock:
                    self._last_error = f"{type(exc).__name__}: {exc}"
            finally:
                with self._lock:
                    self._connected = False
            if self._stop_event.is_set():
                break
            await asyncio.sleep(self.reconnect_delay_sec)

    async def _sync_subscription(self, ws, subscribed: Optional[int]) -> Optional[int]:
        with self._lock:
            desired = self._desired_market
        if desired == subscribed:
            return subscribed
        if subscribed is not None:
            await ws.send(self._request("unsubscribe", f"{ORDERBOOK_TOPIC}/{subscribed}"))
            await ws.send(self._request("unsubscribe", f"{TRADES_TOPIC}/{subscribed}"))
        if desired is not None:
            await ws.send(self._request("subscribe", f"{ORDERBOOK_TOPIC}/{desired}"))
            await ws.send(self._request("subscribe", f"{TRADES_TOPIC}/{desired}"))
        return desired

    def _request(self, method: str, topic: str) -> str:
        self._request_id += 1
        return json.dumps({"method": method, "requestId": self._request_id, "params": [topic], "data": None})

    async def _on_message(self, ws, raw: str | bytes) -> None:
        try:
            msg = json.loads(raw)
        except (ValueError, TypeError):
            return
        if not isinstance(msg, dict):
            return
        topic = msg.get("topic")
        if topic == "heartbeat":
            await ws.send(json.dumps({"method": "heartbeat", "requestId": 0, "params": [], "data": msg.get("data")}))
            return
        if msg.get("type") != "M" or not isinstance(topic, str):
            return
        data = msg.get("data")
        if not isinstance(data, dict):
            return
        if topic.startswith(f"{TRADES_TOPIC}/"):
            self._on_trade(data)
            return
        if not topic.startswith(f"{ORDERBOOK_TOPIC}/"):
            return
        try:
            market_id = int(topic.split("/", 1)[1])
        except (IndexError, ValueError):
            return
        try:
            book = bot.parse_predict_orderbook(data)
        except Exception:
            return
        with self._lock:
            # Ignore late messages for a market we've already switched away from.
            if self._desired_market is not None and market_id != self._desired_market:
                return
            self._book = book
            self._book_market = market_id
            self._book_ts = time.time()
            self._msg_count += 1
        if self._wake is not None:
            self._wake.set()

    def _on_trade(self, data: dict) -> None:
        taker = data.get("taker")
        if not isinstance(taker, dict):
            return
        try:
            event_args = dict(
                recv_ts=time.time(),
                ts_ms=int(data.get("tsMs") or 0),
                market_id=int(data.get("marketId")),
                outcome_index=int(taker.get("outcomeIndex")),
                side=str(taker.get("side") or ""),
                price=Decimal(str(taker.get("price"))) / _WEI,
                fill=Decimal(str(taker.get("fill"))) / _WEI,
            )
        except (TypeError, ValueError, ArithmeticError):
            return
        with self._lock:
            self._trade_seq += 1
            self._trades.append(TradeEvent(seq=self._trade_seq, **event_args))
            self._msg_count += 1
        if self._wake is not None:
            self._wake.set()
