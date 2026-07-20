import time
from decimal import Decimal
from pathlib import Path

import bot
import live
from binance_feed import FeedSnapshot
from bot import OrderbookLevel, PredictOrderbook
from live import MAX_SHARES, evaluate_taker_side, window_winner

D = Decimal

CONFIG = Path(__file__).resolve().parents[1] / "config.example.yaml"

DEFAULTS = dict(
    fee_rate_bps=200,
    min_edge=D("0.02"),
    bankroll=D("100"),
    kelly_multiplier=D("0.5"),
    max_notional_per_order=D("5.00"),
    remaining_window_notional=D("20.00"),
    remaining_daily_notional=D("200.00"),
)


def evaluate(**overrides):
    kwargs = dict(
        outcome="up",
        p_model=0.60,
        ask=D("0.50"),
        ask_size=D("1000"),
        **DEFAULTS,
    )
    kwargs.update(overrides)
    return evaluate_taker_side(**kwargs)


def test_no_ask_blocks():
    decision = evaluate(ask=None, ask_size=None)
    assert not decision.fire
    assert decision.reason == "no_ask"


def test_edge_math_and_fire():
    # fee = 200bps * min(0.50, 0.50) = 0.01 per share; cost = 0.51; edge = 0.09.
    decision = evaluate()
    assert decision.fire
    assert decision.fee_per_share == D("0.01")
    assert decision.cost_per_share == D("0.51")
    assert decision.edge == D("0.09")
    # Kelly = 0.09/0.49; budget = min(100*0.5*kelly, 5.00, ...) = 5.00;
    # shares = floor(5.00/0.51, 0.01) = 9.80.
    assert decision.shares == D("9.80")
    assert decision.notional == D("4.9980")


def test_below_min_edge_blocks():
    decision = evaluate(p_model=0.525)  # edge = 0.525 - 0.51 = 0.015 < 0.02
    assert not decision.fire
    assert decision.reason == "below_min_edge"
    assert decision.edge == D("0.015")


def test_fee_uses_min_price_side():
    # ask 0.90: fee = 0.02 * min(0.90, 0.10) = 0.002; cost = 0.902.
    decision = evaluate(p_model=0.95, ask=D("0.90"))
    assert decision.fire
    assert decision.fee_per_share == D("0.002")
    assert decision.cost_per_share == D("0.902")


def test_kelly_budget_caps_before_max_notional():
    # Small edge: kelly = 0.03/0.49, bankroll*mult*kelly ~= 3.06 < 5.00 cap.
    decision = evaluate(p_model=0.54)
    assert decision.fire
    expected_budget = D("100") * D("0.5") * (D("0.03") / D("0.49"))
    expected_shares = (expected_budget / D("0.51")).quantize(D("0.01"), rounding="ROUND_FLOOR")
    assert decision.shares == expected_shares


def test_ask_size_caps_shares():
    decision = evaluate(ask_size=D("3.5"))
    assert decision.fire
    assert decision.shares == D("3.50")


def test_window_exposure_caps_budget():
    decision = evaluate(remaining_window_notional=D("1.02"))
    assert decision.fire
    assert decision.shares == D("2.00")  # 1.02 / 0.51


def test_exhausted_exposure_blocks():
    decision = evaluate(remaining_window_notional=D("0"))
    assert not decision.fire
    assert decision.reason == "exposure_exhausted"
    negative = evaluate(remaining_daily_notional=D("-5"))
    assert not negative.fire
    assert negative.reason == "exposure_exhausted"


def test_tiny_budget_blocks_below_min_value():
    # 0.004 USD of window budget left cannot fund the ~0.90 USD venue minimum.
    decision = evaluate(remaining_window_notional=D("0.004"))
    assert not decision.fire
    assert decision.reason == "below_min_order_value"


def test_small_edge_bumps_up_to_min_order_value():
    # Kelly wants a sub-dollar bet, but the venue floor forces >= 0.90 USD.
    decision = evaluate(bankroll=D("1"), kelly_multiplier=D("0.01"), p_model=0.55)
    assert decision.fire
    # The venue values the order as shares x price (fees excluded): the
    # smallest 0.01-grid lot with 1.80 x 0.50 >= 0.90.
    assert decision.shares == D("1.80")
    assert decision.shares * D("0.50") >= D("0.90")
    assert decision.notional >= D("0.90")


def test_thin_ask_cannot_meet_min_value_blocks():
    # Only 0.5 shares offered: 0.5 * 0.51 = 0.255 USD < 0.90, so no taker fill.
    decision = evaluate(ask_size=D("0.5"))
    assert not decision.fire
    assert decision.reason == "below_min_order_value"


