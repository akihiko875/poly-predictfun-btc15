# rust/ — Rust port of the model-taker engine

Rust implementation of the hot path: Binance + predict.fun WebSocket feeds →
probability model → taker decision → JSONL logging. Same config file, same log
event shapes, same decisions as the Python bot.

## Scope: dry-run only, by construction

**There is no order-submission path in this binary.** `--submit` exits with an
error. Live orders stay on the Python side because the Predict Account is a
ZeroDev Kernel smart wallet whose orders need ERC-1271 (`0x01` +
ECDSA_VALIDATOR) signatures — that path was expensive to get right with real
money (see `PROGRESS.md`), and re-deriving it in Rust is a separate job that
needs its own on-chain validation before it can be trusted.

That is not a limitation for the reason this port exists: comparing engine
latency and decision behaviour against Python needs identical *decisions*, not
duplicated signing.

## Verified equivalence

`scripts/check_rust_parity.py` drives a 6,942-case grid — dense around the
boundaries that have actually bitten us (the venue's `shares x price` minimum,
the conviction floor, exposure caps, the 0.01 share grid, degenerate asks) —
through **both** engines and diffs every field (`fire`, `reason`, `shares`,
`notional`, `edge`, `cost_per_share`, `fee_per_share`, `kelly`).

```
cases: 6942   mismatches: 0
PASS: Rust and Python decide identically on every case
```

Re-run it after **any** change to `decision.rs`:

```bash
cd rust && cargo build --release --bin parity --no-default-features
cd .. && python scripts/check_rust_parity.py
```

## Layout

| file | role |
|---|---|
| `src/model.rs` | `prob_close_above_open`, `EwmaVolEstimator`, Kelly (port of `model.py`) |
| `src/decision.rs` | `evaluate_taker_side` — all money math in `Decimal` (port of `live.py`) |
| `src/feeds.rs` | Binance `bookTicker` + predict.fun `predictOrderbook` WebSockets |
| `src/venue.rs` | REST market discovery, window/slug parsing, ET↔UTC, asset matching |
| `src/config.rs` | reads the **same** `config.local.yaml` the Python bot uses |
| `src/main.rs` | event-driven engine + JSONL logs |
| `src/bin/parity.rs` | stdin/stdout decision harness for the differential test |

## Build & run

```bash
cargo test                     # 44 unit tests
cargo build --release
./target/release/predictfun-bot --config config.local.yaml --duration 300 --log-dir /tmp/rustlog
```

Run it from the **repo root** (it reads `.env.local` for `PREDICT_API_KEY`).

The pricing core builds with no I/O dependencies, which is useful on a machine
without a full C toolchain:

```bash
cargo test --no-default-features        # model + decision + venue parsing only
```

### Windows dev quirks

Two things bite on this repo's Windows checkout; neither affects Linux/EC2:

1. **The repo path contains non-ASCII characters**, and the MinGW linker cannot
   resolve object paths through it. Point the build output at an ASCII path:
   ```bash
   export CARGO_TARGET_DIR=/c/rust-target/predictfun-bot
   ```
2. **The GNU toolchain needs MinGW** (`dlltool`, `gcc`) for `windows-sys`:
   ```bash
   winget install --id BrechtSanders.WinLibs.POSIX.UCRT
   export PATH="$LOCALAPPDATA/Microsoft/WinGet/Packages/BrechtSanders.WinLibs.POSIX.UCRT_Microsoft.Winget.Source_8wekyb3d8bbwe/mingw64/bin:$PATH"
   ```

## Measured hot-path latency

From a local dry-run against live feeds, decision-loop time per tick:

| engine | p50 | p95 |
|---|---|---|
| Python | ~0.06–0.10 ms | ~0.15 ms |
| **Rust** | **~0.001–0.018 ms** | **~0.03 ms** |

Useful context before drawing conclusions: the measured end-to-end order path is
dominated by the venue, not by us — SDK signing ~8 ms and the venue's POST
round-trip ~70–110 ms, plus an asynchronous matching queue behind that. Shaving
the decision loop is real but small against those terms. See `RESULTS.md` §5.2
and the ask-fate analysis for what actually decides fills.
