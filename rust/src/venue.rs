//! predict.fun REST: market discovery, window parsing, outcome tokens.
//! Port of the relevant parts of `bot.py`.

use rust_decimal::Decimal;
use serde_json::Value;

#[derive(Debug, Clone)]
pub struct Market {
    pub raw: Value,
}

impl Market {
    pub fn id(&self) -> String {
        self.raw
            .get("id")
            .map(|v| match v {
                Value::String(s) => s.clone(),
                other => other.to_string(),
            })
            .unwrap_or_default()
    }

    pub fn category_slug(&self) -> String {
        self.raw
            .get("categorySlug")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .to_lowercase()
    }

    pub fn title(&self) -> String {
        self.raw
            .get("title")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .to_string()
    }

    pub fn fee_rate_bps(&self) -> i64 {
        self.raw
            .get("feeRateBps")
            .and_then(|v| v.as_i64())
            .unwrap_or(0)
    }

    fn variant<'a>(&'a self, key: &str) -> Option<&'a Value> {
        self.raw.get("variantData")?.get(key)
    }

    /// The venue's official window open, once published.
    pub fn start_price(&self) -> Option<Decimal> {
        decimal_from_json(self.variant("startPrice")?)
    }

    /// Present only after the window closed (used to skip stale markets).
    pub fn end_price(&self) -> Option<Decimal> {
        decimal_from_json(self.variant("endPrice")?)
    }

    pub fn trading_status(&self) -> String {
        self.raw
            .get("tradingStatus")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .to_uppercase()
    }

    pub fn market_variant(&self) -> String {
        self.raw
            .get("marketVariant")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .to_uppercase()
    }

    /// On-chain token id for "up"/"down" (matched on the outcome name).
    pub fn token_for_outcome(&self, outcome: &str) -> Option<String> {
        let outcomes = self.raw.get("outcomes")?.as_array()?;
        let want = if outcome.eq_ignore_ascii_case("up") {
            "up"
        } else {
            "down"
        };
        outcomes
            .iter()
            .find(|o| {
                o.get("name")
                    .and_then(|n| n.as_str())
                    .map(|n| n.eq_ignore_ascii_case(want))
                    .unwrap_or(false)
            })
            .and_then(|o| o.get("onChainId"))
            .map(|v| match v {
                Value::String(s) => s.clone(),
                other => other.to_string(),
            })
    }

    pub fn duration_minutes(&self) -> Option<i64> {
        let slug = self.category_slug();
        // e.g. "btc-updown-15m-1783334700"
        if let Some(m) = find_minutes_token(&slug) {
            return Some(m);
        }
        // e.g. "...-2026-07-17-09-15-15-minutes"
        if let Some(rest) = slug.strip_suffix("-minutes") {
            if let Some(last) = rest.rsplit('-').next() {
                return last.parse::<i64>().ok();
            }
        }
        None
    }

    /// Port of `bot.predict_market_matches_asset` — deliberately strict:
    /// the price-feed symbol, a `"<sym>-"` slug prefix, or a whole-word hit in
    /// the title. Substring/alias matching would let an ETH market through on
    /// a stray "bitcoin" elsewhere in the payload.
    pub fn matches_asset(&self, asset: &str) -> bool {
        let sym = asset.to_lowercase();
        let feed_symbol = self
            .variant("priceFeedSymbol")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .to_lowercase();
        if feed_symbol.starts_with(&sym) {
            return true;
        }
        if self.category_slug().starts_with(&format!("{sym}-")) {
            return true;
        }
        contains_word(&self.title().to_lowercase(), &sym)
    }

    /// (start_ms, end_ms, source). Mirrors `bot.parse_predict_market_window`.
    pub fn window(&self) -> (Option<i64>, Option<i64>, &'static str) {
        let slug = self.category_slug();

        // "<...>-YYYY-MM-DD-HH-MM-<dur>-minutes" (US Eastern wall clock)
        if let Some(rest) = slug.strip_suffix("-minutes") {
            let parts: Vec<&str> = rest.split('-').collect();
            if parts.len() >= 6 {
                let tail = &parts[parts.len() - 6..];
                let nums: Option<Vec<i64>> = tail.iter().map(|p| p.parse::<i64>().ok()).collect();
                if let Some(n) = nums {
                    if let Some(start_ms) =
                        eastern_local_to_ms(n[0] as i32, n[1] as u32, n[2] as u32, n[3] as u32, n[4] as u32)
                    {
                        return (Some(start_ms), Some(start_ms + n[5] * 60_000), "category_slug_et");
                    }
                }
            }
        }

        // "<...>-<10-digit epoch>" with an optional "<n>m" duration token.
        if let Some(epoch) = find_epoch10(&slug) {
            let duration = find_minutes_token(&slug).unwrap_or(15);
            let start_ms = epoch * 1000;
            return (
                Some(start_ms),
                Some(start_ms + duration * 60_000),
                "category_slug_epoch",
            );
        }

        (None, None, "missing")
    }
}

