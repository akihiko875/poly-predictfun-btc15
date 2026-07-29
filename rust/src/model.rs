//! Probability model for BTC up/down windows (zero-drift Brownian motion).
//!
//! Direct port of `model.py`. The reference wallet's taker leg is consistent
//! with pricing each window as
//!
//! ```text
//! P(close > open | S_t) = Phi( ln(S_t / S_open) / (sigma * sqrt(tau)) )
//! ```
//!
//! where sigma is the realized per-second log-return volatility and tau the
//! remaining seconds in the window. Drift is deliberately absent: a drift term
//! was tested against 7 days / 671 windows of 1s data and rejected (it worsens
//! Brier overall and in the 0.4-0.6 band). See `drift-term-rejected` notes.

/// Standard normal CDF. Uses the musl-derived `libm::erf` so results agree
/// with CPython's `math.erf` far beyond the 1e-6 the sizing path rounds to.
pub fn norm_cdf(x: f64) -> f64 {
    0.5 * (1.0 + libm::erf(x / std::f64::consts::SQRT_2))
}

/// P(window close > window open) under zero-drift Brownian motion on log price.
///
/// `sigma_per_sqrt_sec` is the standard deviation of 1-second log returns; the
/// horizon term scales it by sqrt(remaining_sec). Degenerate inputs (expired
/// window, missing/zero vol) collapse to a step function around the start.
///
/// Returns `Err` on non-positive prices, mirroring the Python `ValueError`.
pub fn prob_close_above_open(
    current_price: f64,
    start_price: f64,
    sigma_per_sqrt_sec: Option<f64>,
    remaining_sec: f64,
) -> Result<f64, &'static str> {
    if current_price <= 0.0 || start_price <= 0.0 {
        return Err("prices must be positive");
    }
    let delta = (current_price / start_price).ln();
    let sigma = sigma_per_sqrt_sec.unwrap_or(0.0);
    if remaining_sec <= 0.0 || sigma <= 0.0 {
        return Ok(if delta > 0.0 {
            1.0
        } else if delta < 0.0 {
            0.0
        } else {
            0.5
        });
    }
    Ok(norm_cdf(delta / (sigma * remaining_sec.sqrt())))
}

/// Full-Kelly bankroll fraction for a binary contract.
///
/// Buying at all-in cost c pays 1 on a win, 0 on a loss, so f* = (p-c)/(1-c).
/// Returns 0 when there is no positive edge or the cost is degenerate.
pub fn kelly_fraction(p_win: f64, cost_per_share: f64) -> f64 {
    if cost_per_share <= 0.0 || cost_per_share >= 1.0 {
        return 0.0;
    }
    let edge = p_win - cost_per_share;
    if edge <= 0.0 {
        return 0.0;
    }
    edge / (1.0 - cost_per_share)
}

/// EWMA volatility of ~1-second log returns, reported per sqrt(second).
///
/// Ticks arrive at arbitrary frequency; they are downsampled to at most one
/// sample per `sample_interval_sec`. Each accepted return contributes a
/// per-second variance observation r^2/dt, blended with a half-life-based
/// weight so irregular sample gaps do not distort the estimate. Gaps longer
/// than `max_gap_sec` (feed outages) restart the return series instead of
/// folding one huge return into it.
#[derive(Debug, Clone)]
pub struct EwmaVolEstimator {
    pub half_life_sec: f64,
    pub sample_interval_sec: f64,
    pub min_samples: usize,
    pub sigma_floor: f64,
    pub max_gap_sec: f64,
    last_ts: Option<f64>,
    last_price: Option<f64>,
    var_per_sec: Option<f64>,
    return_count: usize,
}

impl Default for EwmaVolEstimator {
    fn default() -> Self {
        Self::new(300.0, 1.0, 60, 1e-5, 30.0)
    }
}

impl EwmaVolEstimator {
    pub fn new(
        half_life_sec: f64,
        sample_interval_sec: f64,
        min_samples: usize,
        sigma_floor_per_sqrt_sec: f64,
        max_gap_sec: f64,
    ) -> Self {
        assert!(
            half_life_sec > 0.0 && sample_interval_sec > 0.0,
            "half_life_sec and sample_interval_sec must be positive"
        );
        Self {
            half_life_sec,
            sample_interval_sec,
            min_samples,
            sigma_floor: sigma_floor_per_sqrt_sec,
            max_gap_sec,
            last_ts: None,
            last_price: None,
            var_per_sec: None,
            return_count: 0,
        }
    }

    /// Feed a tick; returns true when it was accepted as a downsampled sample.
    pub fn update(&mut self, ts_sec: f64, price: f64) -> bool {
        if price <= 0.0 {
            return false;
        }
        let (last_ts, last_price) = match (self.last_ts, self.last_price) {
            (Some(t), Some(p)) => (t, p),
            _ => {
                self.last_ts = Some(ts_sec);
                self.last_price = Some(price);
                return true;
            }
        };
        let dt = ts_sec - last_ts;
        if dt < self.sample_interval_sec {
            return false;
        }
        if dt > self.max_gap_sec {
            self.last_ts = Some(ts_sec);
            self.last_price = Some(price);
            return true;
        }
        let r = (price / last_price).ln();
        let var_obs = (r * r) / dt;
        let alpha = 1.0 - 0.5f64.powf(dt / self.half_life_sec);
        self.var_per_sec = Some(match self.var_per_sec {
            None => var_obs,
            Some(v) => v + alpha * (var_obs - v),
        });
        self.last_ts = Some(ts_sec);
        self.last_price = Some(price);
        self.return_count += 1;
        true
    }

