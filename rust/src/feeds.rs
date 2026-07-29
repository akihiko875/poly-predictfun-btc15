//! WebSocket feeds: Binance book mid (the venue's settlement source) and the
//! predict.fun orderbook.
//!
//! Both push into shared state and fire a `Notify` so the decision loop reacts
//! on arrival instead of polling a fixed interval — the same event-driven
//! design the Python bot uses (a fixed 100 ms sleep was pure self-inflicted
//! latency in a speed-sensitive taker).

use std::collections::VecDeque;
use std::sync::{Arc, Mutex};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use anyhow::Result;
use futures_util::{SinkExt, StreamExt};
use rust_decimal::Decimal;
use serde_json::Value;
use tokio::sync::Notify;
use tokio_tungstenite::tungstenite::client::IntoClientRequest;
use tokio_tungstenite::tungstenite::Message;

use crate::model::EwmaVolEstimator;

pub fn now_sec() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
}

// --- Binance book-mid feed ----------------------------------------------------

#[derive(Debug, Clone, Copy)]
pub struct FeedSnapshot {
    pub ts: f64,
    pub mid: f64,
    pub bid: f64,
    pub ask: f64,
    pub sigma_per_sqrt_sec: Option<f64>,
    pub vol_ready: bool,
    pub vol_return_count: usize,
    pub tick_count: u64,
}

impl FeedSnapshot {
    pub fn age_sec(&self, now: f64) -> f64 {
        now - self.ts
    }
}

struct BinanceState {
    last: Option<(f64, f64, f64, f64)>, // ts, mid, bid, ask
    samples: VecDeque<(f64, f64)>,      // 1s grid (ts, mid)
    tick_count: u64,
    last_error: String,
    vol: EwmaVolEstimator,
}

pub struct BinanceFeed {
    state: Arc<Mutex<BinanceState>>,
    wake: Arc<Notify>,
    symbol: String,
    ws_base_url: String,
    history_sec: f64,
}

impl BinanceFeed {
    pub fn new(
        symbol: &str,
        ws_base_url: &str,
        vol: EwmaVolEstimator,
        wake: Arc<Notify>,
    ) -> Arc<Self> {
        Arc::new(Self {
            state: Arc::new(Mutex::new(BinanceState {
                last: None,
                samples: VecDeque::new(),
                tick_count: 0,
                last_error: String::new(),
                vol,
            })),
            wake,
            symbol: symbol.to_lowercase(),
            ws_base_url: ws_base_url.trim_end_matches('/').to_string(),
            history_sec: 1800.0,
        })
    }

    pub fn snapshot(&self) -> Option<FeedSnapshot> {
        let st = self.state.lock().ok()?;
        let (ts, mid, bid, ask) = st.last?;
        Some(FeedSnapshot {
            ts,
            mid,
            bid,
            ask,
            sigma_per_sqrt_sec: st.vol.sigma_per_sqrt_sec(),
            vol_ready: st.vol.ready(),
            vol_return_count: st.vol.return_count(),
            tick_count: st.tick_count,
        })
    }

    pub fn last_error(&self) -> String {
        self.state
            .lock()
            .map(|s| s.last_error.clone())
            .unwrap_or_default()
    }

    /// Mid closest to `ts_sec`, preferring the first sample at/after it.
    ///
    /// Used to reconstruct a window's start price: the venue's open is the
    /// Binance mid at the window boundary, so the first sample after the
    /// boundary is the best available proxy.
    pub fn mid_at(&self, ts_sec: f64, tolerance_sec: f64) -> Option<f64> {
        let st = self.state.lock().ok()?;
        let mut before: Option<(f64, f64)> = None;
        let mut after: Option<(f64, f64)> = None;
        for &(sample_ts, mid) in st.samples.iter() {
            if sample_ts >= ts_sec {
                after = Some((sample_ts, mid));
                break;
            }
            before = Some((sample_ts, mid));
        }
        if let Some((t, m)) = after {
            if t - ts_sec <= tolerance_sec {
                return Some(m);
            }
        }
        if let Some((t, m)) = before {
            if ts_sec - t <= tolerance_sec {
                return Some(m);
            }
        }
        None
    }

