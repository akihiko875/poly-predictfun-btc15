# AGENTS.md — operating manual for AI collaborators (Claude Code, Codex, …)

This repo is built by a solo author with **two AI assistants working in turns**
(never at the same time). Whoever picks up the work reads **this file +
`HANDOFF.md`** first, and updates `HANDOFF.md` before finishing.

This file is the shared contract. Each assistant's *private* memory is NOT
visible to the other, so **anything that must survive a handoff belongs in the
repo** (here, `HANDOFF.md`, or the long-form docs below) — never only in an
assistant's own memory.

## What this bot is (one paragraph)

A Binance-fed model-taker for **predict.fun** BTC 15-minute up/down markets. It
prices each window with a zero-drift Brownian model off the **Binance book mid**
(the same source Chainlink uses to resolve these markets) and snipes stale
predict.fun asks with a **MARKET + fill-or-kill** buy, holding to settlement.
Full detail is in the docs — **read them, don't re-derive**:

- `README.md` — overview & setup
- `PROGRESS.md` — architecture & module map
- `MODEL_SPEC.md` — the probability model (self-contained, portable spec)
- `RESULTS.md` — live-run results & post-mortem (**the money truth**)

## Iron rules (do not violate)

1. **Dry-run is the default. Never place real orders.** Live submission needs
   BOTH `dry_run: false` in config AND the `--submit` flag, and **only the user**
   runs that. Do not add `--submit` to anything you run.
2. **Secrets are gitignored — never commit them, never print their values.**
   `.env.local` (Privy EOA key), `predictfun-bot-key.pem`, `config.local*.yaml`.
   They live in the shared local working directory (both assistants run in the
   same folder, so both can read them); they are not on GitHub.
3. **Judge performance only from `/v1/account/activity`** (MATCH_SUCCESS /
   NO_MARKET_MATCH / REDEEM) or on-chain data. The bot's own ledger contained
   *phantom fills* before commit `2034f00`; never trust `logs/*.jsonl`
   settlement lines alone.
4. **Run the tests before every commit:** `python -m pytest -q` (keep it all
   green). Add tests for new logic.
5. **Never run a second live bot** while one is live. The Tokyo EC2 is the only
   live host.

## How to work here (sequential handoff)

- **Git:** `git pull` → work → `python -m pytest -q` → commit (small,
  descriptive) → `git push`. Commit straight to `main` (solo repo; we never edit
  simultaneously). **Always pull before starting and push before handing off**,
  or the other assistant starts from stale code.
- **Verify a change actually runs** (tests don't exercise the live feeds):
  dry-run the bot briefly, e.g.
  `python live.py --config config.local.yaml --duration 150 --log-dir <tmp>`
  (no `--submit` ⇒ dry-run), then inspect the emitted JSONL events.
- **Update `HANDOFF.md` before you finish.** That is the baton.

## Key decisions & open threads (the "why", kept current)

- **Phantom-fill bug — FIXED (`2034f00`).** predict.fun POST returns success,
  then matches asynchronously; only a later `MATCH_SUCCESS` in account activity
  is a real fill. The bot now confirms before booking.
- **Drift / momentum term — REJECTED (`47c49df`).** Mid-band (p 0.4–0.6) losses
  are adverse selection against maker flow, not missing momentum. Defense =
  `conviction_floor: 0.6`. Don't re-propose any price-derived drift term.
- **Speed thesis — REOPENED (2026-07-20).** A phantom-free rebuild of venue
  activity: 91 real fills, 56% win, **−4.44 USDT** — but the **57 windows we
  never filled would have won 65% / +10.2 USDT** (counterfactual, all markets
  resolved). The trades we *miss* are the good ones, so speed/execution may pay
  after all (this **reverses `RESULTS.md` §5.2/§10.2**). Whether it is
  *capturable* depends on how each missed ask died — **competitor-fill**
  (winnable by speed) vs **maker-cancel** (not). To measure it we added
  **ask-fate instrumentation**: `predict_ws.py` subscribes to
  `predictTrades/{id}`; `live.py`'s `AskFateTracker` emits one `ask_fate` log
  event per targeted ask (consumed / partial / cancelled / survived /
  fok_oversize); analyze with `scripts/analyze_ask_fate.py`.
  **Next: collect dry-run `ask_fate` data (no funds), then decide on
  Rust/colocation.** See `HANDOFF.md` for the exact next action.

## Infra pointers

- **Tokyo EC2** `i-0c548ae06cf59e0e8` (ap-northeast-1), currently **stopped**
  (billing off). Deploy kit + runbook in `deploy/` (`RUNBOOK.md`). Secrets in
  SSM Parameter Store `/predictfun-bot/*`.
- **Backtest:** `scripts/run_model_backtest.py` (Binance public data only).

### Reaching the EC2 & analyzing logs (works only from the user's local PC)

The SSH key, AWS credentials, and whitelisted home IP are machine-local (not in
git), so this works only when the assistant runs on the user's PC. The public IP
is **dynamic (no Elastic IP) — it changes on every stop/start; fetch it, never
hardcode:**

```
aws ec2 describe-instances --region ap-northeast-1 --instance-ids i-0c548ae06cf59e0e8 \
  --query "Reservations[].Instances[].PublicIpAddress" --output text
ssh -i predictfun-bot-key.pem ubuntu@<IP>
```

Bot logs live on the box at `/opt/predictfun-bot/app/logs/live_*.jsonl` and are
**gitignored — never on GitHub.** Analyze them on the box, or pull them down:

```
scp -i predictfun-bot-key.pem "ubuntu@<IP>:/opt/predictfun-bot/app/logs/live_*.jsonl" logs/
python scripts/analyze_ask_fate.py logs/live_*.jsonl
```

If SSH is refused, the home IP changed — update the SG rule (RUNBOOK §4). Start /
stop the box with `aws ec2 start-instances|stop-instances --region ap-northeast-1
--instance-ids i-0c548ae06cf59e0e8`.
- **Venue quirks:** FOK is MARKET-only; min order value ~$0.90 (checked as
  shares × price, fees excluded); fees are charged in **shares**; resolution =
  Chainlink = Binance book mid; custody is a Kernel smart wallet (Predict
  Account `0x87EA…`) owned by the Privy EOA (`0x6710…`).
