# HANDOFF.md — the baton

Whoever finishes a work session updates this; whoever starts reads it first
(with `AGENTS.md`). Keep it **short and current** — this is *state*, not history.
History lives in `git log` and `RESULTS.md`.

---

## Current state — updated 2026-07-21 (by Claude)

- **Tests:** `python -m pytest -q` → **75 passing**.
- **Tokyo EC2: STOPPED** (billing off). It was briefly started 2026-07-21 to
  confirm reachability, then stopped again. Starting it assigns a **new** public
  IP (dynamic — fetch it, see `AGENTS.md` → Reaching the EC2).
- **⚠ The code ON the EC2 is stale** — it predates the ask-fate instrumentation
  (`eae2b00`). Redeploy latest `main` (RUNBOOK §6) before it can log `ask_fate`.
- **No live trading** (dry-run only; `--submit` is the user's call).
- **Strategy standing:** the *speed thesis is reopened* (see `AGENTS.md` → Key
  decisions). Instrumentation exists but **no `ask_fate` data collected yet** —
  that is the gating unknown.

## Handoff note (2026-07-21)

The user has assigned the **next action below to Codex** (both assistants run
locally in VS Code on the same PC, so Codex has full EC2 access). Whoever picks
it up: `start-instances` first (box is stopped), then deploy latest `main`.

## Next action (do this next)

Collect `ask_fate` data to size how much of the missed-trade edge speed can win:

1. Start the Tokyo EC2 and deploy the latest `main` (see `deploy/RUNBOOK.md`).
2. Run `live.py` in **dry-run** (NO `--submit`) for a few days so it logs
   `ask_fate` events. **No funds at risk.**
3. Run `python scripts/analyze_ask_fate.py logs/live_*.jsonl` and read the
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
