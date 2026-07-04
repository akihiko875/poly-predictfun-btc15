"""Probability model for BTC up/down windows (zero-drift Brownian motion).

The reference wallet's taker leg is consistent with pricing each window as

    P(close > open | S_t) = Phi( ln(S_t / S_open) / (sigma * sqrt(tau)) )

where sigma is the realized per-second log-return volatility and tau the
remaining seconds in the window. Over 15-minute horizons drift is negligible,
so the zero-drift form is used as-is. ln(S_t/S_open) and (S_t - S_open)/S_open
are numerically identical at these scales; the log form keeps the math exact.
"""

from __future__ import annotations

import math
from typing import Optional

SQRT2 = math.sqrt(2.0)


def norm_cdf(x: float) -> float:
    """Standard normal CDF via erf (no scipy dependency)."""
    return 0.5 * (1.0 + math.erf(x / SQRT2))


def prob_close_above_open(
    current_price: float,
    start_price: float,
    sigma_per_sqrt_sec: Optional[float],
    remaining_sec: float,
) -> float:
    """P(window close > window open) under zero-drift Brownian motion on log price.

    sigma_per_sqrt_sec is the standard deviation of 1-second log returns; the
    horizon term scales it by sqrt(remaining_sec). Degenerate inputs (expired
    window, missing/zero vol) collapse to a step function around the start.
    """
    if current_price <= 0.0 or start_price <= 0.0:
        raise ValueError("prices must be positive")
    delta = math.log(current_price / start_price)
    if remaining_sec <= 0.0 or not sigma_per_sqrt_sec or sigma_per_sqrt_sec <= 0.0:
        if delta > 0.0:
            return 1.0
        if delta < 0.0:
            return 0.0
        return 0.5
    return norm_cdf(delta / (sigma_per_sqrt_sec * math.sqrt(remaining_sec)))


def kelly_fraction(p_win: float, cost_per_share: float) -> float:
    """Full-Kelly bankroll fraction for a binary contract.

    Buying at all-in cost c (price + fee per share) pays 1 on a win, 0 on a
    loss, so f* = (p - c) / (1 - c). Returns 0 when there is no positive edge
    or the cost is degenerate.
    """
    if cost_per_share <= 0.0 or cost_per_share >= 1.0:
        return 0.0
    edge = p_win - cost_per_share
    if edge <= 0.0:
        return 0.0
    return edge / (1.0 - cost_per_share)


class EwmaVolEstimator:
    """EWMA volatility of ~1-second log returns, reported per sqrt(second).

    Ticks arrive at arbitrary frequency; they are downsampled to at most one
    sample per `sample_interval_sec`. Each accepted return contributes a
    per-second variance observation r^2/dt, blended with a half-life-based
    weight (alpha = 1 - 0.5^(dt/half_life)) so irregular sample gaps do not
    distort the estimate. Gaps longer than `max_gap_sec` (feed outages)
    restart the return series instead of folding one huge return into it.
    """

    def __init__(
        self,
        *,
        half_life_sec: float = 300.0,
        sample_interval_sec: float = 1.0,
        min_samples: int = 60,
        sigma_floor_per_sqrt_sec: float = 1e-5,
        max_gap_sec: float = 30.0,
    ) -> None:
        if half_life_sec <= 0.0 or sample_interval_sec <= 0.0:
            raise ValueError("half_life_sec and sample_interval_sec must be positive")
        self.half_life_sec = float(half_life_sec)
        self.sample_interval_sec = float(sample_interval_sec)
        self.min_samples = int(min_samples)
        self.sigma_floor = float(sigma_floor_per_sqrt_sec)
        self.max_gap_sec = float(max_gap_sec)
        self._last_ts: Optional[float] = None
        self._last_price: Optional[float] = None
        self._var_per_sec: Optional[float] = None
        self._return_count = 0

    def update(self, ts_sec: float, price: float) -> bool:
        """Feed a tick; returns True when it was accepted as a downsampled sample."""
        if price <= 0.0:
            return False
        if self._last_ts is None:
            self._last_ts = ts_sec
            self._last_price = price
            return True
        dt = ts_sec - self._last_ts
        if dt < self.sample_interval_sec:
            return False
        if dt > self.max_gap_sec:
            self._last_ts = ts_sec
            self._last_price = price
            return True
        r = math.log(price / self._last_price)
        var_obs = (r * r) / dt
        alpha = 1.0 - 0.5 ** (dt / self.half_life_sec)
        if self._var_per_sec is None:
            self._var_per_sec = var_obs
        else:
            self._var_per_sec += alpha * (var_obs - self._var_per_sec)
        self._last_ts = ts_sec
        self._last_price = price
        self._return_count += 1
        return True

    @property
    def return_count(self) -> int:
        return self._return_count

    @property
    def ready(self) -> bool:
        return self._var_per_sec is not None and self._return_count >= self.min_samples

    def sigma_per_sqrt_sec(self) -> Optional[float]:
        if not self.ready:
            return None
        return max(math.sqrt(self._var_per_sec), self.sigma_floor)