/// `\bword\b` without pulling in a regex engine: the match must not be flanked
/// by alphanumerics (Python's `\b` also treats `_` as a word char, but no
/// asset symbol or venue title uses one).
fn contains_word(haystack: &str, word: &str) -> bool {
    if word.is_empty() {
        return false;
    }
    let bytes = haystack.as_bytes();
    let mut from = 0usize;
    while let Some(rel) = haystack[from..].find(word) {
        let start = from + rel;
        let end = start + word.len();
        let left_ok = start == 0 || !(bytes[start - 1] as char).is_alphanumeric();
        let right_ok = end == bytes.len() || !(bytes[end] as char).is_alphanumeric();
        if left_ok && right_ok {
            return true;
        }
        from = start + 1;
    }
    false
}

fn decimal_from_json(v: &Value) -> Option<Decimal> {
    match v {
        Value::String(s) => s.parse::<Decimal>().ok(),
        Value::Number(n) => n.to_string().parse::<Decimal>().ok(),
        _ => None,
    }
}

/// First "<n>m" token in a slug (e.g. "15m" in "btc-updown-15m-1783334700").
fn find_minutes_token(slug: &str) -> Option<i64> {
    for part in slug.split('-') {
        if let Some(num) = part.strip_suffix('m') {
            if !num.is_empty() && num.chars().all(|c| c.is_ascii_digit()) {
                return num.parse().ok();
            }
        }
    }
    None
}

/// First standalone 10-digit epoch component in a slug.
fn find_epoch10(slug: &str) -> Option<i64> {
    slug.split('-')
        .find(|p| p.len() == 10 && p.chars().all(|c| c.is_ascii_digit()))
        .and_then(|p| p.parse().ok())
}

/// Day-of-month of the `nth` `weekday` (Mon=0) of a month. Port of
/// `bot.nth_weekday_of_month`.
fn nth_weekday_of_month(year: i32, month: u32, weekday: u32, nth: u32) -> u32 {
    let first_dow = day_of_week(year, month, 1); // Mon=0
    let offset = (weekday + 7 - first_dow) % 7;
    1 + offset + (nth - 1) * 7
}

/// Sakamoto's algorithm, returned as Mon=0..Sun=6.
fn day_of_week(year: i32, month: u32, day: u32) -> u32 {
    let t = [0, 3, 2, 5, 0, 3, 5, 1, 4, 6, 2, 4];
    let mut y = year;
    if month < 3 {
        y -= 1;
    }
    let dow = (y + y / 4 - y / 100 + y / 400 + t[(month - 1) as usize] + day as i32) % 7; // Sun=0
    ((dow + 6) % 7) as u32 // shift to Mon=0
}

/// US Eastern UTC offset in hours for a local timestamp. DST runs from the
/// second Sunday in March to the first Sunday in November (prediction-market
/// titles say "ET", not EST/EDT).
fn eastern_offset_hours(year: i32, month: u32, day: u32, hour: u32) -> i64 {
    let start_day = nth_weekday_of_month(year, 3, 6, 2); // Sunday = 6 in Mon=0 space
    let end_day = nth_weekday_of_month(year, 11, 6, 1);
    let as_tuple = (month, day, hour);
    let dst_start = (3u32, start_day, 2u32);
    let dst_end = (11u32, end_day, 2u32);
    if as_tuple >= dst_start && as_tuple < dst_end {
        -4
    } else {
        -5
    }
}

/// Days since the Unix epoch for a civil date (Howard Hinnant's algorithm).
fn days_from_civil(y: i32, m: u32, d: u32) -> i64 {
    let y = if m <= 2 { y - 1 } else { y } as i64;
    let era = if y >= 0 { y } else { y - 399 } / 400;
    let yoe = y - era * 400;
    let mp = ((m + 9) % 12) as i64;
    let doy = (153 * mp + 2) / 5 + d as i64 - 1;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    era * 146_097 + doe - 719_468
}

