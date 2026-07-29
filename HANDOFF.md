# HANDOFF.md — the baton

Whoever finishes a work session updates this; whoever starts reads it first
(with `AGENTS.md`). Keep it **short and current** — this is *state*, not history.
History lives in `git log` and `RESULTS.md`.

---

## Current state — updated 2026-07-30 (by Claude)

- **Rust port landed** (`4a111fb`): `rust/` implements feeds → model → decision
  → JSONL, reads the *same* `config.local.yaml`, **dry-run only** (`--submit`
  errors out; Kernel/ERC-1271 signing stays in Python). Verified by a
  6,942-case differential test vs the Python decision core —
  `python scripts/check_rust_parity.py` → **0 mismatches**. Re-run it after any
  `decision.rs` change. 44 Rust tests + 75 Python tests pass.
  Windows build quirks (non-ASCII repo path, MinGW) are in `rust/README.md`.
- **Ask-fate gate: ANSWERED (n=847).** `consumed 37.2%` (speed-winnable),
  `cancelled 53.2%` (mirage — maker pulled), `survived 9.4%`, `fok_oversize 0%`.
  Competitor first-trade p50 **276 ms** vs our decision loop ~0.1 ms and POST
  ~70–110 ms; survival at 80/120 ms act-latency is 87%/77%. Big-edge asks
  (≥0.10) are 48% consumed / 51% cancelled / 1.4% survived — the juicy ones are
  all races or mirages. **Read:** the RESULTS.md counterfactual (+10.2 USDT of
  missed edge) is roughly half mirage, and our latency is not the binding
  constraint — the venue's own POST + async matching is. Rust does not change
  that arithmetic; it was built because the user asked for it.
- **EC2 was left RUNNING** with the Python dry-run collecting `ask_fate`
  (`13.231.129.215` at time of writing; IP is dynamic). Nothing live.

## Previous state — 2026-07-21 (by Codex)

- **Tests:** `python -m pytest -q` → **75 passing locally and on EC2**.
- **Tokyo EC2: RUNNING**, application commit `e30f2a7` deployed. `predictfun-bot`
  is active in **dry-run** (`EXTRA_ARGS=`; no `--submit`). The old server value
  was `EXTRA_ARGS=--submit`, but it was cleared before the service was started.
- **No live trading.** Leave this dry-run running for a few days to collect the
  gating sample; the EC2 incurs normal t3.micro/EBS charges while running.
- **Strategy standing:** the *speed thesis is reopened* (see `AGENTS.md` → Key
  decisions). Ask-fate instrumentation is now confirmed live. The first probe
  was `consumed` (`first_trade_ms=664.0`, `gone_ms=1363.7`, edge `0.296401`,
  not oversized), but **n=1 is not evidence**; the fate mix remains unknown.

## Handoff note (2026-07-21)

Codex started the stopped box, redeployed latest `main`, ran the full tests on
the box, started the service safely in dry-run, and verified healthy feeds:
`book_source=ws`, `book_ws_connected=true`, `vol_ready=true`, feed age below one
second, and decision-loop p50 around 0.06–0.09 ms. The analyzer also completed
successfully on the first event.

## Next action (do this next)

The ask-fate gate is answered, so pick a direction rather than collecting more:

1. **Decide whether to keep paying for the EC2.** It is running a dry-run that
   has already produced its verdict (847 probes). Stop the instance unless a
   new experiment needs it: `aws ec2 stop-instances --region ap-northeast-1
   --instance-ids i-0c548ae06cf59e0e8`.
2. **If Rust is to run for real**, the missing piece is the order path: port
   Kernel/ERC-1271 signing (alloy/ethers-rs) and the async fill confirmation
   (`MATCH_SUCCESS` / `NO_MARKET_MATCH` in `/v1/account/activity`), then
   validate against a single minimum-lot order before anything larger. Until
   then the Rust binary cannot trade and the Python bot remains the live path.
3. **If the strategy is to be revived**, note that the edge question is still
   open and unfavourable: RESULTS.md records −6.5 USDT over the live run with
   no proven edge, and the fate mix says half the "missed" edge never existed.
   Something other than latency has to change.

## Watch-outs

- `config.local.yaml`, `.env.local`, `predictfun-bot-key.pem` are gitignored —
  present in the shared local working dir, **not** on GitHub. Never commit them.
- Do **not** run `--submit`. Real orders are the user's call only.
- `ask_fate` events only appear once the model actually fires (edge ≥ 0.04),
  which is intermittent — expect to run a while before the sample is meaningful.

## Open questions for the user

- (none right now)
