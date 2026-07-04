import math

import pytest

from model import EwmaVolEstimator, kelly_fraction, norm_cdf, prob_close_above_open


# --- norm_cdf ------------------------------------------------------------------


def test_norm_cdf_center_and_symmetry():
    assert norm_cdf(0.0) == pytest.approx(0.5)
    assert norm_cdf(1.0) + norm_cdf(-1.0) == pytest.approx(1.0)
    assert norm_cdf(1.0) == pytest.approx(0.841344746, abs=1e-6)


# --- prob_close_above_open -------------------------------------------------------


def test_prob_at_start_price_is_half():
    assert prob_close_above_open(100.0, 100.0, 0.0002, 300.0) == pytest.approx(0.5)


def test_prob_known_value():
    # ln(S/S0) = sigma * sqrt(tau)  =>  exactly one standard deviation up.
    start = 100000.0
    sigma = 0.0002
    tau = 400.0
    current = start * math.exp(sigma * math.sqrt(tau))
    p = prob_close_above_open(current, start, sigma, tau)
    assert p == pytest.approx(norm_cdf(1.0))


def test_prob_expired_window_is_step():
    assert prob_close_above_open(100.01, 100.0, 0.0002, 0.0) == 1.0
    assert prob_close_above_open(99.99, 100.0, 0.0002, 0.0) == 0.0
    assert prob_close_above_open(100.0, 100.0, 0.0002, 0.0) == 0.5


def test_prob_missing_vol_is_step():
    assert prob_close_above_open(100.01, 100.0, None, 300.0) == 1.0
    assert prob_close_above_open(99.99, 100.0, 0.0, 300.0) == 0.0


def test_prob_shrinks_toward_half_when_more_time_or_vol():
    up = prob_close_above_open(100050.0, 100000.0, 0.0002, 60.0)
    more_time = prob_close_above_open(100050.0, 100000.0, 0.0002, 800.0)
    more_vol = prob_close_above_open(100050.0, 100000.0, 0.001, 60.0)
    assert up > more_time > 0.5
    assert up > more_vol > 0.5


def test_prob_rejects_bad_prices():
    with pytest.raises(ValueError):
        prob_close_above_open(0.0, 100.0, 0.0002, 60.0)
    with pytest.raises(ValueError):
        prob_close_above_open(100.0, -1.0, 0.0002, 60.0)


# --- kelly_fraction ---------------------------------------------------------------


def test_kelly_zero_without_edge():
    assert kelly_fraction(0.50, 0.50) == 0.0
    assert kelly_fraction(0.40, 0.50) == 0.0


def test_kelly_formula():
    # f* = (p - c) / (1 - c)
    assert kelly_fraction(0.60, 0.50) == pytest.approx(0.2)
    assert kelly_fraction(0.95, 0.90) == pytest.approx(0.5)


def test_kelly_degenerate_cost():
    assert kelly_fraction(0.9, 0.0) == 0.0
    assert kelly_fraction(0.9, 1.0) == 0.0


# --- EwmaVolEstimator ---------------------------------------------------------------


def feed_constant_returns(vol: EwmaVolEstimator, *, step_return: float, count: int, start_price: float = 100000.0):
    price = start_price
    ts = 1000.0
    vol.update(ts, price)
    for _ in range(count):
        ts += 1.0
        price *= math.exp(step_return)
        vol.update(ts, price)


def test_ewma_converges_to_constant_return_vol():
    vol = EwmaVolEstimator(half_life_sec=30.0, sample_interval_sec=1.0, min_samples=10, sigma_floor_per_sqrt_sec=1e-9)
    feed_constant_returns(vol, step_return=0.0003, count=600)
    assert vol.ready
    assert vol.sigma_per_sqrt_sec() == pytest.approx(0.0003, rel=0.01)


def test_ewma_not_ready_until_min_samples():
    vol = EwmaVolEstimator(min_samples=50)
    feed_constant_returns(vol, step_return=0.0003, count=10)
    assert not vol.ready
    assert vol.sigma_per_sqrt_sec() is None


def test_ewma_downsamples_fast_ticks():
    vol = EwmaVolEstimator(sample_interval_sec=1.0, min_samples=1)
    assert vol.update(1000.0, 100000.0)  # first sample accepted
    assert not vol.update(1000.2, 100010.0)  # sub-interval ticks skipped
    assert not vol.update(1000.9, 100020.0)
    assert vol.update(1001.1, 100030.0)  # next grid point accepted


def test_ewma_restarts_after_outage_gap():
    vol = EwmaVolEstimator(min_samples=1, max_gap_sec=30.0, sigma_floor_per_sqrt_sec=1e-9)
    feed_constant_returns(vol, step_return=0.0003, count=120)
    sigma_before = vol.sigma_per_sqrt_sec()
    # A 10% jump over a 2-minute outage must not blow up the 1-second variance.
    assert vol.update(2000.0, 110000.0)
    sigma_after = vol.sigma_per_sqrt_sec()
    assert sigma_after == pytest.approx(sigma_before, rel=1e-9)


def test_ewma_sigma_floor_applies():
    vol = EwmaVolEstimator(min_samples=1, sigma_floor_per_sqrt_sec=0.5)
    feed_constant_returns(vol, step_return=0.0003, count=10)
    assert vol.sigma_per_sqrt_sec() == 0.5