    /// Spawn the reconnecting feed task.
    pub fn spawn(self: &Arc<Self>) {
        let me = Arc::clone(self);
        tokio::spawn(async move {
            let url = format!("{}/{}@bookTicker", me.ws_base_url, me.symbol);
            loop {
                match me.run_once(&url).await {
                    Ok(()) => {}
                    Err(e) => {
                        if let Ok(mut st) = me.state.lock() {
                            st.last_error = format!("{e}");
                        }
                    }
                }
                tokio::time::sleep(Duration::from_secs(2)).await;
            }
        });
    }

    async fn run_once(&self, url: &str) -> Result<()> {
        let (mut ws, _) = tokio_tungstenite::connect_async(url).await?;
        while let Some(msg) = ws.next().await {
            match msg? {
                Message::Text(txt) => self.on_message(&txt),
                Message::Ping(p) => {
                    ws.send(Message::Pong(p)).await?;
                }
                Message::Close(_) => break,
                _ => {}
            }
        }
        Ok(())
    }

    fn on_message(&self, raw: &str) {
        let Ok(v) = serde_json::from_str::<Value>(raw) else {
            return;
        };
        let parse = |k: &str| v.get(k).and_then(|x| x.as_str()).and_then(|s| s.parse::<f64>().ok());
        let (Some(bid), Some(ask)) = (parse("b"), parse("a")) else {
            return;
        };
        if bid <= 0.0 || ask <= 0.0 {
            return;
        }
        let ts = now_sec();
        let mid = (bid + ask) / 2.0;
        if let Ok(mut st) = self.state.lock() {
            st.last = Some((ts, mid, bid, ask));
            st.tick_count += 1;
            if st.vol.update(ts, mid) {
                st.samples.push_back((ts, mid));
                let cutoff = ts - self.history_sec;
                while st.samples.front().map(|s| s.0 < cutoff).unwrap_or(false) {
                    st.samples.pop_front();
                }
            }
        }
        self.wake.notify_one();
    }
}

// --- predict.fun orderbook feed ------------------------------------------------

#[derive(Debug, Clone, Copy, PartialEq)]
pub struct OrderbookLevel {
    pub price: Decimal,
    pub size: Decimal,
}

#[derive(Debug, Clone, Default, PartialEq)]
pub struct Orderbook {
    /// Best (highest) bid first.
    pub bids: Vec<OrderbookLevel>,
    /// Best (lowest) ask first.
    pub asks: Vec<OrderbookLevel>,
}

impl Orderbook {
    pub fn best_ask(&self) -> Option<OrderbookLevel> {
        self.asks.first().copied()
    }

    /// The Down book is the mirror of the Up book: a Down ask at `p` is an Up
    /// bid at `1 - p` (same size), and vice versa.
    pub fn derive_down(&self) -> Orderbook {
        let invert = |l: &OrderbookLevel| OrderbookLevel {
            price: Decimal::ONE - l.price,
            size: l.size,
        };
        let mut bids: Vec<_> = self.asks.iter().map(invert).collect();
        let mut asks: Vec<_> = self.bids.iter().map(invert).collect();
        bids.sort_by(|a, b| b.price.cmp(&a.price));
        asks.sort_by(|a, b| a.price.cmp(&b.price));
        Orderbook { bids, asks }
    }

    pub fn for_outcome(&self, outcome: &str) -> Orderbook {
        match outcome {
            "down" | "no" => self.derive_down(),
            _ => self.clone(),
        }
    }

    fn parse_levels(v: Option<&Value>, ascending: bool) -> Vec<OrderbookLevel> {
        let Some(arr) = v.and_then(|x| x.as_array()) else {
            return Vec::new();
        };
        let mut out: Vec<OrderbookLevel> = arr
            .iter()
            .filter_map(|lvl| {
                let pair = lvl.as_array()?;
                let num = |i: usize| -> Option<Decimal> {
                    let x = pair.get(i)?;
                    x.as_str()
                        .and_then(|s| s.parse::<Decimal>().ok())
                        // Go through the shortest round-trip string, like
                        // Python's Decimal(str(x)): from_f64_retain would keep
                        // the binary error (0.42 -> 0.41999...84) and poison
                        // every downstream cent comparison.
                        .or_else(|| x.as_f64().and_then(|f| format!("{f}").parse::<Decimal>().ok()))
                };
                Some(OrderbookLevel {
                    price: num(0)?,
                    size: num(1)?,
                })
            })
            .collect();
        if ascending {
            out.sort_by(|a, b| a.price.cmp(&b.price));
        } else {
            out.sort_by(|a, b| b.price.cmp(&a.price));
        }
        out
    }

