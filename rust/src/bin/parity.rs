//! Parity harness: read decision inputs as JSON lines on stdin, emit the
//! resulting decisions as JSON lines on stdout.
//!
//! Exists so `scripts/check_rust_parity.py` can drive the *same* input grid
//! through both engines and diff them. A money-path port is only trustworthy
//! if it is bit-for-bit identical to the implementation that has been trading.
//!
//! Build without the async stack: `cargo run --bin parity --no-default-features`

use std::io::{self, BufRead, Write};

use predictfun_bot::decision::{evaluate_taker_side, TakerInputs};
use rust_decimal::Decimal;
use serde_json::{json, Value};

fn dec(v: &Value, key: &str, default: &str) -> Decimal {
    v.get(key)
        .and_then(|x| match x {
            Value::String(s) => s.parse::<Decimal>().ok(),
            Value::Number(n) => n.to_string().parse::<Decimal>().ok(),
            _ => None,
        })
        .unwrap_or_else(|| default.parse().unwrap())
}

fn opt_dec(v: &Value, key: &str) -> Option<Decimal> {
    match v.get(key) {
        None | Some(Value::Null) => None,
        Some(Value::String(s)) => s.parse::<Decimal>().ok(),
        Some(Value::Number(n)) => n.to_string().parse::<Decimal>().ok(),
        _ => None,
    }
}

fn main() {
    let stdin = io::stdin();
    let stdout = io::stdout();
    let mut out = stdout.lock();
    for line in stdin.lock().lines() {
        let Ok(line) = line else { break };
        if line.trim().is_empty() {
            continue;
        }
        let v: Value = match serde_json::from_str(&line) {
            Ok(v) => v,
            Err(e) => {
                let _ = writeln!(out, "{}", json!({"error": e.to_string()}));
                continue;
            }
        };
        let d = evaluate_taker_side(&TakerInputs {
            outcome: v
                .get("outcome")
                .and_then(|x| x.as_str())
                .unwrap_or("up")
                .to_string(),
            p_model: v.get("p_model").and_then(|x| x.as_f64()).unwrap_or(0.0),
            ask: opt_dec(&v, "ask"),
            ask_size: opt_dec(&v, "ask_size"),
            fee_rate_bps: v.get("fee_rate_bps").and_then(|x| x.as_i64()).unwrap_or(200),
            min_edge: dec(&v, "min_edge", "0.02"),
            bankroll: dec(&v, "bankroll", "100"),
            kelly_multiplier: dec(&v, "kelly_multiplier", "0.5"),
            max_notional_per_order: dec(&v, "max_notional_per_order", "5.00"),
            remaining_window_notional: dec(&v, "remaining_window_notional", "20.00"),
            remaining_daily_notional: dec(&v, "remaining_daily_notional", "200.00"),
            min_order_value: dec(&v, "min_order_value", "0.90"),
            conviction_floor: dec(&v, "conviction_floor", "0"),
        });
        let s = |x: Option<Decimal>| x.map(|d| d.to_string());
        let _ = writeln!(
            out,
            "{}",
            json!({
                "fire": d.fire,
                "reason": d.reason,
                "shares": s(d.shares),
                "notional": s(d.notional),
                "edge": s(d.edge),
                "cost_per_share": s(d.cost_per_share),
                "fee_per_share": s(d.fee_per_share),
                "kelly": s(d.kelly),
            })
        );
    }
}