    pub fn return_count(&self) -> usize {
        self.return_count
    }

    pub fn ready(&self) -> bool {
        self.var_per_sec.is_some() && self.return_count >= self.min_samples
    }

    pub fn sigma_per_sqrt_sec(&self) -> Option<f64> {
        if !self.ready() {
            return None;
        }
        self.var_per_sec.map(|v| v.sqrt().max(self.sigma_floor))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn approx(a: f64, b: f64, tol: f64) {
        assert!((a - b).abs() < tol, "{a} !~= {b}");
    }

    #[test]
    fn norm_cdf_matches_known_values() {
        approx(norm_cdf(0.0), 0.5, 1e-15);
        // Values from CPython: 0.5*(1+math.erf(x/math.sqrt(2)))
        approx(norm_cdf(1.0), 0.841_344_746_068_543, 1e-12);
        approx(norm_cdf(-1.0), 0.158_655_253_931_457, 1e-12);
        approx(norm_cdf(1.959_963_984_540_054), 0.975, 1e-12);
    }

    #[test]
    fn at_the_open_is_a_coin_flip() {
        let p = prob_close_above_open(100.0, 100.0, Some(1e-4), 900.0).unwrap();
        approx(p, 0.5, 1e-12);
    }

    #[test]
    fn above_open_leans_up_and_is_symmetric() {
        let up = prob_close_above_open(100.5, 100.0, Some(1e-4), 900.0).unwrap();
        let down = prob_close_above_open(100.0 * 100.0 / 100.5, 100.0, Some(1e-4), 900.0).unwrap();
        assert!(up > 0.5);
        approx(up + down, 1.0, 1e-12);
    }

    #[test]
    fn degenerate_inputs_collapse_to_step() {
        // expired window
        assert_eq!(prob_close_above_open(101.0, 100.0, Some(1e-4), 0.0).unwrap(), 1.0);
        assert_eq!(prob_close_above_open(99.0, 100.0, Some(1e-4), 0.0).unwrap(), 0.0);
        assert_eq!(prob_close_above_open(100.0, 100.0, Some(1e-4), 0.0).unwrap(), 0.5);
        // missing vol
        assert_eq!(prob_close_above_open(101.0, 100.0, None, 900.0).unwrap(), 1.0);
        assert_eq!(prob_close_above_open(101.0, 100.0, Some(0.0), 900.0).unwrap(), 1.0);
    }

    #[test]
    fn non_positive_prices_error() {
        assert!(prob_close_above_open(0.0, 100.0, Some(1e-4), 900.0).is_err());
        assert!(prob_close_above_open(100.0, -1.0, Some(1e-4), 900.0).is_err());
    }

    #[test]
    fn kelly_matches_formula_and_floors_at_zero() {
        approx(kelly_fraction(0.6, 0.5), 0.2, 1e-12);
        assert_eq!(kelly_fraction(0.4, 0.5), 0.0);
        assert_eq!(kelly_fraction(0.9, 0.0), 0.0);
        assert_eq!(kelly_fraction(0.9, 1.0), 0.0);
    }

    #[test]
    fn vol_warms_up_then_reports_sigma() {
        let mut vol = EwmaVolEstimator::new(300.0, 1.0, 60, 1e-5, 30.0);
        assert!(!vol.ready());
        assert!(vol.sigma_per_sqrt_sec().is_none());
        // 100 one-second samples with a steady wiggle
        let mut price = 100.0;
        for i in 0..=100 {
            price *= if i % 2 == 0 { 1.0001 } else { 1.0 / 1.0001 };
            vol.update(i as f64, price);
        }
        assert!(vol.ready());
        let sigma = vol.sigma_per_sqrt_sec().unwrap();
        assert!(sigma > 0.0 && sigma < 1.0, "sigma out of range: {sigma}");
    }

    #[test]
    fn vol_downsamples_sub_interval_ticks() {
        let mut vol = EwmaVolEstimator::new(300.0, 1.0, 1, 1e-5, 30.0);
        assert!(vol.update(0.0, 100.0)); // first tick primes the series
        assert!(!vol.update(0.5, 100.1)); // < sample_interval -> rejected
        assert_eq!(vol.return_count(), 0);
        assert!(vol.update(1.0, 100.1)); // >= interval -> accepted
        assert_eq!(vol.return_count(), 1);
    }

    #[test]
    fn vol_resets_series_across_a_feed_outage() {
        let mut vol = EwmaVolEstimator::new(300.0, 1.0, 1, 1e-5, 30.0);
        vol.update(0.0, 100.0);
        vol.update(1.0, 100.1);
        let before = vol.sigma_per_sqrt_sec();
        // A 60s gap must restart the series rather than fold in one huge return.
        assert!(vol.update(61.0, 200.0));
        assert_eq!(vol.return_count(), 1, "gap must not count as a return");
        assert_eq!(vol.sigma_per_sqrt_sec(), before, "gap must not move sigma");
    }

    #[test]
    fn sigma_floor_applies() {
        let mut vol = EwmaVolEstimator::new(300.0, 1.0, 1, 0.5, 30.0);
        vol.update(0.0, 100.0);
        vol.update(1.0, 100.0 + 1e-12); // essentially zero variance
        assert_eq!(vol.sigma_per_sqrt_sec(), Some(0.5));
    }
}