    pub fn from_json(data: &Value) -> Orderbook {
        Orderbook {
            bids: Self::parse_levels(data.get("bids"), false),
            asks: Self::parse_levels(data.get("asks"), true),
        }
    }
}

struct BookState {
    desired_market: Option<i64>,
    book_market: Option<i64>,
    book: Option<Orderbook>,
    book_ts: f64,
    msg_count: u64,
    connected: bool,
    last_error: String,
}

pub struct PredictOrderbookFeed {
    state: Arc<Mutex<BookState>>,
    wake: Arc<Notify>,
    api_key: String,
    ws_url: String,
}

impl PredictOrderbookFeed {
    pub fn new(api_key: &str, ws_url: &str, wake: Arc<Notify>) -> Arc<Self> {
        Arc::new(Self {
            state: Arc::new(Mutex::new(BookState {
                desired_market: None,
                book_market: None,
                book: None,
                book_ts: 0.0,
                msg_count: 0,
                connected: false,
                last_error: String::new(),
            })),
            wake,
            api_key: api_key.to_string(),
            ws_url: ws_url.trim_end_matches('/').to_string(),
        })
    }

    /// Point the subscription at a new market (called on window rollover).
    pub fn set_market(&self, market_id: Option<i64>) {
        if let Ok(mut st) = self.state.lock() {
            if st.desired_market == market_id {
                return;
            }
            st.desired_market = market_id;
            // Drop the old book so the engine never reads it as fresh.
            st.book = None;
            st.book_market = None;
            st.book_ts = 0.0;
        }
    }

    /// Return (up_book, recv_ts) if a book for `market_id` is held.
    pub fn latest_book(&self, market_id: i64) -> Option<(Orderbook, f64)> {
        let st = self.state.lock().ok()?;
        if st.book_market == Some(market_id) {
            st.book.clone().map(|b| (b, st.book_ts))
        } else {
            None
        }
    }

    pub fn connected(&self) -> bool {
        self.state.lock().map(|s| s.connected).unwrap_or(false)
    }

    pub fn message_count(&self) -> u64 {
        self.state.lock().map(|s| s.msg_count).unwrap_or(0)
    }

    pub fn last_error(&self) -> String {
        self.state
            .lock()
            .map(|s| s.last_error.clone())
            .unwrap_or_default()
    }

    pub fn spawn(self: &Arc<Self>) {
        let me = Arc::clone(self);
        tokio::spawn(async move {
            loop {
                if let Err(e) = me.run_once().await {
                    if let Ok(mut st) = me.state.lock() {
                        st.last_error = format!("{e}");
                    }
                }
                if let Ok(mut st) = me.state.lock() {
                    st.connected = false;
                }
                tokio::time::sleep(Duration::from_secs(2)).await;
            }
        });
    }

    async fn run_once(&self) -> Result<()> {
        let mut req = self.ws_url.as_str().into_client_request()?;
        req.headers_mut()
            .insert("x-api-key", self.api_key.parse()?);
        let (mut ws, _) = tokio_tungstenite::connect_async(req).await?;
        if let Ok(mut st) = self.state.lock() {
            st.connected = true;
        }

        let mut subscribed: Option<i64> = None;
        let mut request_id: u64 = 0;
        loop {
            // Sync subscription with the desired market (window rollover).
            let desired = self.state.lock().ok().and_then(|s| s.desired_market);
            if desired != subscribed {
                if let Some(old) = subscribed {
                    request_id += 1;
                    ws.send(Message::Text(Self::request(
                        request_id,
                        "unsubscribe",
                        &format!("predictOrderbook/{old}"),
                    )))
                    .await?;
                }
                if let Some(new) = desired {
                    request_id += 1;
                    ws.send(Message::Text(Self::request(
                        request_id,
                        "subscribe",
                        &format!("predictOrderbook/{new}"),
                    )))
                    .await?;
                }
                subscribed = desired;
            }

            let next = tokio::time::timeout(Duration::from_secs(2), ws.next()).await;
            let msg = match next {
                Err(_) => continue, // timeout: loop back to re-check subscription
                Ok(None) => break,
                Ok(Some(m)) => m?,
            };
            match msg {
                Message::Text(txt) => {
                    if let Some(hb) = self.on_message(&txt) {
                        // 15s server heartbeat must be echoed or we get dropped.
                        ws.send(Message::Text(hb)).await?;
                    }
                }
                Message::Ping(p) => ws.send(Message::Pong(p)).await?,
                Message::Close(_) => break,
                _ => {}
            }
        }
        Ok(())
    }