fn eastern_local_to_ms(year: i32, month: u32, day: u32, hour: u32, minute: u32) -> Option<i64> {
    if !(1..=12).contains(&month) || !(1..=31).contains(&day) || hour > 23 || minute > 59 {
        return None;
    }
    let offset = eastern_offset_hours(year, month, day, hour);
    let secs = days_from_civil(year, month, day) * 86_400 + (hour as i64) * 3600 + (minute as i64) * 60;
    Some((secs - offset * 3600) * 1000)
}

/// Pick the active window: soonest end time that is still in the future.
/// Mirrors `bot.select_active_predict_market`.
pub fn select_active_market(markets: &[Market], asset: &str, minutes: i64, now_ms: i64) -> Option<Market> {
    let mut best: Option<(i64, Market)> = None;
    for m in markets {
        if m.trading_status() != "OPEN" {
            continue;
        }
        if m.market_variant() != "CRYPTO_UP_DOWN" {
            continue;
        }
        if !m.matches_asset(asset) {
            continue;
        }
        if m.duration_minutes() != Some(minutes) {
            continue;
        }
        if m.end_price().is_some() {
            continue; // window already ended, awaiting resolution
        }
        let (_start, end, _src) = m.window();
        let Some(end_ms) = end else { continue };
        if end_ms <= now_ms {
            continue;
        }
        if best.as_ref().map(|(e, _)| end_ms < *e).unwrap_or(true) {
            best = Some((end_ms, m.clone()));
        }
    }
    best.map(|(_, m)| m)
}

// --- REST client ---------------------------------------------------------------

#[cfg(feature = "live")]
use anyhow::{anyhow, Result};

#[cfg(feature = "live")]
pub struct PublicClient {
    base_url: String,
    api_key: String,
    http: reqwest::Client,
}

#[cfg(feature = "live")]
impl PublicClient {
    pub fn new(base_url: &str, api_key: &str) -> Result<Self> {
        Ok(Self {
            base_url: base_url.trim_end_matches('/').to_string(),
            api_key: api_key.to_string(),
            http: reqwest::Client::builder()
                .timeout(std::time::Duration::from_secs(10))
                .build()?,
        })
    }

    async fn get_json(&self, path: &str) -> Result<Value> {
        let mut req = self.http.get(format!("{}{}", self.base_url, path));
        if !self.api_key.is_empty() {
            req = req.header("x-api-key", &self.api_key);
        }
        let resp = req.send().await?;
        let status = resp.status();
        let body = resp.text().await?;
        if !status.is_success() {
            return Err(anyhow!("GET {path} HTTP {status}: {}", &body[..body.len().min(200)]));
        }
        Ok(serde_json::from_str(&body)?)
    }

    pub async fn crypto_up_down_markets(&self) -> Result<Vec<Market>> {
        let payload = self
            .get_json("/v1/markets?marketVariant=CRYPTO_UP_DOWN&status=OPEN&first=100")
            .await?;
        Ok(payload
            .get("data")
            .and_then(|d| d.as_array())
            .map(|arr| arr.iter().map(|raw| Market { raw: raw.clone() }).collect())
            .unwrap_or_default())
    }

