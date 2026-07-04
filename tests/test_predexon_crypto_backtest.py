import importlib.util
import sys
from decimal import Decimal
from pathlib import Path


def load_module():
    script = Path(__file__).resolve().parents[1] / "scripts" / "run_predexon_crypto_backtest.py"
    scripts_dir = script.parent
    if str(scripts_dir) not in sys.path:
        sys.path.insert(0, str(scripts_dir))
    spec = importlib.util.spec_from_file_location("run_predexon_crypto_backtest", script)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_infer_target_market_shape_from_limitless_text():
    backtest = load_module()
    market = {
        "title": "Bitcoin 15 Minute Up or Down",
        "market_slug": "bitcoin-15m-updown",
        "expiration_time": "2026-06-15T12:15:00Z",
        "outcomes": [{"label": "Up", "predexon_id": "yes"}, {"label": "Down", "predexon_id": "no"}],
        "winning_outcome": "yes",
    }

    assert backtest.infer_asset(market, ["btc", "eth"]) == "btc"
    assert backtest.infer_timeframe(market, ["15m", "1h"]) == "15m"
    assert backtest.infer_yes_side(market) == "up"
    assert backtest.infer_yes_winner(market, "up") is True


def test_infer_asset_does_not_match_sol_inside_resolve():
    backtest = load_module()
    market = {
        "title": "XRP Up or Down - 15 Min",
        "description": "This market will resolve to Up if XRP moves higher.",
        "tags": ["Crypto", "Minutes 15"],
    }

    assert backtest.infer_asset(market, ["btc", "eth", "sol", "xrp"]) == "xrp"


def test_match_poly_market_uses_nearest_end_with_tolerance():
    backtest = load_module()
    target = backtest.TargetMarket(
        venue="limitless",
        key="m1",
        title="BTC 1 hour",
        asset="btc",
        timeframe="1h",
        end_ms=1_000_000,
        end_source="expiration_time",
        yes_side="up",
        yes_winner=True,
        raw={},
    )
    poly = [
        backtest.PolyMarket("btc", "1h", "old", "c1", "old", "up1", "down1", None, 900_000, "up", {}),
        backtest.PolyMarket("btc", "1h", "near", "c2", "near", "up2", "down2", None, 1_000_500, "up", {}),
    ]

    matched = backtest.match_poly_market(target, poly, tolerance_ms=1_000)

    assert matched is not None
    assert matched[0].market_slug == "near"
    assert matched[1] == 500


def test_predictfun_epoch_slug_uses_slug_start_plus_timeframe():
    backtest = load_module()
    market = {
        "event_slug": "btc-updown-15m-1777366800",
        "updated_time": "2026-04-28T09:26:53.258316Z",
    }

    end_ms, source = backtest.market_end_ms(market, "predictfun", "15m")

    assert source == "event_slug_epoch_plus_timeframe"
    assert backtest.iso_from_ms(end_ms) == "2026-04-28T09:15:00+00:00"


def test_predictfun_dated_slug_uses_eastern_time_and_duration():
    backtest = load_module()
    market = {
        "event_slug": "btc-usd-up-down-2026-04-01-14-45-15-minutes",
        "title": "BTC/USD Up or Down - April 1, 2:45-3:00PM ET",
        "updated_time": "2026-04-24T01:39:35.783834Z",
    }

    end_ms, source = backtest.market_end_ms(market, "predictfun", "15m")

    assert source == "event_slug_et_plus_duration"
    assert backtest.iso_from_ms(end_ms) == "2026-04-01T19:00:00+00:00"


def test_predictfun_title_end_is_used_when_slug_is_missing():
    backtest = load_module()
    market = {
        "title": "BTC/USD Up or Down - April 2, 4:30-4:45PM ET",
        "created_time": "2026-04-01T12:00:00Z",
    }

    end_ms, source = backtest.market_end_ms(market, "predictfun", "15m")

    assert source == "title_et_end"
    assert backtest.iso_from_ms(end_ms) == "2026-04-02T20:45:00+00:00"


def test_predictfun_missing_end_time_does_not_fall_back_to_updated_time():
    backtest = load_module()
    market = {
        "title": "BTC Up or Down - 15 Minutes",
        "updated_time": "2026-04-28T09:26:53.258316Z",
    }

    end_ms, source = backtest.market_end_ms(market, "predictfun", "15m")

    assert end_ms is None
    assert source == "missing"


def test_simulate_pair_waits_for_latency_and_scores_settlement_pnl():
    backtest = load_module()
    target = backtest.TargetMarket(
        venue="predictfun",
        key="123",
        title="BTC 15m Up",
        asset="btc",
        timeframe="15m",
        end_ms=60_000,
        end_source="updated_time_fallback",
        yes_side="up",
        yes_winner=True,
        raw={},
    )
    poly = backtest.PolyMarket(
        asset="btc",
        timeframe="15m",
        title="BTC up/down",
        condition_id="poly1",
        market_slug="poly-btc",
        up_token_id="up",
        down_token_id="down",
        start_ms=0,
        end_ms=60_000,
        winning_side="up",
        raw={},
    )
    poly_books = [
        backtest.OrderbookPoint(1_000, Decimal("0.70"), Decimal("10"), Decimal("0.71"), Decimal("10")),
    ]
    target_books = [
        backtest.OrderbookPoint(1_400, Decimal("0.50"), Decimal("10"), Decimal("0.62"), Decimal("10")),
    ]

    trades, skips = backtest.simulate_pair(
        target=target,
        poly=poly,
        poly_books=poly_books,
        target_books=target_books,
        latency_ms=500,
        max_target_age_ms=200,
        min_edge=Decimal("0.05"),
        order_size=Decimal("1"),
        fee_per_contract=Decimal("0.01"),
        cooldown_ms=0,
        max_trades=1,
    )

    assert skips.get("edge_below_threshold") is None
    assert len(trades) == 1
    assert trades[0]["expected_edge"] == "0.07"
    assert trades[0]["pnl"] == "0.37"
