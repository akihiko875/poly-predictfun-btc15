#!/usr/bin/env python3
"""Differential test: the Rust decision core vs the Python one.

The Rust port only earns trust if it decides *identically* to the code that has
actually been trading. This drives a grid of inputs — deliberately dense around
the boundaries that have bitten us (the venue's shares x price minimum, the
conviction floor, exposure caps, the share grid) — through both engines and
diffs every field.

Usage:
    python scripts/check_rust_parity.py [--bin PATH_TO_parity_EXE]

Exit code 0 = identical on every case.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from decimal import Decimal
from itertools import product
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from live import evaluate_taker_side  # noqa: E402

D = Decimal


def build_grid() -> list[dict]:
    cases: list[dict] = []

    # Core sweep: probability x ask x depth x fee, at the live thresholds.
    for p, ask, size, fee, min_edge, conv in product(
        [0.0, 0.19, 0.2, 0.35, 0.4, 0.401, 0.5, 0.599, 0.6, 0.601, 0.75, 0.9, 0.999999, 1.0],
        ["0.01", "0.02", "0.19", "0.26", "0.5", "0.52", "0.76", "0.85", "0.9", "0.99"],
        ["0.5", "1.06", "1.8", "10", "152.35", "100000"],
        [0, 200],
        ["0.02", "0.04"],
        ["0", "0.6"],
    ):
        cases.append(
            {
                "outcome": "up",
                "p_model": p,
                "ask": ask,
                "ask_size": size,
                "fee_rate_bps": fee,
                "min_edge": min_edge,
                "conviction_floor": conv,
                "bankroll": "100",
                "kelly_multiplier": "0.25",
                "max_notional_per_order": "5.00",
                "remaining_window_notional": "20.00",
                "remaining_daily_notional": "200.00",
                "min_order_value": "0.90",
            }
        )

    # Sizing/exposure corners: min-lot mode, exhausted budgets, no floor.
    for kelly_mult, per_order, window_left, daily_left, min_val in product(
        ["0", "0.25", "1"],
        ["0.50", "2.00", "5.00"],
        ["0", "0.004", "0.91", "10.00"],
        ["0", "0.95", "100.00"],
        ["0", "0.90"],
    ):
        cases.append(
            {
                "outcome": "down",
                "p_model": 0.72,
                "ask": "0.55",
                "ask_size": "40",
                "fee_rate_bps": 200,
                "min_edge": "0.04",
                "conviction_floor": "0.6",
                "bankroll": "104.77",
                "kelly_multiplier": kelly_mult,
                "max_notional_per_order": per_order,
                "remaining_window_notional": window_left,
                "remaining_daily_notional": daily_left,
                "min_order_value": min_val,
            }
        )

    # Degenerate asks / missing book.
    for ask, size in [(None, "10"), ("0.5", None), ("0.5", "0"), ("0", "10"), ("1", "10"), ("1.5", "10")]:
        cases.append(
            {
                "outcome": "up",
                "p_model": 0.8,
                "ask": ask,
                "ask_size": size,
                "fee_rate_bps": 200,
                "min_edge": "0.02",
                "conviction_floor": "0",
                "bankroll": "100",
                "kelly_multiplier": "0.25",
                "max_notional_per_order": "5.00",
                "remaining_window_notional": "20.00",
                "remaining_daily_notional": "200.00",
                "min_order_value": "0.90",
            }
        )
    return cases


def python_decision(case: dict) -> dict:
    d = evaluate_taker_side(
        outcome=case["outcome"],
        p_model=case["p_model"],
        ask=D(case["ask"]) if case["ask"] is not None else None,
        ask_size=D(case["ask_size"]) if case["ask_size"] is not None else None,
        fee_rate_bps=case["fee_rate_bps"],
        min_edge=D(case["min_edge"]),
        bankroll=D(case["bankroll"]),
        kelly_multiplier=D(case["kelly_multiplier"]),
        max_notional_per_order=D(case["max_notional_per_order"]),
        remaining_window_notional=D(case["remaining_window_notional"]),
        remaining_daily_notional=D(case["remaining_daily_notional"]),
        min_order_value=D(case["min_order_value"]),
        conviction_floor=D(case["conviction_floor"]),
    )
    s = lambda x: str(x) if x is not None else None  # noqa: E731
    return {
        "fire": d.fire,
        "reason": d.reason,
        "shares": s(d.shares),
        "notional": s(d.notional),
        "edge": s(d.edge),
        "cost_per_share": s(d.cost_per_share),
        "fee_per_share": s(d.fee_per_share),
        "kelly": s(d.kelly),
    }


def norm(v):
    """Compare numbers by value, not by textual scale (0.90 == 0.9)."""
    if v is None:
        return None
    try:
        return D(v).normalize()
    except Exception:
        return v


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--bin", default="", help="path to the compiled `parity` binary")
    args = ap.parse_args()

    exe = args.bin
    if not exe:
        target = Path(subprocess.run(
            ["cargo", "metadata", "--format-version", "1", "--no-deps"],
            cwd=ROOT / "rust", capture_output=True, text=True, check=True,
        ).stdout and json.loads(subprocess.run(
            ["cargo", "metadata", "--format-version", "1", "--no-deps"],
            cwd=ROOT / "rust", capture_output=True, text=True, check=True,
        ).stdout)["target_directory"])
        for candidate in (target / "release" / "parity.exe", target / "release" / "parity",
                          target / "debug" / "parity.exe", target / "debug" / "parity"):
            if candidate.exists():
                exe = str(candidate)
                break
    if not exe or not Path(exe).exists():
        print("parity binary not found; build it first:\n"
              "  cd rust && cargo build --release --bin parity", file=sys.stderr)
        return 2

    cases = build_grid()
    stdin_data = "\n".join(json.dumps(c) for c in cases) + "\n"
    proc = subprocess.run([exe], input=stdin_data, capture_output=True, text=True)
    if proc.returncode != 0:
        print(f"rust parity binary failed: {proc.stderr[:500]}", file=sys.stderr)
        return 2
    rust_lines = [l for l in proc.stdout.splitlines() if l.strip()]
    if len(rust_lines) != len(cases):
        print(f"expected {len(cases)} rust results, got {len(rust_lines)}", file=sys.stderr)
        return 2

    fields = ["fire", "reason", "shares", "notional", "edge", "cost_per_share", "fee_per_share", "kelly"]
    mismatches = []
    for case, rline in zip(cases, rust_lines):
        rust = json.loads(rline)
        py = python_decision(case)
        diff = {
            f: (py[f], rust.get(f))
            for f in fields
            if (py[f] if f in ("fire", "reason") else norm(py[f]))
            != (rust.get(f) if f in ("fire", "reason") else norm(rust.get(f)))
        }
        if diff:
            mismatches.append((case, diff))

    print(f"cases: {len(cases)}   mismatches: {len(mismatches)}")
    for case, diff in mismatches[:15]:
        print("\n  case:", json.dumps(case))
        for f, (p, r) in diff.items():
            print(f"    {f:16s} python={p!r}  rust={r!r}")
    if mismatches:
        print(f"\nFAIL: {len(mismatches)} of {len(cases)} cases differ")
        return 1
    print("PASS: Rust and Python decide identically on every case")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
