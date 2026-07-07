#!/usr/bin/env python3
"""Historical backtest of the core probability model on real Binance data.

The live bot's entire edge comes from one thing: pricing each 15-minute BTC
window with `prob_close_above_open` (zero-drift Brownian motion on the Binance
mid) and sweeping predict.fun asks that lag that fair value. A fill-level
backtest would need predict.fun's *historical orderbook* (a paid data feed) to
know which stale asks were actually available. That is not on hand.

What IS freely available and what this script tests is the foundation the whole
strategy rests on: **is the model well-calibrated on real BTC price action?**
If, when the model says p_up = 0.80, the window actually closes up ~80% of the
time, then a taker buying that side for less than 0.80 has positive EV by
construction. If the model is overconfident, no execution edge can save it.

Method (mirrors live.py exactly):
- Pull continuous 1-second BTC/USDT klines from Binance's public API.
- Feed them through the SAME `EwmaVolEstimator` from model.py (vol carries
  across windows, as in live).
- Partition into 15-minute windows aligned to the 900s epoch grid predict.fun
  uses. S_start = mid at the window open; outcome = close > open (flat = down,
  matching live's window_winner).
- At several checkpoints inside each window, compute p_up from the price and
  vol available *at that instant* and pair it with the eventual outcome.

Reports calibration (assumption-free evidence) plus an EV-capture PnL that
assumes you buy the model's favoured side exactly `min_edge` below fair and
hold to settlement -- the settlement PnL the strategy earns *if* it can capture
that edge. No predict.fun key required.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import sys
import time
import urllib.request
from pathlib import Path
from typing import Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from model import EwmaVolEstimator, prob_close_above_open  # noqa: E402

WINDOW_SEC = 900  # predict.fun BTC 15-minute grid (epoch-aligned multiples of 900)
BINANCE_HOSTS = (
    "https://api.binance.com",
    "https://data-api.binance.vision",
)


# --- data fetch ----------------------------------------------------------------


def _get_json(url: str, timeout: float = 20.0):
    req = urllib.request.Request(url, headers={"user-agent": "model-backtest/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.load(resp)


CHUNK_MS = 1_000_000  # 1000 klines * 1000ms; also the absolute cache-grid size


def fetch_1s_closes(
    symbol: str, since_ms: int, until_ms: int, cache_dir: Path, verbose: bool
) -> Dict[int, float]:
    """Return {second_ts -> close} across [since, until).

    Fetches on a fixed absolute-time grid (1000-second chunks anchored to epoch
    0), so the cache key for a given wall-clock slice is identical on every run
    regardless of the requested [since, until). That makes re-runs -- and shifts
    in "now" between days -- reuse cache instead of re-downloading everything.
    """
    cache_dir.mkdir(parents=True, exist_ok=True)
    closes: Dict[int, float] = {}
    host_idx = 0
    total_reqs = 0
    chunk_start = (since_ms // CHUNK_MS) * CHUNK_MS
    while chunk_start < until_ms:
        chunk_key = chunk_start // CHUNK_MS
        cache_file = cache_dir / f"{symbol}_{chunk_key}.json"
        rows = None
        if cache_file.exists():
            try:
                rows = json.loads(cache_file.read_text(encoding="utf-8"))
            except Exception:
                rows = None
        if rows is None:
            url = (
                f"{BINANCE_HOSTS[host_idx]}/api/v3/klines?symbol={symbol}"
                f"&interval=1s&startTime={chunk_start}&endTime={chunk_start + CHUNK_MS - 1}&limit=1000"
            )
            for attempt in range(4):
                try:
                    rows = _get_json(url)
                    break
                except Exception as exc:  # rotate host / back off
                    if verbose:
                        print(f"  fetch retry ({type(exc).__name__}) at {chunk_start}", file=sys.stderr)
                    host_idx = (host_idx + 1) % len(BINANCE_HOSTS)
                    url = (
                        f"{BINANCE_HOSTS[host_idx]}/api/v3/klines?symbol={symbol}"
                        f"&interval=1s&startTime={chunk_start}&endTime={chunk_start + CHUNK_MS - 1}&limit=1000"
                    )
                    time.sleep(0.6 * (attempt + 1))
            else:
                raise RuntimeError(f"failed to fetch klines at {chunk_start}")
            cache_file.write_text(json.dumps(rows), encoding="utf-8")
            total_reqs += 1
            if total_reqs % 25 == 0 and verbose:
                got = dt.datetime.fromtimestamp(chunk_start / 1000, tz=dt.timezone.utc)
                print(f"  fetched {total_reqs} live requests, at {got:%Y-%m-%d %H:%M}", file=sys.stderr)
        for row in rows or []:
            open_ms = int(row[0])
            closes[open_ms // 1000] = float(row[4])
        chunk_start += CHUNK_MS
    return {sec: px for sec, px in closes.items() if since_ms // 1000 <= sec < until_ms // 1000}


# --- model replay --------------------------------------------------------------


def build_sigma_series(
    closes: Dict[int, float], params: Dict[str, float]
) -> Dict[int, Optional[float]]:
    """Feed the 1s series through the live vol estimator; snapshot sigma per second."""
    vol = EwmaVolEstimator(
        half_life_sec=params["vol_half_life_sec"],
        sample_interval_sec=params["vol_sample_interval_sec"],
        min_samples=int(params["vol_min_samples"]),
        sigma_floor_per_sqrt_sec=params["sigma_floor_per_sqrt_sec"],
    )
    sigma_at: Dict[int, Optional[float]] = {}
    for sec in sorted(closes):
        vol.update(float(sec), closes[sec])
        sigma_at[sec] = vol.sigma_per_sqrt_sec()
    return sigma_at


def price_at(closes: Dict[int, float], sec: int, grace: int = 5) -> Optional[float]:
    for delta in range(0, grace + 1):
        if sec + delta in closes:
            return closes[sec + delta]
        if delta and sec - delta in closes:
            return closes[sec - delta]
    return None


def replay(
    closes: Dict[int, float],
    sigma_at: Dict[int, Optional[float]],
    checkpoints_elapsed: List[int],
) -> List[Dict]:
    """One record per (window, checkpoint) with model prob and realised outcome."""
    if not closes:
        return []
    secs = sorted(closes)
    first, last = secs[0], secs[-1]
    records: List[Dict] = []
    w_start = (first // WINDOW_SEC) * WINDOW_SEC
    if w_start < first:
        w_start += WINDOW_SEC
    while w_start + WINDOW_SEC <= last:
        w_end = w_start + WINDOW_SEC
        s_start = price_at(closes, w_start)
        s_end = price_at(closes, w_end - 1)
        if s_start is None or s_end is None:
            w_start += WINDOW_SEC
            continue
        outcome_up = s_end > s_start
        for elapsed in checkpoints_elapsed:
            ts = w_start + elapsed
            remaining = WINDOW_SEC - elapsed
            px = price_at(closes, ts)
            sigma = sigma_at.get(ts)
            if px is None or sigma is None:
                continue
            p_up = prob_close_above_open(px, s_start, sigma, float(remaining))
            records.append(
                {
                    "window_start": w_start,
                    "elapsed": elapsed,
                    "remaining": remaining,
                    "p_up": p_up,
                    "outcome_up": outcome_up,
                    "sigma": sigma,
                    "move_bps": (px - s_start) / s_start * 1e4,
                }
            )
        w_start += WINDOW_SEC
    return records


# --- metrics -------------------------------------------------------------------


def _logloss(p: float, y: int, eps: float = 1e-6) -> float:
    p = min(max(p, eps), 1 - eps)
    return -(y * math.log(p) + (1 - y) * math.log(1 - p))


def calibration_table(records: List[Dict], bins: int = 10) -> List[Dict]:
    edges = [i / bins for i in range(bins + 1)]
    table = []
    for i in range(bins):
        lo, hi = edges[i], edges[i + 1]
        subset = [r for r in records if (lo <= r["p_up"] < hi) or (i == bins - 1 and r["p_up"] == 1.0)]
        if not subset:
            table.append({"bin": f"{lo:.1f}-{hi:.1f}", "n": 0, "mean_pred": None, "realized_up": None})
            continue
        mean_pred = sum(r["p_up"] for r in subset) / len(subset)
        realized = sum(1 for r in subset if r["outcome_up"]) / len(subset)
        table.append(
            {
                "bin": f"{lo:.1f}-{hi:.1f}",
                "n": len(subset),
                "mean_pred": mean_pred,
                "realized_up": realized,
            }
        )
    return table


def summarize(records: List[Dict], min_edge: float, fire_min_p: float) -> Dict:
    n = len(records)
    if n == 0:
        return {"n": 0}
    y = [1 if r["outcome_up"] else 0 for r in records]
    brier = sum((r["p_up"] - yi) ** 2 for r, yi in zip(records, y)) / n
    logloss = sum(_logloss(r["p_up"], yi) for r, yi in zip(records, y)) / n
    base_up = sum(y) / n

    conf_hi = [r for r in records if r["p_up"] >= 0.8]
    conf_lo = [r for r in records if r["p_up"] <= 0.2]
    hi_hit = (sum(1 for r in conf_hi if r["outcome_up"]) / len(conf_hi)) if conf_hi else None
    lo_hit = (sum(1 for r in conf_lo if not r["outcome_up"]) / len(conf_lo)) if conf_lo else None

    # EV-capture PnL: buy the favoured side exactly min_edge below fair, hold to
    # settlement. Only "fire" when the favoured probability clears fire_min_p
    # (proxy for a stale cheap ask actually existing when the model is confident).
    fires = 0
    pnl = 0.0
    wins = 0
    for r in records:
        p_fav = max(r["p_up"], 1 - r["p_up"])
        side_up = r["p_up"] >= 0.5
        if p_fav < fire_min_p:
            continue
        cost = p_fav - min_edge
        if not (0.0 < cost < 1.0):
            continue
        won = (side_up and r["outcome_up"]) or ((not side_up) and (not r["outcome_up"]))
        pnl += (1.0 if won else 0.0) - cost
        fires += 1
        wins += 1 if won else 0
    return {
        "n": n,
        "base_up_rate": base_up,
        "brier": brier,
        "logloss": logloss,
        "confident_up_ge_0.8": {"n": len(conf_hi), "realized_up_rate": hi_hit},
        "confident_dn_le_0.2": {"n": len(conf_lo), "realized_dn_rate": lo_hit},
        "ev_capture": {
            "fire_min_p": fire_min_p,
            "min_edge": min_edge,
            "fires": fires,
            "wins": wins,
            "win_rate": (wins / fires) if fires else None,
            "total_pnl_per_contract": pnl,
            "avg_pnl_per_fire": (pnl / fires) if fires else None,
        },
    }


# --- reporting -----------------------------------------------------------------


def fmt(x, nd=4):
    return "n/a" if x is None else f"{x:.{nd}f}"


def print_report(summary: Dict, calib: List[Dict], by_remaining: Dict, meta: Dict) -> None:
    print("\n" + "=" * 68)
    print("  MODEL CALIBRATION BACKTEST  (core probability model on real BTC)")
    print("=" * 68)
    print(f"  Symbol         : {meta['symbol']}")
    print(f"  Window         : {meta['since']}  ->  {meta['until']}  ({meta['days']:.1f}d)")
    print(f"  15m windows    : {meta['windows']}")
    print(f"  Checkpoints    : {meta['checkpoints']} per window  ->  {summary['n']} samples")
    print(f"  Base up-rate   : {fmt(summary['base_up_rate'])}  (sanity: ~0.5 expected)")
    print("-" * 68)
    print(f"  Brier score    : {fmt(summary['brier'])}   (lower better; 0.25 = coin flip)")
    print(f"  Log loss       : {fmt(summary['logloss'])}   (lower better; 0.693 = coin flip)")
    c_hi = summary["confident_up_ge_0.8"]
    c_lo = summary["confident_dn_le_0.2"]
    print(f"  p_up >= 0.80   : realised up {fmt(c_hi['realized_up_rate'])}  (n={c_hi['n']})")
    print(f"  p_up <= 0.20   : realised down {fmt(c_lo['realized_dn_rate'])}  (n={c_lo['n']})")
    print("-" * 68)
    print("  Calibration (predicted p_up vs realised up-rate):")
    print(f"    {'bin':<10}{'n':>7}{'mean_pred':>12}{'realised_up':>14}{'gap':>9}")
    for row in calib:
        if row["n"] == 0:
            continue
        gap = row["realized_up"] - row["mean_pred"]
        print(
            f"    {row['bin']:<10}{row['n']:>7}{fmt(row['mean_pred'],3):>12}"
            f"{fmt(row['realized_up'],3):>14}{gap:>+9.3f}"
        )
    print("-" * 68)
    ev = summary["ev_capture"]
    print(f"  EV-CAPTURE PnL  (buy model's pick {ev['min_edge']:+.3f} below fair, hold to settle;")
    print(f"                   only when favoured p >= {ev['fire_min_p']}):")
    print(f"    fires        : {ev['fires']}")
    print(f"    win rate     : {fmt(ev['win_rate'])}")
    print(f"    total PnL    : {fmt(ev['total_pnl_per_contract'],2)} per contract")
    print(f"    avg / fire   : {fmt(ev['avg_pnl_per_fire'])}  (if calibrated, ~= min_edge {ev['min_edge']})")
    print("-" * 68)
    print("  By time-remaining in window:")
    print(f"    {'remaining':>10}{'n':>7}{'brier':>9}{'conf>=.8 up':>13}{'ev fires':>10}{'ev avg':>9}")
    for rem in sorted(by_remaining, reverse=True):
        s = by_remaining[rem]
        chi = s["confident_up_ge_0.8"]
        ev2 = s["ev_capture"]
        print(
            f"    {rem:>8}s {s['n']:>6}{fmt(s['brier'],3):>9}"
            f"{fmt(chi['realized_up_rate'],3):>13}{ev2['fires']:>10}{fmt(ev2['avg_pnl_per_fire']):>9}"
        )
    print("=" * 68)
    print("  NOTE: This validates the model, not fill quality. It assumes you can")
    print("  buy the favoured side min_edge below fair -- whether a stale ask that")
    print("  cheap actually exists needs predict.fun historical books (paid feed).")
    print("=" * 68 + "\n")


def main() -> int:
    ap = argparse.ArgumentParser(description="Backtest the core BTC up/down probability model on historical Binance data")
    ap.add_argument("--symbol", default="BTCUSDT")
    ap.add_argument("--days", type=float, default=5.0)
    ap.add_argument("--until-utc", default="", help="ISO end; default now")
    ap.add_argument("--checkpoints", default="60,180,360,600,780,840",
                    help="Comma seconds-elapsed within each 900s window to evaluate")
    ap.add_argument("--min-edge", type=float, default=0.02)
    ap.add_argument("--fire-min-p", type=float, default=0.60,
                    help="Only count EV-capture fires when the favoured prob clears this")
    ap.add_argument("--vol-half-life-sec", type=float, default=300.0)
    ap.add_argument("--vol-sample-interval-sec", type=float, default=1.0)
    ap.add_argument("--vol-min-samples", type=int, default=60)
    ap.add_argument("--sigma-floor-per-sqrt-sec", type=float, default=1e-5)
    ap.add_argument("--cache-dir", default=str(ROOT / "reports" / "backtest" / "binance_1s_cache"))
    ap.add_argument("--out", default=str(ROOT / "reports" / "backtest" / "model_backtest_summary.json"))
    ap.add_argument("--verbose", action="store_true")
    args = ap.parse_args()

    until_ms = (
        int(dt.datetime.fromisoformat(args.until_utc.replace("Z", "+00:00")).timestamp() * 1000)
        if args.until_utc
        else int(time.time() * 1000)
    )
    since_ms = until_ms - int(args.days * 86400 * 1000)
    checkpoints = [int(x) for x in args.checkpoints.split(",") if x.strip()]

    print(f"Fetching {args.symbol} 1s klines for {args.days:.1f} days ...", file=sys.stderr)
    closes = fetch_1s_closes(args.symbol, since_ms, until_ms, Path(args.cache_dir), args.verbose)
    print(f"  got {len(closes)} 1-second closes", file=sys.stderr)
    if len(closes) < WINDOW_SEC * 2:
        print("Not enough data returned.", file=sys.stderr)
        return 1

    vol_params = {
        "vol_half_life_sec": args.vol_half_life_sec,
        "vol_sample_interval_sec": args.vol_sample_interval_sec,
        "vol_min_samples": args.vol_min_samples,
        "sigma_floor_per_sqrt_sec": args.sigma_floor_per_sqrt_sec,
    }
    sigma_at = build_sigma_series(closes, vol_params)
    records = replay(closes, sigma_at, checkpoints)
    if not records:
        print("No records produced (vol never warmed up?).", file=sys.stderr)
        return 1

    summary = summarize(records, args.min_edge, args.fire_min_p)
    calib = calibration_table(records)
    by_remaining: Dict[int, Dict] = {}
    for rem in sorted({r["remaining"] for r in records}, reverse=True):
        subset = [r for r in records if r["remaining"] == rem]
        by_remaining[rem] = summarize(subset, args.min_edge, args.fire_min_p)

    windows = len({r["window_start"] for r in records})
    meta = {
        "symbol": args.symbol,
        "since": dt.datetime.fromtimestamp(since_ms / 1000, tz=dt.timezone.utc).strftime("%Y-%m-%d %H:%M"),
        "until": dt.datetime.fromtimestamp(until_ms / 1000, tz=dt.timezone.utc).strftime("%Y-%m-%d %H:%M"),
        "days": args.days,
        "windows": windows,
        "checkpoints": len(checkpoints),
    }

    print_report(summary, calib, by_remaining, meta)

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps(
            {
                "meta": meta,
                "params": {**vol_params, "min_edge": args.min_edge, "fire_min_p": args.fire_min_p,
                           "checkpoints": checkpoints},
                "summary": summary,
                "calibration": calib,
                "by_remaining": {str(k): v for k, v in by_remaining.items()},
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    print(f"Wrote {out_path}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