    pub async fn market(&self, market_id: &str) -> Result<Market> {
        let payload = self.get_json(&format!("/v1/markets/{market_id}")).await?;
        Ok(Market {
            raw: payload.get("data").cloned().unwrap_or(Value::Null),
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn mkt(slug: &str) -> Market {
        Market {
            raw: json!({
                "id": "705468",
                "categorySlug": slug,
                "title": "Bitcoin Up or Down",
                "tradingStatus": "OPEN",
                "marketVariant": "CRYPTO_UP_DOWN",
                "feeRateBps": 200,
                "outcomes": [
                    {"name": "Up", "onChainId": "111"},
                    {"name": "Down", "onChainId": "222"},
                ],
                "variantData": {"startPrice": "62801.715"},
            }),
        }
    }

    #[test]
    fn parses_epoch_slug_window() {
        // Observed live: btc-updown-15m-1783487700 -> 15-minute window.
        let m = mkt("btc-updown-15m-1783487700");
        let (start, end, src) = m.window();
        assert_eq!(src, "category_slug_epoch");
        assert_eq!(start, Some(1_783_487_700_000));
        assert_eq!(end, Some(1_783_487_700_000 + 900_000));
        assert_eq!(m.duration_minutes(), Some(15));
    }

    #[test]
    fn parses_eastern_dated_slug_window() {
        // 2026-07-17 09:15 ET is EDT (UTC-4) -> 13:15 UTC.
        let m = mkt("bitcoin-up-or-down-2026-07-17-09-15-15-minutes");
        let (start, end, src) = m.window();
        assert_eq!(src, "category_slug_et");
        let expected = (days_from_civil(2026, 7, 17) * 86_400 + 13 * 3600 + 15 * 60) * 1000;
        assert_eq!(start, Some(expected));
        assert_eq!(end, Some(expected + 900_000));
    }

    #[test]
    fn winter_dates_use_est() {
        // 2026-01-15 09:15 ET is EST (UTC-5) -> 14:15 UTC.
        let ms = eastern_local_to_ms(2026, 1, 15, 9, 15).unwrap();
        let expected = (days_from_civil(2026, 1, 15) * 86_400 + 14 * 3600 + 15 * 60) * 1000;
        assert_eq!(ms, expected);
    }

    #[test]
    fn missing_window_is_reported() {
        let m = mkt("no-useful-slug");
        assert_eq!(m.window().2, "missing");
    }

    #[test]
    fn reads_fields_and_tokens() {
        let m = mkt("btc-updown-15m-1783487700");
        assert_eq!(m.id(), "705468");
        assert_eq!(m.fee_rate_bps(), 200);
        assert_eq!(m.start_price(), Some("62801.715".parse().unwrap()));
        assert_eq!(m.end_price(), None);
        assert_eq!(m.token_for_outcome("up").as_deref(), Some("111"));
        assert_eq!(m.token_for_outcome("down").as_deref(), Some("222"));
        assert!(m.matches_asset("btc")); // slug prefix "btc-"
        assert!(!m.matches_asset("eth"));
    }

    #[test]
    fn asset_match_is_word_exact_not_substring() {
        // Title says "Bitcoin", not "btc": only the slug prefix should decide,
        // so an ETH-slugged market must not be picked up as BTC.
        let mut eth = mkt("eth-updown-15m-1783487700");
        eth.raw["title"] = json!("Bitcoin Up or Down");
        assert!(!eth.matches_asset("btc"));
        assert!(eth.matches_asset("eth"));

        // A title with the bare symbol as a word does match.
        let mut titled = mkt("crypto-updown-15m-1783487700");
        titled.raw["title"] = json!("BTC Up or Down");
        assert!(titled.matches_asset("btc"));

        // ...but an embedded substring does not.
        let mut embedded = mkt("crypto-updown-15m-1783487700");
        embedded.raw["title"] = json!("WBTCX Up or Down");
        assert!(!embedded.matches_asset("btc"));
    }

    #[test]
    fn price_feed_symbol_matches() {
        let mut m = mkt("crypto-updown-15m-1783487700");
        m.raw["title"] = json!("Some Market");
        m.raw["variantData"]["priceFeedSymbol"] = json!("BTCUSDT");
        assert!(m.matches_asset("btc"));
    }

    #[test]
    fn selects_soonest_live_window_and_skips_finished() {
        let now = 1_783_487_700_000i64;
        let soon = mkt("btc-updown-15m-1783487700"); // ends now+900s
        let later = mkt("btc-updown-15m-1783488600"); // ends later
        let mut ended = mkt("btc-updown-15m-1783486800");
        ended.raw["variantData"]["endPrice"] = json!("62000");
        let mut closed = mkt("btc-updown-15m-1783489500");
        closed.raw["tradingStatus"] = json!("CLOSED");

        let picked = select_active_market(
            &[later.clone(), ended, closed, soon.clone()],
            "btc",
            15,
            now,
        )
        .expect("a market");
        assert_eq!(picked.category_slug(), soon.category_slug());
    }

    #[test]
    fn wrong_duration_or_asset_is_skipped() {
        let now = 1_783_487_700_000i64;
        let hourly = mkt("btc-updown-60m-1783487700");
        assert!(select_active_market(&[hourly], "btc", 15, now).is_none());
        let mut eth = mkt("eth-updown-15m-1783487700");
        eth.raw["title"] = json!("Ethereum Up or Down");
        assert!(select_active_market(&[eth], "btc", 15, now).is_none());
    }

    #[test]
    fn dst_boundaries_match_python_rule() {
        // 2026: DST starts Sun Mar 8, ends Sun Nov 1.
        assert_eq!(nth_weekday_of_month(2026, 3, 6, 2), 8);
        assert_eq!(nth_weekday_of_month(2026, 11, 6, 1), 1);
        assert_eq!(eastern_offset_hours(2026, 3, 8, 1), -5); // before 02:00
        assert_eq!(eastern_offset_hours(2026, 3, 8, 3), -4); // after
        assert_eq!(eastern_offset_hours(2026, 11, 1, 1), -4);
        assert_eq!(eastern_offset_hours(2026, 11, 1, 3), -5);
    }
}
