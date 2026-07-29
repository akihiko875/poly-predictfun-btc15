//! Taker decision + sizing. Direct port of `live.py::evaluate_taker_side`.
//!
//! Money math stays in `Decimal` (never binary floats): the venue rejects
//! orders on exact cent boundaries, and a sizing bug here previously bounced
//! ~98% of sweeps with `create_order_min_order_value_not_met`.
//!
//! Rounding modes mirror Python exactly:
//!   ROUND_CEILING / ROUND_FLOOR -> ToPositiveInfinity / ToNegativeInfinity
//! (all quantities here are positive, so FLOOR == truncate, but the explicit
//! mode keeps the port honest if that ever changes).

use rust_decimal::{Decimal, RoundingStrategy};
use rust_decimal_macros::dec;

pub const MIN_SHARES: Decimal = dec!(0.01);
/// predict.fun quantities keep 5 significant wei digits; on a 0.01-share grid
/// anything below 1000 shares is representable, so cap there.
pub const MAX_SHARES: Decimal = dec!(999.99);

const CENT_DP: u32 = 2;
const NOTIONAL_DP: u32 = 4;

#[derive(Debug, Clone, PartialEq)]
pub struct TakerDecision {
    pub outcome: String,
    pub fire: bool,
    pub reason: &'static str,
    pub p_model: f64,
    pub ask: Option<Decimal>,
    pub ask_size: Option<Decimal>,
    pub fee_per_share: Option<Decimal>,
    pub cost_per_share: Option<Decimal>,
    pub edge: Option<Decimal>,
    pub kelly: Option<Decimal>,
    pub shares: Option<Decimal>,
    pub notional: Option<Decimal>,
}

impl TakerDecision {
    fn blocked(outcome: &str, reason: &'static str, p_model: f64) -> Self {
        Self {
            outcome: outcome.to_string(),
            fire: false,
            reason,
            p_model,
            ask: None,
            ask_size: None,
            fee_per_share: None,
            cost_per_share: None,
            edge: None,
            kelly: None,
            shares: None,
            notional: None,
        }
    }
}

/// Inputs for one side's evaluation (mirrors the Python keyword arguments).
#[derive(Debug, Clone)]
pub struct TakerInputs {
    pub outcome: String,
    pub p_model: f64,
    pub ask: Option<Decimal>,
    pub ask_size: Option<Decimal>,
    pub fee_rate_bps: i64,
    pub min_edge: Decimal,
    pub bankroll: Decimal,
    pub kelly_multiplier: Decimal,
    pub max_notional_per_order: Decimal,
    pub remaining_window_notional: Decimal,
    pub remaining_daily_notional: Decimal,
    pub min_order_value: Decimal,
    /// 0 = off. Otherwise skip when `1 - c < p < c` (the coin-flip zone).
    pub conviction_floor: Decimal,
}

/// Round a model probability the same way Python does: `Decimal(f"{p:.6f}")`.
///
/// Both languages format the exact binary double with correct rounding, so the
/// 6-decimal string — and therefore every downstream comparison — matches.
fn p_to_decimal(p_model: f64) -> Decimal {
    format!("{:.6}", p_model)
        .parse::<Decimal>()
        .unwrap_or_else(|_| Decimal::ZERO)
}

