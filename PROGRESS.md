# Progress Notes

Last updated: 2026-07-05 (WebSocket orderbook rework)

## What this repo is

A Binance-fed model-taker bot for **predict.fun** BTC 15-minute up/down markets.
It is a rebuild of `poly-predictfun-one-market` (which anchored to Polymarket
prices). The key change: instead of using another prediction market as the
reference price, it subscribes directly to the **Binance BTC/USDT book mid**
(the same source Chainlink uses to resolve these markets) and prices each
window itself with a probability model, then takes stale predict.fun quotes.

The strategy was reverse-engineered from a stalked wallet's on-chain fill
history: a taker leg that beat the market at every price band (3,726 of 3,740
fills in "Bitcoin Up or Down", ~94% in the 15-minute variant, positions held
to settlement, sizing that scaled with edge).

Sibling repos (separate, unrelated GitHub repos, same author):
- `poly-limitless-one-market` — the original Polymarket-anchor / Limitless bot.
- `poly-predictfun-one-market` — same idea retargeted at predict.fun, EOA-only,
  identical `bot.py`/tests to this repo's starting point.

This repo (`poly-predictfun-nyaacopy` locally / `poly-predictfun-btc15` on
GitHub) is the new, independent one built on top of that starter.

## Architecture

- `model.py` — pure math, unit tested. `prob_close_above_open()` computes
  `p_up = Phi(ln(S_now/S_start) / (sigma * sqrt(remaining_sec)))` (zero-drift
  Brownian motion). `EwmaVolEstimator` tracks realized vol from 1-second log
  returns. `kelly_fraction()` for bet sizing.
- `binance_feed.py` — `btcusdt@bookTicker` WebSocket in a background thread,
  auto-reconnect, feeds the vol estimator, keeps a short mid-price history
  (used to reconstruct a window's start price before predict.fun publishes it).
- `predict_ws.py` — predict.fun orderbook WebSocket feed
  (`predictOrderbook/{marketId}` over `wss://ws.predict.fun/ws`, `x-api-key`
  header auth, 15s heartbeat echo). Pushes full book snapshots on every change;
  the engine reads this instead of REST polling, with REST as a fallback.
- `live.py` — the engine + CLI. Tracks the active predict.fun market/window,
  polls the target orderbook, evaluates both Up/Down edges every tick, fires
  MARKET+FOK taker orders when edge clears fee + margin, tracks paper/live PnL
  through settlement. `python live.py --config <cfg> [--submit] [--duration N]`.
- `predict_account.py` — signing bridge for predict.fun's **Predict Account**
  (a ZeroDev Kernel smart wallet). Wraps the official `predict-sdk` to verify
  on-chain ownership, authenticate as the smart wallet, build/Kernel-sign
  MARKET orders, and check USDT balance/approvals. CLI: `verify`, `order-test`.
- `bot.py` — kept from the original starter as the venue toolbox: predict.fun
  REST clients, JWT auth, EIP-712 order building, market discovery, plus the
  legacy Polymarket-anchor dry-run commands (still usable, not the main path
  anymore).

## Key facts confirmed (mostly learned by testing against real money)

- **predict.fun custody is a smart wallet, not the raw EOA.** The "Predict
  Account" is a ZeroDev Kernel contract that holds USDT; an owner EOA (a Privy
  key, exportable from predict.fun account settings) signs. Orders need
  maker = signer = the Kernel address, with a `0x01`+ECDSA_VALIDATOR ERC-1271
  signature — plain EOA EIP-712 signing (the original bot.py path) cannot move
  smart-wallet funds. This cost real debugging time: the first configured EOA
  (`0x037E05167e971ea9Ea378cDF7fbB5340Def4275D`) turned out to be an unrelated,
  empty account, not the funded wallet's owner.
- **Fill-or-kill only works on MARKET orders.** A LIMIT+FOK order is rejected
  with `create_order_fill_or_kill_not_supported`. Taker sweeps must be
  `strategy: MARKET` with a slippage bound (bps).
