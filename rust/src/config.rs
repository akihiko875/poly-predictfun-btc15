//! Config loader — reads the *same* YAML the Python bot uses, so both engines
//! can be pointed at one `config.local.yaml` and disagree about nothing.

use std::path::Path;

use anyhow::{Context, Result};
use rust_decimal::Decimal;
use rust_decimal_macros::dec;
use serde_json::Value;

#[derive(Debug, Clone)]
pub struct Config {
    // binance
    pub binance_symbol: String,
    pub binance_ws_url: String,
    pub max_feed_age_sec: f64,
    // model
    pub vol_half_life_sec: f64,
    pub vol_sample_interval_sec: f64,
    pub vol_min_samples: usize,
    pub sigma_floor_per_sqrt_sec: f64,
    // live
    pub decision_interval_sec: f64,
    pub market_refresh_interval_sec: f64,
    pub status_interval_sec: f64,
    pub min_edge: Decimal,
    pub kelly_multiplier: Decimal,
    pub conviction_floor: Decimal,
    pub one_shot_per_window: bool,
    pub bankroll: Decimal,
    pub max_notional_per_order: Decimal,
    pub max_notional_per_window: Decimal,
    pub max_daily_notional: Decimal,
    pub min_order_value: Decimal,
    pub order_cooldown_sec: f64,
    pub end_blackout_sec: f64,
    pub start_grace_sec: f64,
    pub max_book_age_sec: f64,
    pub log_dir: String,
    // predict_ws / api
    pub predict_ws_url: String,
    pub predict_api_base_url: String,
    // target
    pub target_asset: String,
    pub target_minutes: i64,
}

fn get<'a>(root: &'a Value, section: &str, key: &str) -> Option<&'a Value> {
    root.get(section)?.get(key)
}

fn f64_or(root: &Value, section: &str, key: &str, default: f64) -> f64 {
    get(root, section, key)
        .and_then(|v| v.as_f64().or_else(|| v.as_str()?.parse().ok()))
        .unwrap_or(default)
}

fn dec_or(root: &Value, section: &str, key: &str, default: Decimal) -> Decimal {
    get(root, section, key)
        .and_then(|v| match v {
            // Always parse through the textual form: the config writes money as
            // quoted strings on purpose, and a float detour would reintroduce
            // binary error into the sizing path.
            Value::String(s) => s.parse::<Decimal>().ok(),
            Value::Number(n) => n.to_string().parse::<Decimal>().ok(),
            _ => None,
        })
        .unwrap_or(default)
}

fn str_or(root: &Value, section: &str, key: &str, default: &str) -> String {
    get(root, section, key)
        .and_then(|v| v.as_str())
        .unwrap_or(default)
        .to_string()
}

impl Config {
    pub fn load(path: &Path) -> Result<Self> {
        let text = std::fs::read_to_string(path)
            .with_context(|| format!("reading config {}", path.display()))?;
        let root: Value = serde_yaml::from_str(&text).context("parsing config YAML")?;

        Ok(Self {
            binance_symbol: str_or(&root, "binance", "symbol", "btcusdt").to_lowercase(),
            binance_ws_url: str_or(
                &root,
                "binance",
                "ws_url",
                "wss://stream.binance.com:9443/ws",
            )
            .trim_end_matches('/')
            .to_string(),
            max_feed_age_sec: f64_or(&root, "binance", "max_quote_age_sec", 5.0),

            vol_half_life_sec: f64_or(&root, "model", "vol_half_life_sec", 300.0),
            vol_sample_interval_sec: f64_or(&root, "model", "vol_sample_interval_sec", 1.0),
            vol_min_samples: f64_or(&root, "model", "vol_min_samples", 60.0) as usize,
            sigma_floor_per_sqrt_sec: f64_or(&root, "model", "sigma_floor_per_sqrt_sec", 1e-5),

            decision_interval_sec: f64_or(&root, "live", "decision_interval_sec", 0.1),
            market_refresh_interval_sec: f64_or(&root, "live", "market_refresh_interval_sec", 5.0),
            status_interval_sec: f64_or(&root, "live", "status_interval_sec", 10.0),
            min_edge: dec_or(&root, "live", "min_edge", dec!(0.02)),
            kelly_multiplier: dec_or(&root, "live", "kelly_multiplier", dec!(0.25)),
            conviction_floor: dec_or(&root, "live", "conviction_floor", Decimal::ZERO),
            one_shot_per_window: get(&root, "live", "one_shot_per_window")
                .and_then(|v| v.as_bool())
                .unwrap_or(false),
            bankroll: dec_or(&root, "live", "bankroll", dec!(50)),
            max_notional_per_order: dec_or(&root, "live", "max_notional_per_order", dec!(5.00)),
            max_notional_per_window: dec_or(&root, "live", "max_notional_per_window", dec!(20.00)),
            max_daily_notional: dec_or(&root, "live", "max_daily_notional", dec!(200.00)),
            min_order_value: dec_or(&root, "live", "min_order_value", dec!(0.90)),
            order_cooldown_sec: f64_or(&root, "live", "order_cooldown_sec", 2.0),
            end_blackout_sec: f64_or(&root, "live", "end_blackout_sec", 5.0),
            start_grace_sec: f64_or(&root, "live", "start_grace_sec", 10.0),
            max_book_age_sec: f64_or(&root, "live", "max_book_age_sec", 3.0),
            log_dir: str_or(&root, "live", "log_dir", "logs"),

            predict_ws_url: str_or(&root, "predict_ws", "url", "wss://ws.predict.fun/ws"),
            predict_api_base_url: str_or(
                &root,
                "predict_api",
                "base_url",
                "https://api.predict.fun",
            ),

            target_asset: root
                .get("target_asset")
                .and_then(|v| v.as_str())
                .unwrap_or("btc")
                .to_lowercase(),
            target_minutes: root
                .get("target_minutes")
                .and_then(|v| v.as_i64())
                .unwrap_or(15),
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::Write;

    #[test]
    fn reads_money_as_exact_decimals() {
        let yaml = r#"
target_asset: btc
target_minutes: 15
live:
  min_edge: "0.04"
  kelly_multiplier: "0"
  conviction_floor: "0.6"
  one_shot_per_window: true
  bankroll: "100"
  max_daily_notional: "100.00"
  min_order_value: "0.90"
"#;
        let dir = std::env::temp_dir().join("predictfun-cfg-test");
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join("c.yaml");
        let mut f = std::fs::File::create(&path).unwrap();
        f.write_all(yaml.as_bytes()).unwrap();

        let cfg = Config::load(&path).unwrap();
        assert_eq!(cfg.min_edge, dec!(0.04));
        assert_eq!(cfg.kelly_multiplier, Decimal::ZERO);
        assert_eq!(cfg.conviction_floor, dec!(0.6));
        assert!(cfg.one_shot_per_window);
        assert_eq!(cfg.bankroll, dec!(100));
        assert_eq!(cfg.max_daily_notional, dec!(100.00));
        assert_eq!(cfg.target_minutes, 15);
        // defaults still apply for absent keys
        assert_eq!(cfg.max_notional_per_order, dec!(5.00));
        assert_eq!(cfg.vol_min_samples, 60);
    }
}