def test_min_order_value_configurable_off():
    # With the floor set to 0, tiny Kelly sizing is allowed again.
    decision = evaluate(
        bankroll=D("1"), kelly_multiplier=D("0.01"), p_model=0.55, min_order_value=D("0")
    )
    assert decision.fire
    assert decision.shares == D("0.01")


def test_shares_capped_at_grid_maximum():
    decision = evaluate(
        p_model=0.99,
        ask=D("0.01"),
        bankroll=D("100000"),
        kelly_multiplier=D("1"),
        max_notional_per_order=D("100000"),
        remaining_window_notional=D("100000"),
        remaining_daily_notional=D("100000"),
    )
    assert decision.fire
    assert decision.shares <= MAX_SHARES


def test_extreme_asks_block():
    assert not evaluate(ask=D("1.00")).fire
    assert not evaluate(ask=D("0")).fire
    assert evaluate(ask=D("0.99"), p_model=0.999).reason != "ask_out_of_range"


def test_down_side_uses_same_math():
    decision = evaluate(outcome="down", p_model=0.60, ask=D("0.35"))
    # fee = 0.02 * min(0.35, 0.65) = 0.007; cost = 0.357; edge = 0.243.
    assert decision.fire
    assert decision.cost_per_share == D("0.357")
    assert decision.edge == D("0.243")


# --- async fill confirmation (phantom-fill guard) ------------------------------


def _arm_live_submit(engine):
    """Make the engine live-mode with a stubbed order pipeline."""
    engine.submit_enabled = True
    engine._submit_order = lambda token_id, shares, ask_levels: {"success": True, "data": {"orderId": "1"}}
    return engine


def test_no_match_refunds_the_window():
    engine, now = _make_engine()
    _arm_live_submit(engine)
    engine._confirm_fill = lambda market_id: ("no_match", {"name": "NO_MARKET_MATCH"})
    engine._decide(now, int(now * 1000))
    # Lost FOK race: nothing booked, bullet not spent, but cooldown set.
    assert engine.state.orders_fired == 0
    assert engine.state.window_sides == set()
    assert engine.state.pending == []
    assert engine.state.window_notional == D("0")
    assert engine.state.cooldowns.get("down", 0) > 0
    assert any(e.get("event_type") == "order_no_match" for e in engine._captured)


def test_confirmed_fill_books_venue_truth():
    engine, now = _make_engine()
    _arm_live_submit(engine)
    wei = 10 ** 18
    engine._confirm_fill = lambda market_id: ("filled", {
        "name": "MATCH_SUCCESS",
        "amountFilled": str(3 * wei),
        "order": {"fee": {"amount": str(int(0.06 * wei)), "type": "SHARES"}, "price": str(int(0.3 * wei))},
    })
    engine._decide(now, int(now * 1000))
    assert engine.state.orders_fired == 1
    assert engine.state.window_sides == {"down"}
    item = engine.state.pending[0]
    # 3.00 filled - 0.06 share fee = 2.94 redeemable; stake = 3.00 x 0.30 = 0.90.
    assert item.shares == D("2.94")
    assert abs(item.cost_per_share - D("0.90") / D("2.94")) < D("0.0001")


def test_unknown_confirmation_books_conservatively():
    engine, now = _make_engine()
    _arm_live_submit(engine)
    engine._confirm_fill = lambda market_id: ("unknown", None)
    engine._decide(now, int(now * 1000))
    # Can't verify: book it (caps err toward less subsequent size).
    assert engine.state.orders_fired == 1
    assert engine.state.pending[0].shares > 0


def test_conviction_floor_blocks_coinflip_zone():
    # p=0.55 (bought side) is a strong edge at ask 0.35, but sits in the
    # 0.4-0.6 dead zone, so a 0.6 floor must block it.
    decision = evaluate(p_model=0.55, ask=D("0.35"), conviction_floor=D("0.6"))
    assert not decision.fire
    assert decision.reason == "below_conviction"


def test_conviction_floor_allows_favourite():
    decision = evaluate(p_model=0.62, ask=D("0.55"), conviction_floor=D("0.6"))
    assert decision.fire


def test_conviction_floor_allows_cheap_longshot():
    # Buying the underdog (p=0.30) is allowed: it is outside the dead zone.
    decision = evaluate(p_model=0.30, ask=D("0.20"), conviction_floor=D("0.6"))
    assert decision.fire


def test_conviction_floor_off_by_default():
    # Default (0) leaves the coin-flip zone tradeable, as before.
    decision = evaluate(p_model=0.55, ask=D("0.35"))
    assert decision.fire


def test_window_winner_tie_goes_down():
    assert window_winner(D("100000"), D("100001")) == "up"
    assert window_winner(D("100000"), D("99999")) == "down"
    assert window_winner(D("100000"), D("100000")) == "down"


