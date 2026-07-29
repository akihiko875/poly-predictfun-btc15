//! Rust model-taker engine for predict.fun BTC 15-minute markets.
//!
//! **Dry-run only, by construction.** There is no order-submission path in this
//! binary: the Predict Account is a ZeroDev Kernel smart wallet requiring
//! ERC-1271 (`0x01` + ECDSA_VALIDATOR) signatures, which the Python
//! `predict-sdk` handles and which cost real money to get right the first time.
//! Porting that is a separate, separately-validated job. Until then this binary
//! prices, decides, and logs exactly what it *would* have done — which is what
//! a like-for-like latency comparison against the Python bot needs anyway.
//!
//! Usage:
//!   predictfun-bot --config config.local.yaml [--duration 300] [--log-dir DIR]

use std::collections::{HashMap, HashSet};
use std::io::Write;
use std::path::PathBuf;
use std::sync::Arc;
use std::time::{Duration, Instant};

use anyhow::Result;
use rust_decimal::Decimal;
use serde_json::{json, Value};
use tokio::sync::Notify;

use predictfun_bot::config::Config;
use predictfun_bot::decision::{evaluate_taker_side, TakerInputs};
use predictfun_bot::feeds::{now_sec, BinanceFeed, Orderbook, PredictOrderbookFeed};
use predictfun_bot::model::{prob_close_above_open, EwmaVolEstimator};
use predictfun_bot::venue::{select_active_market, Market, PublicClient};

struct Args {
    config: PathBuf,
    duration_sec: f64,
    log_dir: Option<String>,
}

fn parse_args() -> Args {
    let mut config = PathBuf::from("config.local.yaml");
    let mut duration_sec = 0.0;
    let mut log_dir = None;
    let argv: Vec<String> = std::env::args().collect();
    let mut i = 1;
    while i < argv.len() {
        match argv[i].as_str() {
            "--config" if i + 1 < argv.len() => {
                config = PathBuf::from(&argv[i + 1]);
                i += 2;
            }
            "--duration" if i + 1 < argv.len() => {
                duration_sec = argv[i + 1].parse().unwrap_or(0.0);
                i += 2;
            }
            "--log-dir" if i + 1 < argv.len() => {
                log_dir = Some(argv[i + 1].clone());
                i += 2;
            }
            "--submit" => {
                eprintln!(
                    "--submit is not supported: this engine has no order-submission path. \
                     Use the Python bot for live orders."
                );
                std::process::exit(2);
            }
            _ => i += 1,
        }
    }
    Args {
        config,
        duration_sec,
        log_dir,
    }
}

/// Read `PREDICT_API_KEY` from the environment, falling back to a KEY=VALUE
/// file (`.env.local`) like `bot.env_or_file_value` does.
fn api_key(env_file: &str) -> String {
    if let Ok(v) = std::env::var("PREDICT_API_KEY") {
        if !v.is_empty() {
            return v;
        }
    }
    std::fs::read_to_string(env_file)
        .ok()
        .and_then(|text| {
            text.lines()
                .filter_map(|l| l.split_once('='))
                .find(|(k, _)| k.trim() == "PREDICT_API_KEY")
                .map(|(_, v)| v.trim().trim_matches('"').to_string())
        })
        .unwrap_or_default()
}

struct Logger {
    dir: String,
}

impl Logger {
    fn log(&self, mut payload: Value) {
        let ts = chrono::Utc::now().format("%Y-%m-%dT%H:%M:%S%.3f+00:00").to_string();
        if let Value::Object(ref mut m) = payload {
            m.insert("ts".to_string(), Value::String(ts.clone()));
        }
        let line = payload.to_string();
        println!("{line}");
        let _ = std::fs::create_dir_all(&self.dir);
        let file = format!(
            "{}/live_{}.jsonl",
            self.dir,
            chrono::Utc::now().format("%Y%m%d")
        );
        if let Ok(mut f) = std::fs::OpenOptions::new().create(true).append(true).open(&file) {
            let _ = writeln!(f, "{line}");
        }
    }
}

#[derive(Default)]
struct State {
    market: Option<Market>,
    market_id: String,
    window_start_ms: Option<i64>,
    window_end_ms: Option<i64>,
    fee_rate_bps: i64,
    start_price: Option<Decimal>,
    start_price_source: String,
    book: Option<Orderbook>,
    book_ts: f64,
    window_notional: Decimal,
    daily_notional: Decimal,
    day_key: String,
    cooldowns: HashMap<String, f64>,
    window_sides: HashSet<String>,
    orders_fired: u64,
}

