#!/usr/bin/env python3
"""Decompose ask_fate probes to answer: how much of the missed-trade edge is
capturable by speed?

Background. The 2026-07 live run lost ~39% of its FOK snipes, and the venue
counterfactual said those missed windows were the *profitable* pool. But a
missed snipe dies one of two ways:
  consumed  - a faster competitor traded the ask -> a race we could win by being
              faster (SPEED-CAPTURABLE)
  cancelled - the maker pulled the ask before anyone traded -> no trade ever
              existed; no latency wins it (NOT speed-capturable)
plus two structural buckets:
  survived  - the ask was still there after track_sec: we simply didn't act; ANY
              reasonable latency fills it (a plumbing/wake problem, not a race)
  fok_oversize - we asked for more than the visible ladder held; FOK kills that
              at any speed (a SIZING fix, not speed)

live.py emits one `ask_fate` event per targeted ask (dry-run fires and live
NO_MARKET_MATCHes). This script reads those, prints the fate mix, an EV-weighted
"capturable" estimate, and a survival curve = fill-probability vs how fast we
act. Run after a few days of dry-run logging:

    python scripts/analyze_ask_fate.py logs/live_*.jsonl
"""
from __future__ import annotations

import argparse
import glob
import json
import statistics
from collections import Counter, defaultdict
from decimal import Decimal
from pathlib import Path


def load(paths: list[str]) -> list[dict]:
    events: list[dict] = []
    for pattern in paths:
        for fp in sorted(glob.glob(pattern)):
            with open(fp, encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        e = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if e.get("event_type") == "ask_fate":
                        events.append(e)
    return events


def edge_val(e: dict) -> float:
    try:
        return float(e.get("entry_edge") or 0)
    except (TypeError, ValueError):
        return 0.0


def pct(n: int, d: int) -> str:
    return f"{n/d:.1%}" if d else "n/a"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("logs", nargs="*", default=["logs/live_*.jsonl"], help="jsonl log globs")
    ap.add_argument("--latencies-ms", default="30,50,80,120,200",
                    help="hypothetical act-latencies for the survival curve")
    args = ap.parse_args()

    events = load(args.logs)
    if not events:
        print("no ask_fate events found. Run live.py (dry-run is fine) with the "
              "ask-fate instrumentation for a while first.")
        return 1

    total = len(events)
    fate = Counter(e.get("fate") for e in events)
    oversize = sum(1 for e in events if e.get("fok_oversize"))
    by_mode = Counter(e.get("mode") for e in events)

    print(f"=== ask_fate probes: {total}  (modes: {dict(by_mode)}) ===\n")
    print(f"{'fate':12} {'count':>6} {'share':>7}  meaning")
    meanings = {
        "consumed": "faster competitor took it  -> SPEED-CAPTURABLE",
        "partial": "partly taken, rest vanished -> partly speed",
        "cancelled": "maker pulled it, no trade   -> NOT speed",
        "survived": "still there after track_sec -> act faster/at all",
        "truncated": "window rolled before verdict",
    }
    for f in ("consumed", "partial", "cancelled", "survived", "truncated"):
        print(f"{f:12} {fate.get(f,0):>6} {pct(fate.get(f,0), total):>7}  {meanings[f]}")
    print(f"\n  fok_oversize (any fate): {oversize} ({pct(oversize, total)})  "
          f"-> a SIZING fix, not speed")

    # --- speed-capturable share, EV-weighted -----------------------------------
    # Weight each probe by its model edge, so a big-edge race counts more than a
    # marginal one. "Reachable now" = consumed/partial/survived (a trade existed
    # or the ask lingered); cancelled + oversize are written off.
    reachable = [e for e in events if e.get("fate") in ("consumed", "partial", "survived")]
    speed_races = [e for e in events if e.get("fate") in ("consumed", "partial")]
    edge_all = sum(edge_val(e) for e in events) or 1.0
    edge_reach = sum(edge_val(e) for e in reachable)
    edge_speed = sum(edge_val(e) for e in speed_races)
    print("\n=== capturable edge (weighted by model edge) ===")
    print(f"  competitor races (consumed/partial): {pct(len(speed_races), total)} of probes, "
          f"{edge_speed/edge_all:.0%} of edge  <- what raw SPEED wins")
    print(f"  + still-standing (survived):         adds to {pct(len(reachable), total)} of probes, "
          f"{edge_reach/edge_all:.0%} of edge  <- speed OR just acting")
    print(f"  written off (cancelled+oversize):    {pct(total-len(reachable), total)} of probes")

    # --- survival curve: fill-prob vs how fast we act --------------------------
    # gone_ms is the ask's lifetime after our fire signal. If we could act within
    # L ms, we'd fill every probe whose ask outlived L (survived => infinite).
    lifetimes = []
    for e in events:
        g = e.get("gone_ms")
        lifetimes.append(float("inf") if g is None else float(g))
    print("\n=== survival curve: P(ask still there | acted within L ms) ===")
    print("  (= fraction of snipes that would FILL at that act-latency)")
    for l in [float(x) for x in args.latencies_ms.split(",") if x.strip()]:
        alive = sum(1 for lt in lifetimes if lt >= l)
        print(f"  L = {l:>5.0f} ms : {pct(alive, total)}")
    finite = [lt for lt in lifetimes if lt != float("inf")]
    if finite:
        finite.sort()
        med = statistics.median(finite)
        print(f"\n  median ask lifetime (finite only): {med:.0f} ms  "
              f"(n_finite={len(finite)}, n_survived={total-len(finite)})")
        print("  competitor first-trade speed (consumed/partial):")
        fts = sorted(float(e["first_trade_ms"]) for e in speed_races if e.get("first_trade_ms") is not None)
        if fts:
            print(f"    p10={fts[len(fts)//10]:.0f}  p50={fts[len(fts)//2]:.0f}  "
                  f"p90={fts[min(len(fts)-1, len(fts)*9//10)]:.0f} ms  (n={len(fts)})")
            print("    -> we win a race only if our act-latency beats the competitor's here")

    # --- fate x edge band, to see if the GOOD races are the winnable kind ------
    print("\n=== fate mix within edge bands (are big-edge races winnable?) ===")
    bands = defaultdict(Counter)
    for e in events:
        ev = edge_val(e)
        b = "edge<0.05" if ev < 0.05 else ("0.05-0.10" if ev < 0.10 else "edge>=0.10")
        bands[b][e.get("fate")] += 1
    print(f"  {'band':11} {'n':>4} {'consumed':>9} {'cancelled':>9} {'survived':>9}")
    for b in ("edge<0.05", "0.05-0.10", "edge>=0.10"):
        c = bands[b]; n = sum(c.values())
        if n:
            print(f"  {b:11} {n:>4} {pct(c['consumed'],n):>9} {pct(c['cancelled'],n):>9} {pct(c['survived'],n):>9}")

    print("\nread: high 'consumed' + fast competitor times => speed pays. "
          "high 'cancelled' => the missed edge is a mirage. "
          "high 'survived' => you're leaving free fills on the table (wake/act sooner). "
          "high 'fok_oversize' => fix sizing, not latency.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