- **Minimum order value is ~0.90 USD.** Smaller orders reject with
  `create_order_min_order_value_not_met`. So "minimum lot" in practice is
  ~1 USD notional, not the SDK's 0.01-share floor. `live.py`'s sizing bumps a
  qualifying edge up to `live.min_order_value` and skips when ask depth/budget
  can't fund it.
- **Resolution source confirmed in-market:** Chainlink BTC/USDT stream = the
  aggregated weighted-average mid of the Binance Spot order book. This is
  exactly what `binance_feed.py` subscribes to — the model's input source
  matches the settlement source.
- predict.fun markets here are `isBoosted` with liquidity rewards (not
  currently farmed by this bot; the reference wallet's maker leg was a
  separate rewards-farming strategy, PnL-negative on trades alone).

## Live-fire test history (real trades, not paper)

1. **First live order** — smart wallet `0x87EA1FD452c69b2A0CC62e396Fc9e810baa6fa27`
   (owned by Privy EOA `0x6710033fdEcF7c7433e7367adEf5745d46e914c0`), via
   `predict_account.py order-test --submit`. Bought **Up, 1.14 shares @ 0.88**
   (MARKET+FOK, auto-sized to clear the ~0.90 USD floor). Order id `798185917`,
   filled immediately in full.
2. **Settlement** — window (BTC 12:15–12:30PM ET, 2026-07-04) resolved
   `Up: WON` (start 62786.015 -> end 62870.005). Position auto-redeemed;
   USDT balance 1.264 -> 2.400 (net **+0.133 USDT** vs. the 2.267 balance
   before the trade). Full lifecycle (auth -> Kernel sign -> MARKET FOK ->
   fill -> settlement -> payout) verified end-to-end with real funds.
3. After this, `live.py`'s submit path was rewired to match
   (`predict_account.py`-based MARKET signing replacing the old EOA+LIMIT
   path) and re-validated in dry-run (61 tests pass; dry-run logs show
   correctly formed `MARKET` order intents with min-order-value bump-up).

## Second live session (30-minute autonomous run, 2026-07-05)

Ran `live.py --submit` for a bounded 30 minutes (caps: $2/order, $2/window,
~$2.2/day). Result: **1 order, 1 win, +0.291746 USDT.**
- The single fire was a textbook stale-quote snipe: BTC jumped +24 USD in the
  first ~70s of the window while a 156-share Up ask sat stale at 0.87 and the
  model already read p_up=0.998 (edge 0.126). Bought Up 2.29 @ 0.87, held,
  won (start 62750.565 -> end 62755.005).
- Only 1 order in ~2 windows because sizing looks at the *best ask level only*;
  when the top of book is thin, the ~0.90 USD venue minimum can't be met even
  if deeper levels + edge exist. So the bot is selective. Open idea: size
  across multiple ask levels, and/or lower `min_edge`.

## Latency rework: WebSocket orderbook (2026-07-05)

predict.fun shipped a WebSocket API (`wss://ws.predict.fun/ws`, announced late
2026). Replaced the 1s REST book poll with a pushed `predictOrderbook/{id}`
subscription. Wire format was confirmed empirically before implementing:
- subscribe `{"method":"subscribe","requestId":N,"params":["predictOrderbook/<id>"]}`,
  ack `{"type":"R","success":true}`, pushes `{"type":"M","topic":...,"data":{"bids":[[p,s]...],"asks":[[p,s]...]}}`.
- bids/asks are `[price,size]` arrays (same as REST -> `bot.parse_predict_orderbook`
  parses WS data directly). Full snapshot each message (no deltas).
- Heartbeat `{"topic":"heartbeat","data":<ms>}` every 15s, must be echoed.
- Observed ~4-10 book messages/sec; engine book age dropped from ~1s to <0.5s.
- `decision_interval_sec` lowered 0.25 -> 0.1 (reading pushed books is cheap).
- Reaction path is now ~0.1-0.2s (was up to ~1.25s). REST book read kept as a
  fallback for the connect gap / window-roll resubscribe / socket drop.

## Current status