#[tokio::main(flavor = "multi_thread", worker_threads = 2)]
async fn main() -> Result<()> {
    let args = parse_args();
    let cfg = Config::load(&args.config)?;
    let log_dir = args.log_dir.clone().unwrap_or_else(|| cfg.log_dir.clone());
    let logger = Logger { dir: log_dir };

    logger.log(json!({
        "event_type": "engine_start",
        "engine": "rust",
        "mode": "dry_run",
        "venue": "predictfun",
        "asset": cfg.target_asset,
        "window_minutes": cfg.target_minutes,
        "min_edge": cfg.min_edge.to_string(),
        "kelly_multiplier": cfg.kelly_multiplier.to_string(),
        "conviction_floor": cfg.conviction_floor.to_string(),
        "one_shot_per_window": cfg.one_shot_per_window,
        "bankroll": cfg.bankroll.to_string(),
    }));

    let key = api_key(".env.local");
    let public = PublicClient::new(&cfg.predict_api_base_url, &key)?;

    // One Notify shared by both feeds: any push wakes the decision loop, so
    // reaction latency is a thread hand-off rather than a poll interval.
    let wake = Arc::new(Notify::new());
    let vol = EwmaVolEstimator::new(
        cfg.vol_half_life_sec,
        cfg.vol_sample_interval_sec,
        cfg.vol_min_samples,
        cfg.sigma_floor_per_sqrt_sec,
        30.0,
    );
    let binance = BinanceFeed::new(&cfg.binance_symbol, &cfg.binance_ws_url, vol, wake.clone());
    binance.spawn();

    let book_feed = if key.is_empty() {
        logger.log(json!({
            "event_type": "warning",
            "message": "PREDICT_API_KEY missing; orderbook feed disabled",
        }));
        None
    } else {
        let f = PredictOrderbookFeed::new(&key, &cfg.predict_ws_url, wake.clone());
        f.spawn();
        Some(f)
    };

    // Wait for the first Binance tick before trading logic starts.
    let deadline = Instant::now() + Duration::from_secs(30);
    while binance.snapshot().is_none() && Instant::now() < deadline {
        tokio::time::sleep(Duration::from_millis(100)).await;
    }
    if binance.snapshot().is_none() {
        anyhow::bail!("no Binance ticks within 30s (last error: {})", binance.last_error());
    }

    let started = Instant::now();
    let mut st = State::default();
    let mut last_market_refresh = 0.0f64;
    let mut last_status = 0.0f64;
    let mut tick_ms: Vec<f64> = Vec::new();
    let mut block_reason: Option<&'static str>;
    let mut last_p_up: Option<f64>;

    loop {
        if args.duration_sec > 0.0 && started.elapsed().as_secs_f64() >= args.duration_sec {
            break;
        }

        let t0 = Instant::now();
        let now = now_sec();
        let now_ms = (now * 1000.0) as i64;

        // --- daily rollover -------------------------------------------------
        let day_key = chrono::Utc::now().format("%Y-%m-%d").to_string();
        if !st.day_key.is_empty() && day_key != st.day_key {
            logger.log(json!({
                "event_type": "daily_roll",
                "previous_day": st.day_key,
                "daily_notional": st.daily_notional.to_string(),
            }));
            st.daily_notional = Decimal::ZERO;
        }
        st.day_key = day_key;

        // --- market discovery ------------------------------------------------
        let window_ended = st.window_end_ms.map(|e| now_ms >= e).unwrap_or(false);
        let due = now - last_market_refresh >= cfg.market_refresh_interval_sec;
        if st.market.is_none() || window_ended || due {
            last_market_refresh = now;
            match public.crypto_up_down_markets().await {
                Ok(markets) => {
                    match select_active_market(&markets, &cfg.target_asset, cfg.target_minutes, now_ms) {
                        None => {
                            if st.market.is_some() {
                                logger.log(json!({"event_type": "no_active_market"}));
                            }
                            st.market = None;
                            st.market_id.clear();
                        }
                        Some(m) => {
                            let id = m.id();
                            if id != st.market_id {
                                let (start_ms, end_ms, source) = m.window();
                                if let Some(bf) = &book_feed {
                                    bf.set_market(id.parse::<i64>().ok());
                                }
                                logger.log(json!({
                                    "event_type": "market_switch",
                                    "market_id": id,
                                    "category_slug": m.category_slug(),
                                    "title": m.title(),
                                    "window_start_ms": start_ms,
                                    "window_end_ms": end_ms,
                                    "window_source": source,
                                    "fee_rate_bps": m.fee_rate_bps(),
                                }));
                                st.market_id = id;
                                st.window_start_ms = start_ms;
                                st.window_end_ms = end_ms;
                                st.fee_rate_bps = m.fee_rate_bps();
                                st.start_price = None;
                                st.start_price_source.clear();
                                st.book = None;
                                st.book_ts = 0.0;
                                st.window_notional = Decimal::ZERO;
                                st.cooldowns.clear();
                                st.window_sides.clear();
                            }
                            st.market = Some(m);
                        }
                    }
                }
                Err(e) => logger.log(json!({
                    "event_type": "market_refresh_error",
                    "error": e.to_string(),
                })),
            }
        }

        // --- start price ------------------------------------------------------
        if let Some(m) = &st.market {
            if st.start_price_source != "official" {
                if let Some(official) = m.start_price() {
                    logger.log(json!({
                        "event_type": "start_price",
                        "market_id": st.market_id,
                        "start_price": official.to_string(),
                        "source": "official",
                        "replaced_provisional": st.start_price.map(|p| p.to_string()),
                    }));
                    st.start_price = Some(official);
                    st.start_price_source = "official".into();
                } else if st.start_price.is_none() {
                    if let Some(ws) = st.window_start_ms {
                        if let Some(mid) = binance.mid_at(ws as f64 / 1000.0, cfg.start_grace_sec) {
                            let p: Decimal = format!("{mid:.2}").parse().unwrap_or_default();
                            st.start_price = Some(p);
                            st.start_price_source = "binance_provisional".into();
                            logger.log(json!({
                                "event_type": "start_price",
                                "market_id": st.market_id,
                                "start_price": p.to_string(),
                                "source": "binance_provisional",
                            }));
                        }
                    }
                }
            }
        }

        // --- orderbook --------------------------------------------------------
        if let (Some(bf), Ok(mid)) = (&book_feed, st.market_id.parse::<i64>()) {
            if let Some((book, ts)) = bf.latest_book(mid) {
                if now - ts <= cfg.max_book_age_sec {
                    st.book = Some(book);
                    st.book_ts = ts;
                }
            }
        }

        // --- decide -----------------------------------------------------------
        block_reason = None;
        last_p_up = None;
        let snap = binance.snapshot();
        'decide: {
            if st.market.is_none() {
                block_reason = Some("no_market");
                break 'decide;
            }
            let Some(snap) = snap else {
                block_reason = Some("feed_stale");
                break 'decide;
            };
            if snap.age_sec(now) > cfg.max_feed_age_sec {
                block_reason = Some("feed_stale");
                break 'decide;
            }
            if !snap.vol_ready {
                block_reason = Some("vol_warmup");
                break 'decide;
            }
            let Some(start_price) = st.start_price else {
                block_reason = Some("start_price_missing");
                break 'decide;
            };
            let Some(end_ms) = st.window_end_ms else {
                block_reason = Some("window_unknown");
                break 'decide;
            };
            let remaining_sec = (end_ms - now_ms) as f64 / 1000.0;
            if remaining_sec <= cfg.end_blackout_sec {
                block_reason = Some("end_blackout");
                break 'decide;
            }
            let Some(book) = st.book.clone() else {
                block_reason = Some("book_stale");
                break 'decide;
            };
            if now - st.book_ts > cfg.max_book_age_sec {
                block_reason = Some("book_stale");
                break 'decide;
            }

            let start_f: f64 = start_price.to_string().parse().unwrap_or(0.0);
            let Ok(p_up) = prob_close_above_open(
                snap.mid,
                start_f,
                snap.sigma_per_sqrt_sec,
                remaining_sec,
            ) else {
                block_reason = Some("bad_prices");
                break 'decide;
            };
            last_p_up = Some(p_up);

            // One position per window: no scaling, no re-entry.
            if cfg.one_shot_per_window && !st.window_sides.is_empty() {
                break 'decide;
            }

            for outcome in ["up", "down"] {
                let opposite = if outcome == "up" { "down" } else { "up" };
                // Never hold both sides: combined cost > 1.00 is a locked-in loss.
                if st.window_sides.contains(opposite) {
                    continue;
                }
                if now - st.cooldowns.get(outcome).copied().unwrap_or(0.0) < cfg.order_cooldown_sec {
                    continue;
                }
                let side_book = book.for_outcome(outcome);
                let level = side_book.best_ask();
                let d = evaluate_taker_side(&TakerInputs {
                    outcome: outcome.to_string(),
                    p_model: if outcome == "up" { p_up } else { 1.0 - p_up },
                    ask: level.map(|l| l.price),
                    ask_size: level.map(|l| l.size),
                    fee_rate_bps: st.fee_rate_bps,
                    min_edge: cfg.min_edge,
                    bankroll: cfg.bankroll,
                    kelly_multiplier: cfg.kelly_multiplier,
                    max_notional_per_order: cfg.max_notional_per_order,
                    remaining_window_notional: cfg.max_notional_per_window - st.window_notional,
                    remaining_daily_notional: cfg.max_daily_notional - st.daily_notional,
                    min_order_value: cfg.min_order_value,
                    conviction_floor: cfg.conviction_floor,
                });
                if !d.fire {
                    continue;
                }
                let notional = d.notional.unwrap_or_default();
                logger.log(json!({
                    "event_type": "order_intent",
                    "engine": "rust",
                    "mode": "dry_run",
                    "strategy": "MARKET",
                    "market_id": st.market_id,
                    "outcome": outcome,
                    "side": "buy",
                    "ask": d.ask.map(|v| v.to_string()),
                    "ask_size": d.ask_size.map(|v| v.to_string()),
                    "shares": d.shares.map(|v| v.to_string()),
                    "notional_incl_fee": notional.to_string(),
                    "p_model": d.p_model,
                    "edge": d.edge.map(|v| v.to_string()),
                    "kelly": d.kelly.map(|v| v.to_string()),
                    "fee_per_share": d.fee_per_share.map(|v| v.to_string()),
                    "fee_rate_bps": st.fee_rate_bps,
                    "start_price": start_price.to_string(),
                    "start_price_source": st.start_price_source,
                    "remaining_sec": (remaining_sec * 10.0).round() / 10.0,
                    "mid": snap.mid,
                    "sigma_per_sqrt_sec": snap.sigma_per_sqrt_sec,
                }));
                st.orders_fired += 1;
                st.window_notional += notional;
                st.daily_notional += notional;
                st.cooldowns.insert(outcome.to_string(), now);
                st.window_sides.insert(outcome.to_string());
                if cfg.one_shot_per_window {
                    break;
                }
            }
        }

        tick_ms.push(t0.elapsed().as_secs_f64() * 1000.0);

        // --- status -----------------------------------------------------------
        if now - last_status >= cfg.status_interval_sec {
            last_status = now;
            let stats = if tick_ms.is_empty() {
                Value::Null
            } else {
                let mut xs = tick_ms.clone();
                xs.sort_by(|a, b| a.partial_cmp(b).unwrap());
                let pick = |q: f64| xs[((xs.len() - 1) as f64 * q) as usize];
                json!({
                    "n": xs.len(),
                    "p50": (pick(0.5) * 1000.0).round() / 1000.0,
                    "p95": (pick(0.95) * 1000.0).round() / 1000.0,
                    "max": (xs[xs.len() - 1] * 1000.0).round() / 1000.0,
                })
            };
            tick_ms.clear();
            let best = st.book.as_ref().and_then(|b| b.best_ask());
            logger.log(json!({
                "event_type": "status",
                "engine": "rust",
                "block_reason": block_reason,
                "market_id": (!st.market_id.is_empty()).then(|| st.market_id.clone()),
                "mid": snap.map(|s| s.mid),
                "feed_age_sec": snap.map(|s| (s.age_sec(now) * 100.0).round() / 100.0),
                "sigma_per_sqrt_sec": snap.and_then(|s| s.sigma_per_sqrt_sec),
                "vol_ready": snap.map(|s| s.vol_ready).unwrap_or(false),
                "start_price": st.start_price.map(|p| p.to_string()),
                "start_price_source": (!st.start_price_source.is_empty()).then(|| st.start_price_source.clone()),
                "p_up": last_p_up.map(|p| (p * 10000.0).round() / 10000.0),
                "up_ask": best.map(|l| l.price.to_string()),
                "book_ws_connected": book_feed.as_ref().map(|f| f.connected()),
                "book_ws_msgs": book_feed.as_ref().map(|f| f.message_count()),
                "book_age_sec": (st.book_ts > 0.0).then(|| ((now - st.book_ts) * 100.0).round() / 100.0),
                "remaining_sec": st.window_end_ms.map(|e| ((e - now_ms) as f64 / 100.0).round() / 10.0),
                "window_notional": st.window_notional.to_string(),
                "daily_notional": st.daily_notional.to_string(),
                "orders_fired": st.orders_fired,
                "tick_ms": stats,
                "feed_error": (!binance.last_error().is_empty()).then(|| binance.last_error()),
            }));
        }

        // Sleep until the next feed push, not a fixed interval;
        // decision_interval_sec is only the idle housekeeping ceiling.
        let _ = tokio::time::timeout(
            Duration::from_secs_f64(cfg.decision_interval_sec),
            wake.notified(),
        )
        .await;
    }

    logger.log(json!({
        "event_type": "engine_summary",
        "engine": "rust",
        "orders_fired": st.orders_fired,
    }));
    Ok(())
}
