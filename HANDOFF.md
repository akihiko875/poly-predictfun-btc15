# HANDOFF.md — the baton

Whoever finishes a work session updates this; whoever starts reads it first
(with `AGENTS.md`). Keep it **short and current** — this is *state*, not history.
History lives in `git log` and `RESULTS.md`.

---

## Current state — updated 2026-07-21 (by Codex)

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

Finish collecting `ask_fate` data and size how much of the missed-trade edge
speed can win:

1. Leave the current dry-run service running for about three days (target at
   least 100 probes if signals are frequent enough).
2. Check `systemctl is-active predictfun-bot` and confirm new `ask_fate` rows
   continue to appear in `/opt/predictfun-bot/app/logs/live_*.jsonl`.
3. Run `python scripts/analyze_ask_fate.py logs/live_*.jsonl` on EC2, or pull
   the logs locally as described in `AGENTS.md`, and read the
   consumed-vs-cancelled split + survival curve.
4. **Decision gate:** high `consumed` + fast competitor times ⇒ Rust/colocation
   is worth it; high `cancelled` ⇒ the missed edge is a mirage; high `survived`
   ⇒ fix wake/act latency; high `fok_oversize` ⇒ fix order sizing, not speed.

## Watch-outs

- `config.local.yaml`, `.env.local`, `predictfun-bot-key.pem` are gitignored —
  present in the shared local working dir, **not** on GitHub. Never commit them.
- Do **not** run `--submit`. Real orders are the user's call only.
- `ask_fate` events only appear once the model actually fires (edge ≥ 0.04),
  which is intermittent — expect to run a while before the sample is meaningful.

## Open questions for the user

- (none right now)