    fn request(id: u64, method: &str, topic: &str) -> String {
        serde_json::json!({
            "method": method,
            "requestId": id,
            "params": [topic],
            "data": null,
        })
        .to_string()
    }

    /// Returns Some(heartbeat_reply) when the message was a heartbeat.
    fn on_message(&self, raw: &str) -> Option<String> {
        let v: Value = serde_json::from_str(raw).ok()?;
        let topic = v.get("topic").and_then(|t| t.as_str()).unwrap_or("");
        if topic == "heartbeat" {
            return Some(
                serde_json::json!({
                    "method": "heartbeat",
                    "requestId": 0,
                    "params": [],
                    "data": v.get("data").cloned().unwrap_or(Value::Null),
                })
                .to_string(),
            );
        }
        if v.get("type").and_then(|t| t.as_str()) != Some("M") {
            return None;
        }
        let market_id: i64 = topic.strip_prefix("predictOrderbook/")?.parse().ok()?;
        let data = v.get("data")?;
        let book = Orderbook::from_json(data);
        if let Ok(mut st) = self.state.lock() {
            // Ignore late messages for a market we already switched away from.
            if let Some(desired) = st.desired_market {
                if market_id != desired {
                    return None;
                }
            }
            st.book = Some(book);
            st.book_market = Some(market_id);
            st.book_ts = now_sec();
            st.msg_count += 1;
        }
        self.wake.notify_one();
        None
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use rust_decimal_macros::dec;

    fn book() -> Orderbook {
        Orderbook::from_json(&serde_json::json!({
            "bids": [["0.40", "10"], ["0.38", "5"]],
            "asks": [["0.42", "7"], ["0.45", "9"]],
        }))
    }

    #[test]
    fn parses_and_orders_levels() {
        let b = book();
        assert_eq!(b.bids[0].price, dec!(0.40)); // best bid first
        assert_eq!(b.asks[0].price, dec!(0.42)); // best ask first
        assert_eq!(b.best_ask().unwrap().size, dec!(7));
    }

    #[test]
    fn parses_numeric_levels_too() {
        let b = Orderbook::from_json(&serde_json::json!({
            "bids": [[0.40, 10]],
            "asks": [[0.42, 7]],
        }));
        assert_eq!(b.asks[0].price, dec!(0.42));
    }

    #[test]
    fn down_book_is_the_mirror() {
        let d = book().derive_down();
        // Down ask = 1 - up bid, best (lowest) first: 1-0.40 = 0.60
        assert_eq!(d.asks[0].price, dec!(0.60));
        assert_eq!(d.asks[0].size, dec!(10));
        // Down bid = 1 - up ask, best (highest) first: 1-0.42 = 0.58
        assert_eq!(d.bids[0].price, dec!(0.58));
    }

    #[test]
    fn for_outcome_selects_side() {
        assert_eq!(book().for_outcome("up"), book());
        assert_eq!(book().for_outcome("down"), book().derive_down());
    }

    #[test]
    fn mirroring_is_involutive() {
        assert_eq!(book().derive_down().derive_down(), book());
    }

    #[test]
    fn empty_book_is_safe() {
        let b = Orderbook::from_json(&serde_json::json!({}));
        assert!(b.best_ask().is_none());
        assert!(b.derive_down().asks.is_empty());
    }
}