/// Decide whether to sweep one side's best ask, and at what size.
///
/// `edge = p_model - ask - fee(ask)`; fires when `edge >= min_edge`. Notional is
/// fractional Kelly on the all-in cost, capped by the per-order/window/day
/// budgets and by the visible ask size (the order is fill-or-kill, so asking
/// for more than the level shows would just kill). Because the venue rejects
/// orders under ~0.90 USD **valued as shares x price, fees excluded**, a
/// qualifying edge is bumped up to that floor when caps and depth allow, and
/// skipped otherwise.
pub fn evaluate_taker_side(inp: &TakerInputs) -> TakerDecision {
    let outcome = inp.outcome.as_str();
    let p_model = inp.p_model;

    let (ask, ask_size) = match (inp.ask, inp.ask_size) {
        (Some(a), Some(s)) if s > Decimal::ZERO => (a, s),
        _ => return TakerDecision::blocked(outcome, "no_ask", p_model),
    };
    if !(ask > Decimal::ZERO && ask < Decimal::ONE) {
        let mut d = TakerDecision::blocked(outcome, "ask_out_of_range", p_model);
        d.ask = Some(ask);
        return d;
    }

    let p = p_to_decimal(p_model);
    if inp.conviction_floor > Decimal::ZERO
        && (Decimal::ONE - inp.conviction_floor) < p
        && p < inp.conviction_floor
    {
        let mut d = TakerDecision::blocked(outcome, "below_conviction", p_model);
        d.ask = Some(ask);
        return d;
    }

    let fee_per_share =
        (Decimal::from(inp.fee_rate_bps) / Decimal::from(10_000)) * ask.min(Decimal::ONE - ask);
    let cost = ask + fee_per_share;
    if cost >= Decimal::ONE {
        let mut d = TakerDecision::blocked(outcome, "cost_at_or_above_one", p_model);
        d.ask = Some(ask);
        d.fee_per_share = Some(fee_per_share);
        d.cost_per_share = Some(cost);
        return d;
    }

    let edge = p - cost;
    let mut base = TakerDecision {
        outcome: outcome.to_string(),
        fire: false,
        reason: "",
        p_model,
        ask: Some(ask),
        ask_size: Some(ask_size),
        fee_per_share: Some(fee_per_share),
        cost_per_share: Some(cost),
        edge: Some(edge),
        kelly: None,
        shares: None,
        notional: None,
    };
    if edge < inp.min_edge {
        base.reason = "below_min_edge";
        return base;
    }

    let kelly = edge / (Decimal::ONE - cost);
    base.kelly = Some(kelly);

    let hard_notional_cap = inp
        .max_notional_per_order
        .min(inp.remaining_window_notional)
        .min(inp.remaining_daily_notional);
    if hard_notional_cap <= Decimal::ZERO {
        base.reason = "exposure_exhausted";
        return base;
    }

    // Share-grid bounds: the venue floor is a ceiling (so notional clears
    // min_order_value even after gridding), while ask depth and budget floor.
    // The venue values an order as shares x PRICE, fees excluded — confirmed
    // empirically from create_order_min_order_value_not_met rejections
    // (1.18 x 0.76 = 0.897 rejected; 1.06 x 0.85 = 0.901 accepted).
    let min_shares = MIN_SHARES.max(
        (inp.min_order_value / ask)
            .round_dp_with_strategy(CENT_DP, RoundingStrategy::ToPositiveInfinity),
    );
    let ask_cap_shares = ask_size
        .min(MAX_SHARES)
        .round_dp_with_strategy(CENT_DP, RoundingStrategy::ToNegativeInfinity);
    let budget_cap_shares = (hard_notional_cap / cost)
        .round_dp_with_strategy(CENT_DP, RoundingStrategy::ToNegativeInfinity);
    if ask_cap_shares < min_shares || budget_cap_shares < min_shares {
        // Ask depth or remaining budget can't fund the venue-minimum notional.
        base.reason = "below_min_order_value";
        return base;
    }

    let kelly_shares = (inp.bankroll * inp.kelly_multiplier * kelly / cost)
        .round_dp_with_strategy(CENT_DP, RoundingStrategy::ToNegativeInfinity);
    let shares = kelly_shares
        .max(min_shares)
        .min(ask_cap_shares)
        .min(budget_cap_shares);

    base.fire = true;
    base.reason = "edge_above_threshold";
    base.shares = Some(shares);
    base.notional =
        Some((shares * cost).round_dp_with_strategy(NOTIONAL_DP, RoundingStrategy::ToNegativeInfinity));
    base
}