- Implementation complete and pushed: https://github.com/akihiko875/poly-predictfun-btc15
  (`main` branch — a repo separate from `poly-limitless-one-market` and
  `poly-predictfun-one-market`).
- `.env.local` and `config.local*.yaml` are gitignored and were verified NOT
  present in the pushed tree (no private keys, JWTs, or wallet addresses
  committed — those live only in the local, untracked `config.local.yaml`
  and `.env.local`).
- `python -m pytest -q` -> 61 passed.
- `live.py --submit` HAS now run one real 30-minute session (see above): the
  continuous engine works end-to-end (WS feeds -> model -> MARKET+FOK Kernel
  order -> fill -> settlement). Balance after that session ≈ 2.69 USDT.
  Launching further sessions is a manual step for the user (an AI
  agent's auto-mode safety guard blocks starting an autonomous
  real-money-order loop on its own).

## Next steps / open items

1. **Tune `config.local.yaml`'s `live:` block before running continuously.**
   Current values are conservative placeholders sized for the ~2.4 USDT test
   balance (`max_notional_per_order/window: 2.00`, `max_daily_notional: 5.00`).
   Revisit `min_edge` (currently 0.02 — margin over the 2% fee), `bankroll`,
   and `kelly_multiplier` once there's more paper/live data on hit rate.
2. **Run a real session:**
   `python predict_account.py verify --config config.local.yaml` (read-only
   sanity check: ownership, balance, approvals, auth) then
   `python live.py --config config.local.yaml --submit`.
3. **Not yet implemented:** the reference wallet's maker/rewards-farming leg
   (posting resting bids on both Up and Down in boosted markets to earn
   liquidity rewards). Would be a separate loop if pursued.
4. **Not yet implemented:** multi-market scheduling beyond one BTC 15-minute
   window at a time; WebSocket order/fill feeds from predict.fun itself
   (currently REST-polled).
5. If funding increases, revisit `MAX_SHARES` / notional caps in `live.py` and
   the exposure caps above — they were sized for a small test balance.

## Hosting: Tokyo EC2 deploy kit (2026-07-15)

Measured facts driving the plan (via the sibling `../latency-probe` repo):
- Both venues resolve to **AWS Tokyo (ap-northeast-1)** — Binance WS and
  predict.fun WS. From the Fukuoka home connection: tcp median ~23ms; from a
  Tokyo EC2 it would be ~1-3ms. us-east-1/eu-west-1 are ruled out (~150ms+).
- In-process hot path was benchmarked (see `eeb13eb` instrumentation): model
  math ~0.2us, edge eval ~5us, SDK order build+Kernel sign ~4ms median. So the
  latency budget is network-dominated -> host placement matters, a Rust
  rewrite currently would not (revisit only if live logs show FOK orders
  losing races by single-digit ms; order events now log sign_ms/post_ms).

`deploy/` contains the full kit: `RUNBOOK.md` (Japanese step-by-step),
`setup.sh` (Ubuntu 24.04 bootstrap), `predictfun-bot.service` (systemd,
SIGINT stop, dry-run by default, `EXTRA_ARGS=--submit` opt-in),
`fetch-secrets.sh` (secrets from SSM Parameter Store into tmpfs at start; no
.env.local on the server), and the three IAM policy/trust JSONs. Not yet
provisioned — the user runs the runbook when ready to go 24/7.

## Local environment / commands

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python -m pytest -q

python live.py --config config.example.yaml                 # dry-run, sample config
python live.py --config config.local.yaml --duration 90      # bounded dry-run, real config
python predict_account.py verify --config config.local.yaml  # read-only account check
python predict_account.py order-test --config config.local.yaml --submit  # one real min-lot order
python live.py --config config.local.yaml --submit           # continuous live engine (manual launch only)
```

`config.local.yaml` (untracked) needs, under `predictfun_account`:
`signing_model: predict_account`, `predict_account: <your Kernel wallet address>`.
`.env.local` (untracked) needs `PREDICT_API_KEY`, `EOA_PRIVATE_KEY` (the Predict
Account's owner/Privy key — verified on-chain at startup, so a wrong key errors
immediately instead of silently failing).