# --- both-sides guard (engine-level) -------------------------------------------


class _StubFeed:
    last_error = ""

    def __init__(self, snap):
        self._snap = snap

    def snapshot(self):
        return self._snap


def _make_engine():
    """Minimal dry-run engine wired so _decide() can run without any network."""
    cfg = bot.load_config(CONFIG)
    params = live.load_live_params(CONFIG)
    now = time.time()
    # Price well below the window open with tiny vol -> p_up ~= 0, so DOWN is the
    # strongly favoured side; the model computes p_up from these.
    snap = FeedSnapshot(
        ts=now, mid=99.0, bid=98.99, ask=99.01,
        sigma_per_sqrt_sec=1e-4, vol_ready=True, vol_return_count=100, tick_count=100,
    )
    engine = live.LiveEngine(
        cfg=cfg, params=params, feed=_StubFeed(snap), public_client=None, submit_enabled=False
    )
    events = []
    engine.log = events.append  # capture instead of printing/writing files
    engine._captured = events

    st = engine.state
    st.market = {"id": "1"}
    st.market_id = "1"
    st.up_token, st.down_token = "utok", "dtok"
    st.start_price = D("100")
    st.window_end_ms = int(now * 1000) + 600_000  # 10 min left
    st.fee_rate_bps = 200
    st.book_ts = now
    # Up book: up ask expensive (up won't fire); up bid high so the derived
    # down ask = 1 - up_bid is cheap (down fires big).
    st.book = PredictOrderbook(
        market_id="1",
        bids=[OrderbookLevel(price=D("0.95"), size=D("100"))],
        asks=[OrderbookLevel(price=D("0.99"), size=D("100"))],
        update_timestamp_ms=int(now * 1000),
        last_price=D("0.5"),
    )
    return engine, now


def _fired_outcomes(engine):
    return [e["outcome"] for e in engine._captured if e.get("event_type") in ("order_intent", "order_submitted")]


def test_favoured_side_fires_without_guard():
    engine, now = _make_engine()
    engine._decide(now, int(now * 1000))
    assert _fired_outcomes(engine) == ["down"]
    assert engine.state.window_sides == {"down"}
    assert engine.state.orders_fired == 1


def test_opposite_side_blocked_when_other_side_held():
    engine, now = _make_engine()
    # Pretend we already bought the UP side of this window.
    engine.state.window_sides.add("up")
    engine._decide(now, int(now * 1000))
    # DOWN would qualify on its own (previous test), but the guard must block it.
    assert _fired_outcomes(engine) == []
    assert engine.state.orders_fired == 0


def test_same_side_still_allowed_to_scale():
    engine, now = _make_engine()
    # Already hold DOWN; scaling the same side is fine (only the opposite is blocked).
    engine.state.window_sides.add("down")
    engine._decide(now, int(now * 1000))
    assert _fired_outcomes(engine) == ["down"]
    assert engine.state.orders_fired == 1


def test_one_shot_blocks_even_same_side():
    import dataclasses

    engine, now = _make_engine()
    engine.params = dataclasses.replace(engine.params, one_shot_per_window=True)
    # Already hold DOWN; in one-shot mode even same-side scaling must not fire.
    engine.state.window_sides.add("down")
    engine._decide(now, int(now * 1000))
    assert _fired_outcomes(engine) == []
    assert engine.state.orders_fired == 0


def test_one_shot_still_fires_first_position():
    import dataclasses

    engine, now = _make_engine()
    engine.params = dataclasses.replace(engine.params, one_shot_per_window=True)
    # No position yet in this window: the first entry must still go through.
    engine._decide(now, int(now * 1000))
    assert _fired_outcomes(engine) == ["down"]
    assert engine.state.window_sides == {"down"}


# --- ask-fate tracker ----------------------------------------------------------

from live import AskFateProbe, AskFateTracker
from predict_ws import TradeEvent


def _probe(now, **over):
    kw = dict(
        market_id="1", outcome="up", outcome_index=1,
        target_price=D("0.5"), initial_available=D("10"),
        requested_shares=D("5"), cost_per_share="0.51",
        t0=now, entry_p_model=0.6, entry_edge="0.09",
        entry_remaining_sec=300.0, mode="dry_run",
    )
    kw.update(over)
    return AskFateProbe(**kw)


def _side_book(asks):
    return PredictOrderbook(
        market_id="1", bids=[],
        asks=[OrderbookLevel(price=p, size=s) for p, s in asks],
        update_timestamp_ms=0, last_price=None,
    )


def _trade(recv_ts, **over):
    kw = dict(
        seq=1, recv_ts=recv_ts, ts_ms=0, market_id=1,
        outcome_index=1, side="Bid", price=D("0.5"), fill=D("5"),
    )
    kw.update(over)
    return TradeEvent(**kw)


