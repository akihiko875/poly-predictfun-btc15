"""Binance-fed model-taker bot for predict.fun BTC 15-minute up/down markets.

Strategy (reverse-engineered from the stalked wallet's taker leg):
- Subscribe to the Binance BTC/USDT book mid in real time (the same source
  Chainlink uses to resolve these markets).
- Price each window with zero-drift Brownian motion:
      p_up = Phi( ln(S_now / S_start) / (sigma * sqrt(remaining_sec)) )
- When model probability minus the resting ask exceeds taker fee + margin,
  sweep the stale quote with a fill-or-kill LIMIT buy.
- Size Kelly-style: notional ~ bankroll * kelly_multiplier * (p - cost)/(1 - cost),
  capped per order / per window / per day and by the visible ask size.
- No exit leg: positions ride to window settlement (matching the reference
  wallet, which sold in fewer than 2% of its fills).

Everything predict.fun-specific (auth, EIP-712 signing, order payloads,
market discovery) is reused from bot.py. Dry-run is the default; live
submission needs BOTH `dry_run: false` in the config AND --submit.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import threading
import time
from dataclasses import dataclass, field
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

import yaml

import bot
import predict_account as pa
from binance_feed import BinanceFeed, FeedSnapshot
from predict_ws import PredictOrderbookFeed, TradeEvent
from model import EwmaVolEstimator, prob_close_above_open
from bot import CENT, D

MIN_SHARES = Decimal("0.01")
# predict.fun quantities keep 5 significant wei digits; on a 0.01-share grid
# anything below 1000 shares is representable, so cap there.
MAX_SHARES = Decimal("999.99")


# --- configuration -------------------------------------------------------------


@dataclass(frozen=True)
class LiveParams:
    binance_symbol: str
    binance_ws_url: str
    max_feed_age_sec: float
    vol_half_life_sec: float
    vol_sample_interval_sec: float
    vol_min_samples: int
    sigma_floor_per_sqrt_sec: float
    decision_interval_sec: float
    orderbook_poll_interval_sec: float
    use_predict_ws: bool
    predict_ws_url: str
    market_refresh_interval_sec: float
    status_interval_sec: float
    min_edge: Decimal
    kelly_multiplier: Decimal
    conviction_floor: Decimal
    one_shot_per_window: bool
    bankroll: Decimal
    max_notional_per_order: Decimal
    max_notional_per_window: Decimal
    max_daily_notional: Decimal
    min_order_value: Decimal
    order_slippage_bps: int
    order_cooldown_sec: float
    end_blackout_sec: float
    start_grace_sec: float
    max_book_age_sec: float
    settle_delay_sec: float
    log_dir: str
    # How long an ask-fate probe follows a targeted ask after a fire signal
    # before declaring it "survived" (see AskFateTracker).
    ask_fate_track_sec: float = 15.0


def load_live_params(path: Path) -> LiveParams:
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    binance = raw.get("binance") or {}
    model_cfg = raw.get("model") or {}
    live = raw.get("live") or {}
    predict_ws = raw.get("predict_ws") or {}
    return LiveParams(
        binance_symbol=str(binance.get("symbol", "btcusdt")).lower(),
        binance_ws_url=str(binance.get("ws_url", "wss://stream.binance.com:9443/ws")).rstrip("/"),
        max_feed_age_sec=float(binance.get("max_quote_age_sec", 5.0)),
        vol_half_life_sec=float(model_cfg.get("vol_half_life_sec", 300.0)),
        vol_sample_interval_sec=float(model_cfg.get("vol_sample_interval_sec", 1.0)),
        vol_min_samples=int(model_cfg.get("vol_min_samples", 60)),
        sigma_floor_per_sqrt_sec=float(model_cfg.get("sigma_floor_per_sqrt_sec", 1e-5)),
        decision_interval_sec=float(live.get("decision_interval_sec", 0.1)),
        orderbook_poll_interval_sec=float(live.get("orderbook_poll_interval_sec", 1.0)),
        use_predict_ws=bool(predict_ws.get("enabled", True)),
        predict_ws_url=str(predict_ws.get("url", "wss://ws.predict.fun/ws")),
        market_refresh_interval_sec=float(live.get("market_refresh_interval_sec", 5.0)),
        status_interval_sec=float(live.get("status_interval_sec", 10.0)),
        min_edge=D(live.get("min_edge", "0.02")),
        kelly_multiplier=D(live.get("kelly_multiplier", "0.25")),
        conviction_floor=D(live.get("conviction_floor", "0")),
        one_shot_per_window=bool(live.get("one_shot_per_window", False)),
        bankroll=D(live.get("bankroll", "50")),
        max_notional_per_order=D(live.get("max_notional_per_order", "5.00")),
        max_notional_per_window=D(live.get("max_notional_per_window", "20.00")),
        max_daily_notional=D(live.get("max_daily_notional", "200.00")),
        min_order_value=D(live.get("min_order_value", "0.90")),
        order_slippage_bps=int(live.get("order_slippage_bps", 200)),
        order_cooldown_sec=float(live.get("order_cooldown_sec", 2.0)),
        end_blackout_sec=float(live.get("end_blackout_sec", 5.0)),
        start_grace_sec=float(live.get("start_grace_sec", 10.0)),
        max_book_age_sec=float(live.get("max_book_age_sec", 3.0)),
        settle_delay_sec=float(live.get("settle_delay_sec", 20.0)),
        log_dir=str(live.get("log_dir", "logs")),
        ask_fate_track_sec=float(live.get("ask_fate_track_sec", 15.0)),
    )


# --- pure decision logic ---------------------------------------------------------


@dataclass(frozen=True)
class TakerDecision:
    outcome: str
    fire: bool
    reason: str
    p_model: float
    ask: Optional[Decimal] = None
    ask_size: Optional[Decimal] = None
    fee_per_share: Optional[Decimal] = None
    cost_per_share: Optional[Decimal] = None
    edge: Optional[Decimal] = None
    kelly: Optional[Decimal] = None
    shares: Optional[Decimal] = None
    notional: Optional[Decimal] = None


def evaluate_taker_side(
    *,
    outcome: str,
    p_model: float,
    ask: Optional[Decimal],
    ask_size: Optional[Decimal],
    fee_rate_bps: int,
    min_edge: Decimal,
    bankroll: Decimal,
    kelly_multiplier: Decimal,
    max_notional_per_order: Decimal,
    remaining_window_notional: Decimal,
    remaining_daily_notional: Decimal,
    min_order_value: Decimal = Decimal("0.90"),
    conviction_floor: Decimal = Decimal("0"),
) -> TakerDecision:
    """Decide whether to sweep one side's best ask, and at what size.

    edge = p_model - ask - fee(ask); fires when edge >= min_edge. Notional is
    fractional Kelly on the all-in cost, capped by the per-order/window/day
    budgets and by the visible ask size (the order is fill-or-kill, so asking
    for more than the level shows would just kill). Because predict.fun rejects
    orders under ~0.90 USD, a qualifying edge is bumped up to that floor when the
    hard caps and ask depth allow it, and skipped otherwise.

    conviction_floor (0 = off) blocks the coin-flip zone: when set to c, only
    fire if the bought side's p_model >= c or <= 1 - c (i.e. skip when
    1 - c < p < c). Live data showed the 0.4-0.6 band -- cheap asks the model
    barely favours -- losing heavily, so a 0.6 floor drops it.
    """
    if ask is None or ask_size is None or ask_size <= 0:
        return TakerDecision(outcome=outcome, fire=False, reason="no_ask", p_model=p_model)
    if not Decimal("0") < ask < Decimal("1"):
        return TakerDecision(outcome=outcome, fire=False, reason="ask_out_of_range", p_model=p_model, ask=ask)

    p = D(f"{p_model:.6f}")
    if conviction_floor > 0 and (Decimal("1") - conviction_floor) < p < conviction_floor:
        return TakerDecision(outcome=outcome, fire=False, reason="below_conviction", p_model=p_model, ask=ask)
    fee_per_share = (D(fee_rate_bps) / D(10000)) * min(ask, Decimal("1") - ask)
    cost = ask + fee_per_share
    if cost >= 1:
        return TakerDecision(outcome=outcome, fire=False, reason="cost_at_or_above_one", p_model=p_model, ask=ask, fee_per_share=fee_per_share, cost_per_share=cost)
    edge = p - cost
    if edge < min_edge:
        return TakerDecision(outcome=outcome, fire=False, reason="below_min_edge", p_model=p_model, ask=ask, ask_size=ask_size, fee_per_share=fee_per_share, cost_per_share=cost, edge=edge)

    kelly = edge / (Decimal("1") - cost)
    hard_notional_cap = min(max_notional_per_order, remaining_window_notional, remaining_daily_notional)
    if hard_notional_cap <= 0:
        return TakerDecision(outcome=outcome, fire=False, reason="exposure_exhausted", p_model=p_model, ask=ask, ask_size=ask_size, fee_per_share=fee_per_share, cost_per_share=cost, edge=edge, kelly=kelly)

    # Share-grid bounds: the venue floor is a ceiling (so notional clears
    # min_order_value even after gridding), while ask depth and budget floor.
    # The venue values an order as shares x PRICE, fees excluded — confirmed
    # empirically from create_order_min_order_value_not_met rejections
    # (1.18 x 0.76 = 0.897 rejected; 1.06 x 0.85 = 0.901 accepted). Dividing by
    # all-in cost here undershot that check and got ~98% of sweeps bounced.
    min_shares = max(MIN_SHARES, (min_order_value / ask).quantize(CENT, rounding=ROUND_CEILING))
    ask_cap_shares = min(ask_size, MAX_SHARES).quantize(CENT, rounding=ROUND_FLOOR)
    budget_cap_shares = (hard_notional_cap / cost).quantize(CENT, rounding=ROUND_FLOOR)
    if ask_cap_shares < min_shares or budget_cap_shares < min_shares:
        # Ask depth or remaining budget can't fund the venue-minimum notional.
        return TakerDecision(outcome=outcome, fire=False, reason="below_min_order_value", p_model=p_model, ask=ask, ask_size=ask_size, fee_per_share=fee_per_share, cost_per_share=cost, edge=edge, kelly=kelly)

    kelly_shares = (bankroll * kelly_multiplier * kelly / cost).quantize(CENT, rounding=ROUND_FLOOR)
    shares = min(max(kelly_shares, min_shares), ask_cap_shares, budget_cap_shares)

    return TakerDecision(
        outcome=outcome,
        fire=True,
        reason="edge_above_threshold",
        p_model=p_model,
        ask=ask,
        ask_size=ask_size,
        fee_per_share=fee_per_share,
        cost_per_share=cost,
        edge=edge,
        kelly=kelly,
        shares=shares,
        notional=(shares * cost).quantize(Decimal("0.0001"), rounding=ROUND_FLOOR),
    )


def window_winner(start_price: Decimal, end_price: Decimal) -> str:
    # predict.fun BTC up/down: Up wins on a strictly higher close; treat an
    # exactly flat close as Down (conservative for Up holders).
    return "up" if end_price > start_price else "down"


# --- ask-fate instrumentation -----------------------------------------------------
#
# The 2026-07 live run lost 39% of its FOK snipes (NO_MARKET_MATCH), and the
# venue-activity counterfactual says those missed windows were the *profitable*
# pool (+10.2 vs -4.4 on fills). Whether speed can capture them depends on HOW
# each targeted ask died: consumed by a faster competitor (a race we could win)
# or cancelled by its maker (no trade ever existed). There is no public trades
# REST endpoint, so the only way to measure this is to watch each targeted ask
# in real time: on every fire signal a probe records the level, then follows
# the pushed book and the predictTrades feed until the level is gone (or
# `track_sec` elapses). `gone_ms` is the ask's lifetime after our signal — the
# survival curve over many probes IS the fill-probability-vs-latency curve.


@dataclass
class AskFateProbe:
    market_id: str
    outcome: str
    outcome_index: int          # venue outcomes[].indexSet for this side
    target_price: Decimal       # the ask we wanted, in this side's units
    initial_available: Decimal  # visible size at <= target_price at t0
    requested_shares: Decimal
    cost_per_share: str
    t0: float
    entry_p_model: float
    entry_edge: str
    entry_remaining_sec: float
    mode: str                   # dry_run | live_no_match
    consumed: Decimal = Decimal("0")  # taker buys at <= target since t0
    trades_seen: int = 0
    first_trade_ms: Optional[float] = None
    gone_ms: Optional[float] = None


class AskFateTracker:
    """Follows targeted asks after a fire signal and classifies how they died.

    Pure bookkeeping (no I/O): the engine feeds it side books and TradeEvents
    each tick; it returns finished `ask_fate` log events. Fate values:
      consumed  - competitors traded >= the size we wanted: a pure speed loss
      partial   - some traded, the rest vanished untraded
      cancelled - level vanished with zero trades: unwinnable at any speed
      survived  - still standing after track_sec: any latency would have filled
      truncated - window rolled before the verdict (gone_ms may still be set)
    """

    def __init__(self, track_sec: float = 15.0, gone_grace_sec: float = 1.5) -> None:
        # After the level disappears, keep collecting trades briefly: the book
        # snapshot showing the removal often lands before the trade print does.
        self.track_sec = track_sec
        self.gone_grace_sec = gone_grace_sec
        self.probes: List[AskFateProbe] = []

    def add(self, probe: AskFateProbe) -> None:
        self.probes.append(probe)

    def update(
        self,
        now: float,
        market_id: str,
        side_books: Dict[str, Optional[bot.PredictOrderbook]],
        trades: List[TradeEvent],
    ) -> List[Dict[str, Any]]:
        finished: List[Dict[str, Any]] = []
        keep: List[AskFateProbe] = []
        for probe in self.probes:
            if probe.market_id == market_id:
                self._apply_trades(probe, trades)
                book = side_books.get(probe.outcome)
                if book is not None and probe.gone_ms is None:
                    available = sum(
                        (level.size for level in book.asks if level.price <= probe.target_price),
                        Decimal("0"),
                    )
                    if available < MIN_SHARES:
                        probe.gone_ms = (now - probe.t0) * 1000.0
            age = now - probe.t0
            grace_over = probe.gone_ms is not None and age >= probe.gone_ms / 1000.0 + self.gone_grace_sec
            if grace_over or age >= self.track_sec:
                finished.append(self._event(probe, truncated=False))
            else:
                keep.append(probe)
        self.probes = keep
        return finished

    def flush_market(self, market_id: str, now: float) -> List[Dict[str, Any]]:
        """Finalize probes for a market we are leaving (window rollover)."""
        finished = [self._event(p, truncated=True) for p in self.probes if p.market_id == market_id]
        self.probes = [p for p in self.probes if p.market_id != market_id]
        return finished

    @staticmethod
    def _apply_trades(probe: AskFateProbe, trades: List[TradeEvent]) -> None:
        for trade in trades:
            # A taker BUY of our outcome at (or better than) our price is the
            # liquidity we wanted being eaten by someone faster. Sells and the
            # other outcome touch the bid side of this book, never our ask.
            if trade.side != "Bid" or trade.outcome_index != probe.outcome_index:
                continue
            if trade.recv_ts < probe.t0 or trade.price > probe.target_price:
                continue
            probe.consumed += trade.fill
            probe.trades_seen += 1
            ms = (trade.recv_ts - probe.t0) * 1000.0
            if probe.first_trade_ms is None or ms < probe.first_trade_ms:
                probe.first_trade_ms = ms

    def _event(self, probe: AskFateProbe, *, truncated: bool) -> Dict[str, Any]:
        if probe.gone_ms is None:
            fate = "truncated" if truncated else "survived"
        elif probe.trades_seen == 0:
            fate = "cancelled"
        elif probe.consumed >= min(probe.requested_shares, probe.initial_available):
            fate = "consumed"
        else:
            fate = "partial"
        return {
            "event_type": "ask_fate",
            "mode": probe.mode,
            "market_id": probe.market_id,
            "outcome": probe.outcome,
            "target_price": str(probe.target_price),
            "initial_available": str(probe.initial_available),
            "requested_shares": str(probe.requested_shares),
            "cost_per_share": probe.cost_per_share,
            # FOK asks for all-or-nothing: requesting more than the visible
            # ladder holds can never fill, whatever our latency.
            "fok_oversize": probe.requested_shares > probe.initial_available,
            "fate": fate,
            "gone_ms": round(probe.gone_ms, 1) if probe.gone_ms is not None else None,
            "consumed": str(probe.consumed),
            "trades_seen": probe.trades_seen,
            "first_trade_ms": round(probe.first_trade_ms, 1) if probe.first_trade_ms is not None else None,
            "entry_p_model": round(probe.entry_p_model, 6),
            "entry_edge": probe.entry_edge,
            "entry_remaining_sec": probe.entry_remaining_sec,
            "track_sec": self.track_sec,
            "truncated": truncated,
        }


# --- live engine ------------------------------------------------------------------


@dataclass
class PendingSettlement:
    market_id: str
    outcome: str
    shares: Decimal
    cost_per_share: Decimal
    window_end_ms: int
    submitted: bool
    settle_at_ms: int
    attempts: int = 0
    # Entry context carried through to the settlement log line, so win rates
    # can be sliced by entry timing (first vs second half of the window)
    # without joining order events.
    entry_remaining_sec: float = 0.0
    entry_p_model: float = 0.0
    entry_edge: str = ""


@dataclass
class EngineState:
    market: Optional[Dict[str, Any]] = None
    market_id: str = ""
    window_start_ms: Optional[int] = None
    window_end_ms: Optional[int] = None
    fee_rate_bps: int = 0
    up_token: str = ""
    down_token: str = ""
    start_price: Optional[Decimal] = None
    start_price_source: str = ""
    book: Optional[bot.PredictOrderbook] = None
    book_ts: float = 0.0
    book_attempt_ts: float = 0.0
    book_source: str = ""
    window_notional: Decimal = Decimal("0")
    daily_notional: Decimal = Decimal("0")
    day_key: str = ""
    cooldowns: Dict[str, float] = field(default_factory=dict)
    # Outcomes ("up"/"down") already bought in the current window. Buying both
    # sides of one window locks in a guaranteed loss (combined cost > 1.00 at
    # settlement), so this blocks the opposite side once one is taken.
    window_sides: Set[str] = field(default_factory=set)
    pending: List[PendingSettlement] = field(default_factory=list)
    paper_pnl: Decimal = Decimal("0")
    live_pnl: Decimal = Decimal("0")
    settled_wins: int = 0
    settled_losses: int = 0
    orders_fired: int = 0


class LiveEngine:
    def __init__(
        self,
        *,
        cfg: bot.MarketConfig,
        params: LiveParams,
        feed: BinanceFeed,
        public_client: bot.PredictPublicClient,
        book_feed: Optional[PredictOrderbookFeed] = None,
        submit_enabled: bool = False,
        private_client: Optional[bot.PredictPrivateClient] = None,
        maker_address: str = "",
        private_key: str = "",
        signing_model: str = "predict_account",
        order_builder: Optional[Any] = None,
        account_config: Optional["pa.AccountConfig"] = None,
        wake: Optional[threading.Event] = None,
    ) -> None:
        self.cfg = cfg
        self.params = params
        self.feed = feed
        self.public = public_client
        self.book_feed = book_feed
        self.submit_enabled = submit_enabled
        self.private = private_client
        self.maker_address = maker_address
        self.private_key = private_key
        self.signing_model = signing_model
        self.order_builder = order_builder
        self.account_config = account_config
        # Set by the feed threads on every new message; lets the loop react the
        # instant fresh data lands instead of waiting out a fixed poll interval.
        self._wake = wake or threading.Event()
        self.state = EngineState()
        self._last_market_refresh = 0.0
        self._last_status = 0.0
        self._last_error_log = 0.0
        self._consecutive_errors = 0
        self._block_reason = "starting"
        # Hot-path latency instrumentation: per-tick compute time (ms) since the
        # last status emit, and sign/POST timing of the most recent submission.
        self._tick_ms: List[float] = []
        self._last_submit_timing: Optional[Dict[str, Any]] = None
        # Ask-fate probes: follow each targeted ask after a fire signal to
        # learn whether it was consumed by a competitor or cancelled.
        self._fate = AskFateTracker(track_sec=params.ask_fate_track_sec)
        self._trades_cursor = 0

    # -- logging ----------------------------------------------------------------

    def log(self, payload: Dict[str, Any]) -> None:
        record = {"ts": dt.datetime.now(dt.timezone.utc).isoformat(timespec="milliseconds"), **payload}
        line = json.dumps(record, ensure_ascii=False, default=str)
        print(line, flush=True)
        log_dir = Path(self.params.log_dir)
        log_dir.mkdir(parents=True, exist_ok=True)
        log_file = log_dir / f"live_{dt.datetime.now(dt.timezone.utc):%Y%m%d}.jsonl"
        with log_file.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")

    def _log_error(self, event_type: str, exc: Exception, **extra: Any) -> None:
        now = time.time()
        if now - self._last_error_log < 2.0:
            return
        self._last_error_log = now
        self.log({"event_type": event_type, "error": f"{type(exc).__name__}: {exc}", **extra})

    # -- main loop ----------------------------------------------------------------

    def run(self, duration_sec: float = 0.0) -> None:
        started = time.time()
        self.log(
            {
                "event_type": "engine_start",
                "mode": "live" if self.submit_enabled else "dry_run",
                "venue": self.cfg.venue,
                "asset": self.cfg.target_asset,
                "window_minutes": self.cfg.target_minutes,
                "min_edge": str(self.params.min_edge),
                "kelly_multiplier": str(self.params.kelly_multiplier),
                "bankroll": str(self.params.bankroll),
            }
        )
        try:
            while True:
                if duration_sec > 0 and time.time() - started >= duration_sec:
                    break
                tick_t0 = time.perf_counter()
                try:
                    self.tick()
                    self._consecutive_errors = 0
                except KeyboardInterrupt:
                    raise
                except Exception as exc:
                    self._consecutive_errors += 1
                    self._log_error("engine_error", exc, consecutive=self._consecutive_errors)
                    if self._consecutive_errors >= 200:
                        self.log({"event_type": "engine_halt", "reason": "too_many_consecutive_errors"})
                        break
                finally:
                    self._tick_ms.append((time.perf_counter() - tick_t0) * 1000.0)
                    if len(self._tick_ms) > 5000:  # bound memory between status emits
                        del self._tick_ms[:2500]
                # Sleep only until the next feed push (Binance mid or predict.fun
                # book), not a fixed interval; decision_interval_sec is now just
                # the idle-heartbeat ceiling for housekeeping (market refresh,
                # settlement checks, status logs) when no message arrives.
                self._wake.wait(timeout=self.params.decision_interval_sec)
                self._wake.clear()
        except KeyboardInterrupt:
            self.log({"event_type": "engine_stop", "reason": "keyboard_interrupt"})
        finally:
            self._emit_status(force=True)
            self.log(
                {
                    "event_type": "engine_summary",
                    "orders_fired": self.state.orders_fired,
                    "paper_pnl": str(self.state.paper_pnl),
                    "live_pnl": str(self.state.live_pnl),
                    "settled_wins": self.state.settled_wins,
                    "settled_losses": self.state.settled_losses,
                    "pending_settlements": len(self.state.pending),
                }
            )

    def tick(self) -> None:
        now = time.time()
        now_ms = int(now * 1000)
        self._roll_day(now)
        self._settle_pending(now_ms)
        self._refresh_market(now, now_ms)
        self._resolve_start_price(now_ms)
        self._poll_book(now)
        self._update_ask_fates(now)
        self._decide(now, now_ms)
        self._emit_status()

    # -- daily rollover ---------------------------------------------------------

    def _roll_day(self, now: float) -> None:
        day_key = dt.datetime.fromtimestamp(now, dt.timezone.utc).strftime("%Y-%m-%d")
        if self.state.day_key and day_key != self.state.day_key:
            self.log({"event_type": "daily_roll", "previous_day": self.state.day_key, "daily_notional": str(self.state.daily_notional)})
            self.state.daily_notional = Decimal("0")
        self.state.day_key = day_key

    # -- market discovery ---------------------------------------------------------

    def _refresh_market(self, now: float, now_ms: int) -> None:
        state = self.state
        window_ended = state.window_end_ms is not None and now_ms >= state.window_end_ms
        due = now - self._last_market_refresh >= self.params.market_refresh_interval_sec
        if state.market is not None and not window_ended and not due:
            return
        self._last_market_refresh = now
        markets = self.public.get_crypto_up_down_markets()
        selected = bot.select_active_predict_market(
            markets, asset=self.cfg.target_asset, minutes=self.cfg.target_minutes, now_ms=now_ms
        )
        if selected is None:
            if state.market is not None:
                self.log({"event_type": "no_active_market"})
            self._flush_ask_fates(state.market_id, now)
            state.market = None
            state.market_id = ""
            return

        market_id = str(selected.get("id"))
        if market_id != state.market_id:
            self._flush_ask_fates(state.market_id, now)
            start_ms, end_ms, window_source = bot.parse_predict_market_window(selected)
            if self.book_feed is not None:
                try:
                    self.book_feed.set_market(int(market_id))
                except (TypeError, ValueError):
                    pass
            state.market = selected
            state.market_id = market_id
            state.window_start_ms = start_ms
            state.window_end_ms = end_ms
            state.fee_rate_bps = int(selected.get("feeRateBps") or 0)
            state.up_token = bot.predict_token_for_outcome(selected, "up")
            state.down_token = bot.predict_token_for_outcome(selected, "down")
            state.start_price = None
            state.start_price_source = ""
            state.book = None
            state.book_ts = 0.0
            state.book_attempt_ts = 0.0
            state.window_notional = Decimal("0")
            state.cooldowns.clear()
            state.window_sides.clear()
            self.log(
                {
                    "event_type": "market_switch",
                    "market_id": market_id,
                    "category_slug": selected.get("categorySlug"),
                    "title": selected.get("title"),
                    "window_start_ms": start_ms,
                    "window_end_ms": end_ms,
                    "window_source": window_source,
                    "fee_rate_bps": state.fee_rate_bps,
                }
            )
        else:
            state.market = selected  # refresh variantData (startPrice may have filled in)

    def _resolve_start_price(self, now_ms: int) -> None:
        state = self.state
        if state.market is None or state.start_price_source == "official":
            return
        variant = state.market.get("variantData") or {}
        official = variant.get("startPrice")
        if official is not None:
            new_price = D(str(official))
            self.log(
                {
                    "event_type": "start_price",
                    "market_id": state.market_id,
                    "start_price": str(new_price),
                    "source": "official",
                    "replaced_provisional": str(state.start_price) if state.start_price is not None else None,
                }
            )
            state.start_price = new_price
            state.start_price_source = "official"
            return
        if state.start_price is None and state.window_start_ms is not None:
            provisional = self.feed.mid_at(state.window_start_ms / 1000.0, tolerance_sec=self.params.start_grace_sec)
            if provisional is not None:
                state.start_price = D(f"{provisional:.2f}")
                state.start_price_source = "binance_provisional"
                self.log(
                    {
                        "event_type": "start_price",
                        "market_id": state.market_id,
                        "start_price": str(state.start_price),
                        "source": "binance_provisional",
                    }
                )

    # -- orderbook ---------------------------------------------------------------

    def _poll_book(self, now: float) -> None:
        state = self.state
        if state.market is None:
            return
        # Prefer the pushed WebSocket book; it updates on every change instead of
        # once per REST poll, which is the whole point of the latency rework.
        if self.book_feed is not None:
            ws_book, ws_ts = self.book_feed.latest_book(state.market_id)
            if ws_book is not None and now - ws_ts <= self.params.max_book_age_sec:
                state.book = ws_book
                state.book_ts = ws_ts
                state.book_source = "ws"
                return
        # REST fallback (rate-limited): WS not connected yet, resubscribing after a
        # window roll, or its book went stale.
        if now - state.book_attempt_ts < self.params.orderbook_poll_interval_sec:
            return
        state.book_attempt_ts = now
        try:
            state.book = self.public.get_orderbook(state.market_id)
            state.book_ts = now
            state.book_source = "rest"
        except Exception as exc:
            self._log_error("orderbook_error", exc, market_id=state.market_id)

    # -- ask-fate probes ---------------------------------------------------------

    def _update_ask_fates(self, now: float) -> None:
        state = self.state
        trades: List[TradeEvent] = []
        if self.book_feed is not None and state.market_id:
            trades, self._trades_cursor = self.book_feed.trades_since(state.market_id, self._trades_cursor)
        if not self._fate.probes:
            return
        side_books: Dict[str, Optional[bot.PredictOrderbook]] = {"up": None, "down": None}
        if state.book is not None:
            side_books["up"] = bot.target_book_for_outcome(state.book, "up")
            side_books["down"] = bot.target_book_for_outcome(state.book, "down")
        for event in self._fate.update(now, state.market_id, side_books, trades):
            self.log(event)

    def _flush_ask_fates(self, market_id: str, now: float) -> None:
        if not market_id:
            return
        for event in self._fate.flush_market(market_id, now):
            self.log(event)

    def _outcome_index(self, outcome: str) -> int:
        # predictTrades taker.outcomeIndex matches outcomes[].indexSet
        # (observed: 1 = Up, 2 = Down); fall back to that convention.
        try:
            entry = bot.predict_outcome_entry(self.state.market or {}, outcome)
            return int(entry.get("indexSet") or 0) or (1 if outcome == "up" else 2)
        except (ValueError, TypeError):
            return 1 if outcome == "up" else 2

    def _add_ask_fate_probe(self, decision: TakerDecision, ask_levels: list, now: float, now_ms: int, mode: str) -> None:
        state = self.state
        if decision.ask is None or decision.shares is None:
            return
        initial_available = sum(
            (size for price, size in ask_levels if price <= decision.ask),
            Decimal("0"),
        )
        self._fate.add(
            AskFateProbe(
                market_id=state.market_id,
                outcome=decision.outcome,
                outcome_index=self._outcome_index(decision.outcome),
                target_price=decision.ask,
                initial_available=initial_available,
                requested_shares=decision.shares,
                cost_per_share=str(decision.cost_per_share),
                t0=now,
                entry_p_model=decision.p_model,
                entry_edge=str(decision.edge),
                entry_remaining_sec=round((state.window_end_ms - now_ms) / 1000.0, 1) if state.window_end_ms else 0.0,
                mode=mode,
            )
        )

    # -- decision ----------------------------------------------------------------

    def _decide(self, now: float, now_ms: int) -> None:
        state = self.state
        snap = self.feed.snapshot()

        self._block_reason = ""
        self._last_snap = snap
        self._last_p_up: Optional[float] = None

        if state.market is None:
            self._block_reason = "no_market"
            return
        if snap is None or snap.age_sec(now) > self.params.max_feed_age_sec:
            self._block_reason = "feed_stale"
            return
        if not snap.vol_ready:
            self._block_reason = "vol_warmup"
            return
        if state.start_price is None:
            self._block_reason = "start_price_missing"
            return
        if state.window_end_ms is None:
            self._block_reason = "window_unknown"
            return
        remaining_sec = (state.window_end_ms - now_ms) / 1000.0
        if remaining_sec <= self.params.end_blackout_sec:
            self._block_reason = "end_blackout"
            return
        if state.book is None or now - state.book_ts > self.params.max_book_age_sec:
            self._block_reason = "book_stale"
            return

        p_up = prob_close_above_open(
            snap.mid, float(state.start_price), snap.sigma_per_sqrt_sec, remaining_sec
        )
        self._last_p_up = p_up

        # One-shot mode: a single position per window, no scaling, no re-entry
        # (ride it to settlement and leave the market alone afterwards).
        if self.params.one_shot_per_window and state.window_sides:
            return

        for outcome in ("up", "down"):
            # Never buy both sides of the same window: once one side is taken,
            # sniping the opposite side just buys a hedge at a combined premium
            # (cost > 1.00), a guaranteed loss. Same side may still scale up
            # (unless one_shot_per_window blocked the window above).
            opposite = "down" if outcome == "up" else "up"
            if opposite in state.window_sides:
                continue
            cooldown_at = state.cooldowns.get(outcome, 0.0)
            if now - cooldown_at < self.params.order_cooldown_sec:
                continue
            side_book = bot.target_book_for_outcome(state.book, outcome)
            level = side_book.asks[0] if side_book.asks else None
            decision = evaluate_taker_side(
                outcome=outcome,
                p_model=p_up if outcome == "up" else 1.0 - p_up,
                ask=level.price if level else None,
                ask_size=level.size if level else None,
                fee_rate_bps=state.fee_rate_bps,
                min_edge=self.params.min_edge,
                bankroll=self.params.bankroll,
                kelly_multiplier=self.params.kelly_multiplier,
                max_notional_per_order=self.params.max_notional_per_order,
                remaining_window_notional=self.params.max_notional_per_window - state.window_notional,
                remaining_daily_notional=self.params.max_daily_notional - state.daily_notional,
                min_order_value=self.params.min_order_value,
                conviction_floor=self.params.conviction_floor,
            )
            if decision.fire:
                self._fire(decision, now, now_ms)

    # -- order firing -------------------------------------------------------------

    def _fire(self, decision: TakerDecision, now: float, now_ms: int) -> None:
        state = self.state
        token_id = state.up_token if decision.outcome == "up" else state.down_token
        # MARKET taker sweep: pass the visible ask ladder so the SDK can walk it
        # and size the fill-or-kill order with a slippage bound.
        side_book = bot.target_book_for_outcome(state.book, decision.outcome) if state.book else None
        ask_levels = [(level.price, level.size) for level in side_book.asks] if side_book else []
        event: Dict[str, Any] = {
            "event_type": "order_intent",
            "mode": "live" if self.submit_enabled else "dry_run",
            "strategy": "MARKET",
            "market_id": state.market_id,
            "outcome": decision.outcome,
            "side": "buy",
            "ask": str(decision.ask),
            "ask_size": str(decision.ask_size),
            "slippage_bps": self.params.order_slippage_bps,
            "shares": str(decision.shares),
            "notional_incl_fee": str(decision.notional),
            "p_model": round(decision.p_model, 6),
            "edge": str(decision.edge),
            "kelly": str(decision.kelly),
            "fee_per_share": str(decision.fee_per_share),
            "fee_rate_bps": state.fee_rate_bps,
            "start_price": str(state.start_price),
            "start_price_source": state.start_price_source,
            "remaining_sec": round((state.window_end_ms - now_ms) / 1000.0, 1) if state.window_end_ms else None,
            "mid": self._last_snap.mid if self._last_snap else None,
            "sigma_per_sqrt_sec": self._last_snap.sigma_per_sqrt_sec if self._last_snap else None,
        }

        submitted = False
        fill_shares = decision.shares
        fill_cost = decision.cost_per_share
        if self.submit_enabled:
            self._last_submit_timing = None
            try:
                response = self._submit_order(token_id, decision.shares, ask_levels)
                event["response"] = response
                event["timing_ms"] = self._last_submit_timing
                # POST success is NOT a fill: matching is asynchronous. Confirm
                # before booking anything, or phantom fills poison the ledger,
                # burn the one-shot bullet, and eat the daily budget.
                fill_status, activity = self._confirm_fill(state.market_id)
                event["fill_status"] = fill_status
                if fill_status == "no_match":
                    event["event_type"] = "order_no_match"
                    self.log(event)
                    # Lost the FOK race: no position, no exposure, and the
                    # window's bullet is NOT spent. Cool down and re-arm.
                    # Probe the ask we just lost: t0 is the fire time, so the
                    # winning competitor's print (if any) lands in the probe.
                    self._add_ask_fate_probe(decision, ask_levels, now, now_ms, "live_no_match")
                    state.cooldowns[decision.outcome] = now
                    return
                event["event_type"] = "order_submitted"
                if activity is not None:
                    # Book venue truth: fees are charged in shares, so the
                    # redeemable position is amountFilled - fee_shares, and the
                    # cash stake is amountFilled x price.
                    try:
                        wei = Decimal(10) ** 18
                        amount = Decimal(activity.get("amountFilled") or 0) / wei
                        fee_sh = Decimal(((activity.get("order") or {}).get("fee") or {}).get("amount") or 0) / wei
                        px = Decimal((activity.get("order") or {}).get("price") or 0) / wei
                        if amount > 0 and px > 0 and amount > fee_sh:
                            fill_shares = amount - fee_sh
                            fill_cost = (amount * px) / fill_shares
                            event["fill_shares_net"] = str(fill_shares)
                            event["fill_cost_per_share"] = str(fill_cost)
                    except (ArithmeticError, TypeError, ValueError):
                        pass
                submitted = True
            except bot.PredictAPIError as exc:
                event["event_type"] = "order_rejected"
                event["error"] = str(exc)
                event["timing_ms"] = self._last_submit_timing
                self.log(event)
                # Even a rejected sweep burns the moment; cool down briefly so we
                # do not hammer the venue with the same stale signal.
                state.cooldowns[decision.outcome] = now
                return
            except Exception as exc:
                event["event_type"] = "order_error"
                event["error"] = f"{type(exc).__name__}: {exc}"
                self.log(event)
                state.cooldowns[decision.outcome] = now
                return

        self.log(event)
        if not self.submit_enabled:
            # Dry-run never takes the ask, so its natural lifetime from t0 is
            # exactly the window a real order would have had to land in.
            self._add_ask_fate_probe(decision, ask_levels, now, now_ms, "dry_run")
        # Track exposure for both dry-run (paper) and live fills. A killed FOK
        # would overstate live exposure slightly, but erring toward *less*
        # subsequent size is the safe direction; the JSONL response field keeps
        # the ground truth for reconciliation.
        state.orders_fired += 1
        state.window_notional += decision.notional
        state.daily_notional += decision.notional
        state.cooldowns[decision.outcome] = now
        # Mark this side taken so the opposite side is blocked for the window.
        state.window_sides.add(decision.outcome)
        state.pending.append(
            PendingSettlement(
                market_id=state.market_id,
                outcome=decision.outcome,
                shares=fill_shares,
                cost_per_share=fill_cost,
                window_end_ms=state.window_end_ms or now_ms,
                submitted=submitted,
                settle_at_ms=(state.window_end_ms or now_ms) + int(self.params.settle_delay_sec * 1000),
                entry_remaining_sec=round((state.window_end_ms - now_ms) / 1000.0, 1) if state.window_end_ms else 0.0,
                entry_p_model=decision.p_model,
                entry_edge=str(decision.edge),
            )
        )

    def _confirm_fill(self, market_id: str) -> tuple[str, Optional[Dict[str, Any]]]:
        """Resolve the async FOK match result for our order in market_id.

        predict.fun returns POST /v1/orders success *before* matching; a killed
        FOK surfaces only later as a NO_MARKET_MATCH activity entry. Treating
        POST-OK as filled produced phantom positions (11 of 20 "fills" on
        2026-07-19 never matched), so poll /v1/account/activity briefly and
        return ("filled", entry) / ("no_match", entry) / ("unknown", None).
        """
        if self.private is None:
            return "unknown", None
        for delay in (0.8, 1.5, 3.0):
            time.sleep(delay)
            try:
                payload = self.private.get_json("/v1/account/activity?limit=20")
            except Exception:
                continue
            for entry in payload.get("data") or []:
                if str((entry.get("market") or {}).get("id")) != str(market_id):
                    continue
                name = entry.get("name")
                if name == "MATCH_SUCCESS":
                    return "filled", entry
                if name == "NO_MARKET_MATCH":
                    return "no_match", entry
                # CREATE only so far: matching still in flight; keep polling.
        return "unknown", None

    def _submit_order(self, token_id: str, shares: Decimal, ask_levels: list) -> Dict[str, Any]:
        if self.private is None or self.order_builder is None:
            raise RuntimeError("live submission requires an authenticated client and an SDK order builder")
        market = self.state.market or {}
        # predict.fun only allows fill-or-kill on MARKET orders; the SDK builds
        # and (Kernel/ERC-1271 for a Predict Account) signs it.
        sign_t0 = time.perf_counter()
        payload = pa.signed_market_order_payload(
            self.order_builder,
            market=market,
            token_id=token_id,
            shares=shares,
            ask_levels=ask_levels,
            fee_rate_bps=self.state.fee_rate_bps,
            slippage_bps=self.params.order_slippage_bps,
            side="buy",
        )
        sign_ms = (time.perf_counter() - sign_t0) * 1000.0
        post_t0 = time.perf_counter()
        try:
            try:
                return self.private.post_json("/v1/orders", payload)
            except bot.PredictAPIError as exc:
                if exc.status != 401:
                    raise
                # JWT expired mid-session: re-authenticate once and retry.
                self._reauthenticate()
                return self.private.post_json("/v1/orders", payload)
        finally:
            # Recorded even on rejection so order_rejected events carry timing.
            self._last_submit_timing = {
                "sign_ms": round(sign_ms, 1),
                "post_ms": round((time.perf_counter() - post_t0) * 1000.0, 1),
            }

    def _reauthenticate(self) -> None:
        if self.signing_model == "predict_account" and self.account_config is not None:
            pa.authenticate(self.order_builder, self.account_config, self.private)
        else:
            message = self.private.get_auth_message()
            signature, signer = bot.sign_predict_auth_message(message, self.private_key)
            self.private.authenticate(signer=signer, message=message, signature=signature)

    # -- settlement tracking --------------------------------------------------------

    def _settle_pending(self, now_ms: int) -> None:
        state = self.state
        if not state.pending:
            return
        market_cache: Dict[str, Dict[str, Any]] = {}
        remaining: List[PendingSettlement] = []
        for item in state.pending:
            if now_ms < item.settle_at_ms:
                remaining.append(item)
                continue
            try:
                market = market_cache.get(item.market_id)
                if market is None:
                    market = self.public.get_market(item.market_id)
                    market_cache[item.market_id] = market
            except Exception as exc:
                self._log_error("settlement_fetch_error", exc, market_id=item.market_id)
                item.attempts += 1
                item.settle_at_ms = now_ms + 30_000
                remaining.append(item)
                continue
            variant = market.get("variantData") or {}
            start_raw = variant.get("startPrice")
            end_raw = variant.get("endPrice")
            if start_raw is None or end_raw is None:
                item.attempts += 1
                if item.attempts >= 20:
                    self.log({"event_type": "settlement_unknown", "market_id": item.market_id, "outcome": item.outcome, "shares": str(item.shares)})
                    continue
                item.settle_at_ms = now_ms + 30_000
                remaining.append(item)
                continue
            winner = window_winner(D(str(start_raw)), D(str(end_raw)))
            won = item.outcome == winner
            pnl = item.shares * ((Decimal("1") - item.cost_per_share) if won else -item.cost_per_share)
            if item.submitted:
                state.live_pnl += pnl
            else:
                state.paper_pnl += pnl
            if won:
                state.settled_wins += 1
            else:
                state.settled_losses += 1
            half_sec = self.cfg.target_minutes * 30  # half of the window, in seconds
            self.log(
                {
                    "event_type": "settlement",
                    "market_id": item.market_id,
                    "outcome": item.outcome,
                    "winner": winner,
                    "won": won,
                    "shares": str(item.shares),
                    "cost_per_share": str(item.cost_per_share),
                    "pnl": str(pnl),
                    "entry_remaining_sec": item.entry_remaining_sec,
                    "entry_phase": "first_half" if item.entry_remaining_sec > half_sec else "second_half",
                    "entry_p_model": round(item.entry_p_model, 4),
                    "entry_edge": item.entry_edge,
                    "mode": "live" if item.submitted else "paper",
                    "start_price": str(start_raw),
                    "end_price": str(end_raw),
                    "cum_paper_pnl": str(state.paper_pnl),
                    "cum_live_pnl": str(state.live_pnl),
                    "record": f"{state.settled_wins}W-{state.settled_losses}L",
                }
            )
        state.pending = remaining

    # -- status ------------------------------------------------------------------

    def _emit_status(self, force: bool = False) -> None:
        now = time.time()
        if not force and now - self._last_status < self.params.status_interval_sec:
            return
        self._last_status = now
        state = self.state
        snap: Optional[FeedSnapshot] = getattr(self, "_last_snap", None)
        book = state.book
        # Tick compute-time stats since the last status (p50/p95/max in ms).
        # p50 is the pure decision loop; max includes ticks that did REST work
        # (market refresh, settlement fetches).
        tick_ms: Optional[Dict[str, Any]] = None
        if self._tick_ms:
            xs = sorted(self._tick_ms)
            tick_ms = {
                "n": len(xs),
                "p50": round(xs[len(xs) // 2], 3),
                "p95": round(xs[min(len(xs) - 1, int(len(xs) * 0.95))], 3),
                "max": round(xs[-1], 3),
            }
            self._tick_ms.clear()
        up_ask = str(book.asks[0].price) if book and book.asks else None
        up_bid = str(book.bids[0].price) if book and book.bids else None
        self.log(
            {
                "event_type": "status",
                "block_reason": self._block_reason or None,
                "market_id": state.market_id or None,
                "mid": snap.mid if snap else None,
                "feed_age_sec": round(snap.age_sec(now), 2) if snap else None,
                "sigma_per_sqrt_sec": snap.sigma_per_sqrt_sec if snap else None,
                "vol_ready": snap.vol_ready if snap else False,
                "start_price": str(state.start_price) if state.start_price is not None else None,
                "start_price_source": state.start_price_source or None,
                "p_up": round(self._last_p_up, 4) if getattr(self, "_last_p_up", None) is not None else None,
                "up_bid": up_bid,
                "up_ask": up_ask,
                "book_source": state.book_source or None,
                "book_ws_connected": self.book_feed.connected if self.book_feed else None,
                "book_ws_msgs": self.book_feed.message_count if self.book_feed else None,
                "book_age_sec": round(now - state.book_ts, 2) if state.book_ts else None,
                "remaining_sec": round((state.window_end_ms - now * 1000) / 1000.0, 1) if state.window_end_ms else None,
                "window_notional": str(state.window_notional),
                "daily_notional": str(state.daily_notional),
                "orders_fired": state.orders_fired,
                "pending_settlements": len(state.pending),
                "paper_pnl": str(state.paper_pnl),
                "live_pnl": str(state.live_pnl),
                "tick_ms": tick_ms,
                "feed_error": self.feed.last_error or None,
            }
        )


# --- CLI ---------------------------------------------------------------------------


def main() -> int:
    parser = argparse.ArgumentParser(description="Binance-fed model-taker bot for predict.fun BTC 15-minute markets")
    parser.add_argument("--config", default="config.example.yaml")
    parser.add_argument("--env-file", default=".env.local")
    parser.add_argument("--duration", type=float, default=0.0, help="Run for N seconds then exit (0 = run until interrupted)")
    parser.add_argument("--submit", action="store_true", help="Submit real orders; also requires dry_run: false in the config")
    parser.add_argument("--log-dir", default="", help="Override live.log_dir from the config")
    args = parser.parse_args()

    config_path = Path(args.config)
    env_file = Path(args.env_file)
    cfg = bot.load_config(config_path)
    params = load_live_params(config_path)
    if args.log_dir:
        params = LiveParams(**{**params.__dict__, "log_dir": args.log_dir})
    if cfg.venue != "predictfun":
        parser.error(f"live.py only supports venue predictfun, got {cfg.venue}")

    api_key = bot.predict_api_key(env_file)
    if not api_key and cfg.predict_api.base_url.rstrip("/") == bot.PREDICT_MAINNET_API:
        print(json.dumps({"event_type": "warning", "message": "PREDICT_API_KEY missing; mainnet reads will fail"}), flush=True)
    public_client = bot.PredictPublicClient(base_url=cfg.predict_api.base_url, api_key=api_key)

    submit_enabled = False
    private_client: Optional[bot.PredictPrivateClient] = None
    maker_address = ""
    private_key = ""
    signing_model = cfg.predict_account.signing_model
    order_builder: Optional[Any] = None
    account_config: Optional[pa.AccountConfig] = None
    if args.submit:
        if cfg.dry_run:
            parser.error("--submit requires dry_run: false in the config (explicit double opt-in)")
        private_key = bot.env_or_file_value("EOA_PRIVATE_KEY", env_file)
        if not private_key:
            parser.error(f"--submit requires EOA_PRIVATE_KEY in the environment or {env_file}")
        private_client = bot.PredictPrivateClient(base_url=cfg.predict_api.base_url, api_key=api_key)
        if signing_model == "predict_account":
            # Smart-wallet path: SDK signs Kernel/ERC-1271 orders and we auth as
            # the Predict Account. make_order_builder verifies on-chain ownership.
            account_config = pa.load_account_config(cfg, env_file)
            order_builder = pa.make_order_builder(account_config)
            pa.authenticate(order_builder, account_config, private_client)
            maker_address = account_config.predict_account
        else:
            maker_address = cfg.predict_account.maker_address
            if not maker_address or bot.is_placeholder(maker_address):
                parser.error("--submit (eoa) requires predictfun_account.maker_address in the config")
            from predict_sdk import ChainId, OrderBuilder

            order_builder = OrderBuilder.make(ChainId(cfg.predict_api.chain_id), private_key)
            message = private_client.get_auth_message()
            signature, signer = bot.sign_predict_auth_message(message, private_key)
            private_client.authenticate(signer=signer, message=message, signature=signature)
        submit_enabled = True

    vol = EwmaVolEstimator(
        half_life_sec=params.vol_half_life_sec,
        sample_interval_sec=params.vol_sample_interval_sec,
        min_samples=params.vol_min_samples,
        sigma_floor_per_sqrt_sec=params.sigma_floor_per_sqrt_sec,
    )
    # Shared by both feeds and the engine so a new Binance tick or predict.fun
    # book push wakes the decision loop immediately instead of it waiting out
    # a fixed poll interval.
    wake_event = threading.Event()
    feed = BinanceFeed(symbol=params.binance_symbol, ws_base_url=params.binance_ws_url, vol=vol, wake=wake_event)
    feed.start()

    book_feed: Optional[PredictOrderbookFeed] = None
    if params.use_predict_ws:
        if api_key:
            book_feed = PredictOrderbookFeed(api_key=api_key, ws_url=params.predict_ws_url, wake=wake_event)
            book_feed.start()
        else:
            print(json.dumps({"event_type": "warning", "message": "predict_ws enabled but PREDICT_API_KEY missing; falling back to REST book polling"}), flush=True)

    try:
        if not feed.wait_for_first_tick(30.0):
            raise SystemExit(f"no Binance ticks within 30s (last error: {feed.last_error or 'none'})")
        engine = LiveEngine(
            cfg=cfg,
            params=params,
            feed=feed,
            public_client=public_client,
            book_feed=book_feed,
            submit_enabled=submit_enabled,
            private_client=private_client,
            maker_address=maker_address,
            private_key=private_key,
            signing_model=signing_model,
            order_builder=order_builder,
            account_config=account_config,
            wake=wake_event,
        )
        engine.run(duration_sec=args.duration)
    finally:
        feed.stop()
        if book_feed is not None:
            book_feed.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
