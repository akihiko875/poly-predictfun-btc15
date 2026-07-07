"""Binance spot WebSocket feed (bookTicker mid) with realized-vol tracking.

predict.fun's 15-minute BTC markets resolve on Chainlink's view of the
Binance order-book mid, so the bookTicker best-bid/best-ask midpoint is the
closest public signal source. The feed runs in a daemon thread with its own
asyncio loop, reconnects forever, and exposes a thread-safe snapshot plus a
short history of 1-second samples (used to reconstruct a window's start
price before the venue publishes the official one).
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Deque, Optional, Tuple

import websockets

from model import EwmaVolEstimator


@dataclass(frozen=True)
class FeedSnapshot:
    ts: float
    mid: float
    bid: float
    ask: float
    sigma_per_sqrt_sec: Optional[float]
    vol_ready: bool
    vol_return_count: int
    tick_count: int

    def age_sec(self, now: Optional[float] = None) -> float:
        return (now if now is not None else time.time()) - self.ts


class BinanceFeed:
    """Subscribes to <symbol>@bookTicker and tracks mid price + realized vol."""

    def __init__(
        self,
        *,
        symbol: str = "btcusdt",
        ws_base_url: str = "wss://stream.binance.com:9443/ws",
        vol: Optional[EwmaVolEstimator] = None,
        history_sec: float = 1800.0,
        reconnect_delay_sec: float = 2.0,
        wake: Optional[threading.Event] = None,
    ) -> None:
        self.symbol = symbol.lower()
        self.ws_base_url = ws_base_url.rstrip("/")
        self.vol = vol or EwmaVolEstimator()
        self.history_sec = float(history_sec)
        self.reconnect_delay_sec = float(reconnect_delay_sec)
        # Set by the engine so a new tick can react the instant a message
        # lands, instead of waiting out a fixed poll interval.
        self._wake = wake
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._last: Optional[Tuple[float, float, float, float]] = None  # ts, mid, bid, ask
        self._samples: Deque[Tuple[float, float]] = deque()  # 1-second grid (ts, mid)
        self._tick_count = 0
        self._last_error = ""
        self._thread = threading.Thread(target=self._run, name="binance-feed", daemon=True)

    # -- lifecycle -------------------------------------------------------------

    def start(self) -> None:
        self._thread.start()

    def stop(self, join_timeout_sec: float = 5.0) -> None:
        self._stop_event.set()
        if self._thread.is_alive():
            self._thread.join(timeout=join_timeout_sec)

    def wait_for_first_tick(self, timeout_sec: float = 30.0) -> bool:
        deadline = time.time() + timeout_sec
        while time.time() < deadline:
            if self.snapshot() is not None:
                return True
            if not self._thread.is_alive():
                return False
            time.sleep(0.1)
        return self.snapshot() is not None

    # -- readers (any thread) ---------------------------------------------------

    def snapshot(self) -> Optional[FeedSnapshot]:
        with self._lock:
            if self._last is None:
                return None
            ts, mid, bid, ask = self._last
            return FeedSnapshot(
                ts=ts,
                mid=mid,
                bid=bid,
                ask=ask,
                sigma_per_sqrt_sec=self.vol.sigma_per_sqrt_sec(),
                vol_ready=self.vol.ready,
                vol_return_count=self.vol.return_count,
                tick_count=self._tick_count,
            )

    def mid_at(self, ts_sec: float, tolerance_sec: float) -> Optional[float]:
        """Mid closest to ts_sec, preferring the first sample at/after it.

        Used to reconstruct a window's start price: Chainlink's open is the
        Binance mid at the window boundary, so the first sample after the
        boundary is the best available proxy.
        """
        with self._lock:
            samples = list(self._samples)
        before: Optional[Tuple[float, float]] = None
        after: Optional[Tuple[float, float]] = None
        for sample_ts, mid in samples:
            if sample_ts >= ts_sec:
                after = (sample_ts, mid)
                break
            before = (sample_ts, mid)
        if after is not None and after[0] - ts_sec <= tolerance_sec:
            return after[1]
        if before is not None and ts_sec - before[0] <= tolerance_sec:
            return before[1]
        return None

    @property
    def last_error(self) -> str:
        with self._lock:
            return self._last_error

    # -- feed thread -------------------------------------------------------------

    def _run(self) -> None:
        try:
            asyncio.run(self._main())
        except Exception as exc:  # pragma: no cover - defensive
            with self._lock:
                self._last_error = f"{type(exc).__name__}: {exc}"

    async def _main(self) -> None:
        url = f"{self.ws_base_url}/{self.symbol}@bookTicker"
        while not self._stop_event.is_set():
            try:
                async with websockets.connect(
                    url, ping_interval=20, ping_timeout=20, close_timeout=5, max_queue=512
                ) as ws:
                    async for raw in ws:
                        if self._stop_event.is_set():
                            break
                        self._on_message(raw)
            except Exception as exc:
                with self._lock:
                    self._last_error = f"{type(exc).__name__}: {exc}"
            if self._stop_event.is_set():
                break
            await asyncio.sleep(self.reconnect_delay_sec)

    def _on_message(self, raw: str | bytes) -> None:
        try:
            msg = json.loads(raw)
            bid = float(msg["b"])
            ask = float(msg["a"])
        except (KeyError, TypeError, ValueError):
            return
        if bid <= 0.0 or ask <= 0.0:
            return
        ts = time.time()
        mid = (bid + ask) / 2.0
        with self._lock:
            self._last = (ts, mid, bid, ask)
            self._tick_count += 1
            if self.vol.update(ts, mid):
                self._samples.append((ts, mid))
                cutoff = ts - self.history_sec
                while self._samples and self._samples[0][0] < cutoff:
                    self._samples.popleft()
        if self._wake is not None:
            self._wake.set()