def test_ask_fate_consumed_by_competitor():
    now = 1000.0
    tr = AskFateTracker(track_sec=15.0)
    tr.add(_probe(now))
    # A competitor eats the full 5 shares we wanted while the level still shows.
    assert tr.update(now + 0.1, "1", {"up": _side_book([(D("0.5"), D("10"))])}, [_trade(now + 0.1)]) == []
    # Next book snapshot shows the level gone.
    assert tr.update(now + 0.2, "1", {"up": _side_book([(D("0.6"), D("10"))])}, []) == []
    # Past the grace window the verdict is emitted.
    events = tr.update(now + 2.0, "1", {"up": _side_book([(D("0.6"), D("10"))])}, [])
    assert len(events) == 1
    ev = events[0]
    assert ev["fate"] == "consumed"
    assert ev["trades_seen"] == 1
    assert ev["first_trade_ms"] == 100.0
    assert ev["gone_ms"] == 200.0


def test_ask_fate_cancelled_with_no_trades():
    now = 1000.0
    tr = AskFateTracker(track_sec=15.0)
    tr.add(_probe(now))
    # Level vanishes with zero prints: the maker pulled it -> unwinnable.
    tr.update(now + 0.2, "1", {"up": _side_book([])}, [])
    events = tr.update(now + 2.0, "1", {"up": _side_book([])}, [])
    assert events[0]["fate"] == "cancelled"
    assert events[0]["trades_seen"] == 0


def test_ask_fate_survived_beyond_track_window():
    now = 1000.0
    tr = AskFateTracker(track_sec=1.0)
    tr.add(_probe(now))
    tr.update(now + 0.5, "1", {"up": _side_book([(D("0.5"), D("10"))])}, [])
    events = tr.update(now + 1.1, "1", {"up": _side_book([(D("0.5"), D("10"))])}, [])
    # Still standing after track_sec: any latency inside the window would fill.
    assert events[0]["fate"] == "survived"
    assert events[0]["gone_ms"] is None


def test_ask_fate_partial_fill():
    now = 1000.0
    tr = AskFateTracker(track_sec=15.0)
    tr.add(_probe(now, initial_available=D("10"), requested_shares=D("5")))
    tr.update(now + 0.1, "1", {"up": _side_book([(D("0.5"), D("10"))])}, [_trade(now + 0.1, fill=D("2"))])
    tr.update(now + 0.2, "1", {"up": _side_book([])}, [])
    events = tr.update(now + 2.0, "1", {"up": _side_book([])}, [])
    # Some traded (2) but less than we wanted (5), and the rest vanished.
    assert events[0]["fate"] == "partial"


def test_ask_fate_ignores_other_side_and_wrong_direction():
    now = 1000.0
    tr = AskFateTracker(track_sec=15.0)
    tr.add(_probe(now))  # outcome_index=1, target 0.5
    noise = [
        _trade(now + 0.1, outcome_index=2, fill=D("5")),   # other outcome
        _trade(now + 0.1, side="Ask", fill=D("5")),         # a sell, not our ask
        _trade(now + 0.1, price=D("0.6"), fill=D("5")),     # worse than our price
        _trade(now - 0.1, fill=D("5")),                     # before our signal
    ]
    tr.update(now + 0.1, "1", {"up": _side_book([(D("0.5"), D("10"))])}, noise)
    tr.update(now + 0.2, "1", {"up": _side_book([])}, [])
    events = tr.update(now + 2.0, "1", {"up": _side_book([])}, [])
    # None of the noise counts, so a vanished level reads as cancelled.
    assert events[0]["fate"] == "cancelled"
    assert events[0]["consumed"] == "0"


def test_ask_fate_fok_oversize_flagged_and_flush_truncates():
    now = 1000.0
    tr = AskFateTracker(track_sec=15.0)
    tr.add(_probe(now, requested_shares=D("20"), initial_available=D("10")))
    # Window rolls before a verdict: flush emits a truncated record, but the
    # structural "asked for more than was visible" flag is still usable.
    events = tr.flush_market("1", now + 1.0)
    assert events[0]["truncated"] is True
    assert events[0]["fate"] == "truncated"
    assert events[0]["fok_oversize"] is True


def test_engine_dry_run_fire_registers_probe():
    engine, now = _make_engine()
    engine._decide(now, int(now * 1000))
    # The dry-run fire on the DOWN side should have armed exactly one probe.
    assert len(engine._fate.probes) == 1
    probe = engine._fate.probes[0]
    assert probe.outcome == "down"
    assert probe.mode == "dry_run"
    # No outcomes[] in the stub market -> falls back to Down = index 2.
    assert probe.outcome_index == 2