/// predict.fun BTC up/down: Up wins on a strictly higher close; an exactly flat
/// close is treated as Down (conservative for Up holders).
pub fn window_winner(start_price: Decimal, end_price: Decimal) -> &'static str {
    if end_price > start_price {
        "up"
    } else {
        "down"
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Mirrors `tests/test_live_logic.py::DEFAULTS` + `evaluate()`.
    fn inputs() -> TakerInputs {
        TakerInputs {
            outcome: "up".to_string(),
            p_model: 0.60,
            ask: Some(dec!(0.50)),
            ask_size: Some(dec!(1000)),
            fee_rate_bps: 200,
            min_edge: dec!(0.02),
            bankroll: dec!(100),
            kelly_multiplier: dec!(0.5),
            max_notional_per_order: dec!(5.00),
            remaining_window_notional: dec!(20.00),
            remaining_daily_notional: dec!(200.00),
            min_order_value: dec!(0.90),
            conviction_floor: Decimal::ZERO,
        }
    }

    #[test]
    fn no_ask_blocks() {
        let mut i = inputs();
        i.ask = None;
        assert_eq!(evaluate_taker_side(&i).reason, "no_ask");
        let mut i = inputs();
        i.ask_size = Some(Decimal::ZERO);
        assert_eq!(evaluate_taker_side(&i).reason, "no_ask");
    }

    #[test]
    fn edge_math_and_fire() {
        let d = evaluate_taker_side(&inputs());
        // fee = 0.02 * min(0.5, 0.5) = 0.01; cost = 0.51; edge = 0.6 - 0.51 = 0.09
        assert_eq!(d.fee_per_share, Some(dec!(0.01)));
        assert_eq!(d.cost_per_share, Some(dec!(0.51)));
        assert_eq!(d.edge, Some(dec!(0.09)));
        assert!(d.fire);
        assert_eq!(d.reason, "edge_above_threshold");
    }

    #[test]
    fn below_min_edge_blocks() {
        let mut i = inputs();
        i.p_model = 0.52; // edge = 0.01 < 0.02
        let d = evaluate_taker_side(&i);
        assert!(!d.fire);
        assert_eq!(d.reason, "below_min_edge");
    }

    #[test]
    fn fee_uses_min_price_side() {
        let mut i = inputs();
        i.ask = Some(dec!(0.90));
        i.p_model = 0.99;
        let d = evaluate_taker_side(&i);
        // fee = 0.02 * min(0.9, 0.1) = 0.002
        assert_eq!(d.fee_per_share, Some(dec!(0.002)));
        assert_eq!(d.cost_per_share, Some(dec!(0.902)));
    }

    #[test]
    fn ask_size_caps_shares() {
        let mut i = inputs();
        i.ask_size = Some(dec!(3.5));
        let d = evaluate_taker_side(&i);
        assert!(d.fire);
        assert_eq!(d.shares, Some(dec!(3.5)));
    }

    #[test]
    fn exhausted_exposure_blocks() {
        let mut i = inputs();
        i.remaining_daily_notional = Decimal::ZERO;
        let d = evaluate_taker_side(&i);
        assert!(!d.fire);
        assert_eq!(d.reason, "exposure_exhausted");
    }

    #[test]
    fn thin_ask_cannot_meet_min_value_blocks() {
        let mut i = inputs();
        i.ask_size = Some(dec!(0.5)); // 0.5 * 0.50 = 0.25 < 0.90
        let d = evaluate_taker_side(&i);
        assert!(!d.fire);
        assert_eq!(d.reason, "below_min_order_value");
    }

    #[test]
    fn small_edge_bumps_up_to_min_order_value() {
        let mut i = inputs();
        i.bankroll = dec!(1);
        i.kelly_multiplier = dec!(0.01);
        i.p_model = 0.55;
        let d = evaluate_taker_side(&i);
        assert!(d.fire);
        // venue values shares x price: smallest 0.01 lot with 1.80 x 0.50 >= 0.90
        assert_eq!(d.shares, Some(dec!(1.80)));
        assert!(d.shares.unwrap() * dec!(0.50) >= dec!(0.90));
        assert!(d.notional.unwrap() >= dec!(0.90));
    }

    #[test]
    fn min_order_value_configurable_off() {
        let mut i = inputs();
        i.bankroll = dec!(1);
        i.kelly_multiplier = dec!(0.01);
        i.p_model = 0.55;
        i.min_order_value = Decimal::ZERO;
        let d = evaluate_taker_side(&i);
        assert!(d.fire);
        assert_eq!(d.shares, Some(dec!(0.01)));
    }

    #[test]
    fn shares_capped_at_grid_maximum() {
        let mut i = inputs();
        i.ask_size = Some(dec!(100000));
        i.bankroll = dec!(1000000);
        i.max_notional_per_order = dec!(1000000);
        i.remaining_window_notional = dec!(1000000);
        i.remaining_daily_notional = dec!(1000000);
        let d = evaluate_taker_side(&i);
        assert!(d.fire);
        assert!(d.shares.unwrap() <= MAX_SHARES);
    }

    #[test]
    fn extreme_asks_block() {
        let mut i = inputs();
        i.ask = Some(Decimal::ZERO);
        assert_eq!(evaluate_taker_side(&i).reason, "ask_out_of_range");
        let mut i = inputs();
        i.ask = Some(Decimal::ONE);
        assert_eq!(evaluate_taker_side(&i).reason, "ask_out_of_range");
    }

    #[test]
    fn down_side_uses_same_math() {
        let mut i = inputs();
        i.outcome = "down".to_string();
        i.ask = Some(dec!(0.35));
        let d = evaluate_taker_side(&i);
        // fee = 0.02 * min(0.35, 0.65) = 0.007; cost = 0.357; edge = 0.243
        assert!(d.fire);
        assert_eq!(d.cost_per_share, Some(dec!(0.357)));
        assert_eq!(d.edge, Some(dec!(0.243)));
    }

    #[test]
    fn conviction_floor_blocks_coinflip_zone() {
        let mut i = inputs();
        i.p_model = 0.55;
        i.ask = Some(dec!(0.35));
        i.conviction_floor = dec!(0.6);
        let d = evaluate_taker_side(&i);
        assert!(!d.fire);
        assert_eq!(d.reason, "below_conviction");
    }

    #[test]
    fn conviction_floor_allows_favourite_and_longshot() {
        let mut i = inputs();
        i.conviction_floor = dec!(0.6);
        i.p_model = 0.62;
        i.ask = Some(dec!(0.55));
        assert!(evaluate_taker_side(&i).fire);

        // Buying the underdog is outside the dead zone and stays allowed.
        let mut i = inputs();
        i.conviction_floor = dec!(0.6);
        i.p_model = 0.30;
        i.ask = Some(dec!(0.20));
        assert!(evaluate_taker_side(&i).fire);
    }

    #[test]
    fn conviction_floor_off_by_default() {
        let mut i = inputs();
        i.p_model = 0.55;
        i.ask = Some(dec!(0.35));
        assert!(evaluate_taker_side(&i).fire);
    }

    #[test]
    fn window_winner_tie_goes_down() {
        assert_eq!(window_winner(dec!(100000), dec!(100001)), "up");
        assert_eq!(window_winner(dec!(100000), dec!(99999)), "down");
        assert_eq!(window_winner(dec!(100000), dec!(100000)), "down");
    }

    #[test]
    fn p_rounding_matches_python_six_dp() {
        // Python: Decimal(f"{0.5334312:.6f}") == Decimal("0.533431")
        assert_eq!(p_to_decimal(0.533_431_2), dec!(0.533431));
        assert_eq!(p_to_decimal(1.0), dec!(1.000000));
        assert_eq!(p_to_decimal(0.0), dec!(0.000000));
    }
}
