# Binance-Fed Model Taker - predict.fun BTC 15m

One-market bot for **predict.fun** BTC 15-minute up/down markets, rebuilt from
the Polymarket-anchor starter. The anchor is no longer another prediction
market: the bot subscribes to the **Binance BTC/USDT book mid** (the same
source Chainlink uses to resolve these markets) and prices each window with a
zero-drift Brownian-motion model, then sweeps stale quotes as a taker.

Reverse-engineered from a stalked wallet whose taker leg beat the market at
every price band (3,726 of 3,740 fills in Bitcoin Up or Down, ~94% in the
15-minute variant, positions held to settlement).

## Strategy

0. Both feeds are pushed over WebSocket: Binance for the mid price and
   predict.fun (`predictOrderbook/{marketId}`) for the target book, so the hot
   path never blocks on a REST poll. REST book reads remain only as a fallback.
1. Subscribe to `btcusdt@bookTicker`; mid = (best bid + best ask) / 2.
2. Track realized vol as an EWMA of 1-second log returns (sigma per sqrt-second).
3. Model probability the window closes above its open:

   ```
   p_up = Phi( ln(S_now / S_start) / (sigma * sqrt(remaining_sec)) )
   ```

4. For each side (Up book as quoted, Down book derived by inversion):

   ```
   edge = p_model - ask - fee(ask)        fee = feeRateBps/10000 * min(ask, 1-ask)
   fire when edge >= live.min_edge
   ```

5. Size fractional-Kelly on the all-in cost `c = ask + fee`:

   ```
   f* = (p - c) / (1 - c)
   notional = min(bankroll * kelly_multiplier * f*, per-order/window/day caps, ask size)
   ```

   predict.fun rejects orders under ~0.90 USD, so a qualifying edge is bumped up
   to that floor when the caps and ask depth allow, and skipped otherwise.
6. Send a **fill-or-kill MARKET buy** with a slippage bound (predict.fun only
   allows FOK on MARKET orders). Nothing rests on the book; a missed sweep dies.
7. **No exit leg** - positions ride to window settlement, matching the
   reference wallet (sell fills were <2% of its flow).

S_start is the venue's official `variantData.startPrice` as soon as it is
published; before that, the Binance mid sampled at the window boundary serves
as a provisional stand-in.

## Files

- `live.py` - the live engine + CLI (market tracking, edge evaluation, FOK
  orders, paper/live settlement PnL, JSONL logging).
- `binance_feed.py` - Binance bookTicker WebSocket thread with auto-reconnect,
  vol tracking, and 1-second sample history.
- `predict_ws.py` - predict.fun orderbook WebSocket feed
  (`predictOrderbook/{marketId}` over `wss://ws.predict.fun/ws`). Pushes a full
  book snapshot on every change; the engine reads it in place of REST polling
  (REST stays as a fallback). Resubscribes when the 15-minute window rolls.
- `model.py` - Phi model, EWMA vol estimator, Kelly fraction (pure, tested).
- `predict_account.py` - Predict Account (Kernel smart-wallet) signing bridge.
  Wraps the official `predict-sdk` to auth as the smart wallet, build/Kernel-sign
  MARKET orders, and check balance/approvals. CLI: `verify`, `order-test`.
- `bot.py` - the original starter, kept as the venue toolbox: predict.fun
  REST clients, JWT auth, EIP-712 order building/signing, market discovery,
  plus the legacy Polymarket-anchor dry-run commands.

## Quick start

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python -m pytest -q

# dry-run (default): full pipeline, logs would-be orders + paper PnL, no orders
python live.py --config config.example.yaml

# bounded dry-run session
python live.py --config config.example.yaml --duration 3600

# live: BOTH dry_run: false in the config AND --submit are required
python live.py --config config.local.yaml --submit
```

For authenticated calls, keep an ignored `.env.local`:

```text
PREDICT_API_KEY=your_api_key      # required for all mainnet reads
PREDICT_JWT=optional_jwt          # auto-refreshed on 401 when absent/expired
EOA_PRIVATE_KEY=0x...             # the Predict Account owner/Privy key; needed for --submit
```

### Predict Account (smart-wallet) setup for live trading

predict.fun holds USDT in a **Predict Account** (a ZeroDev Kernel smart wallet),
not the raw EOA. To trade it:

1. Copy `config.example.yaml` to `config.local.yaml`; set `dry_run: false`,
   `signing_model: predict_account`, and `predict_account:` to your Kernel
   address (predict.fun -> Deposit/Receive).
2. Put the account's **owner/Privy key** (exported from predict.fun -> account
   settings) in `.env.local` as `EOA_PRIVATE_KEY`. Ownership is checked on-chain
   at startup, so a wrong key errors immediately.
3. Verify before trading (read-only): ownership, USDT balance, approvals, auth.

   ```powershell
   python predict_account.py verify --config config.local.yaml
   ```

4. Place one minimum-lot (~1 USD) real order to smoke-test the path:

   ```powershell
   python predict_account.py order-test --config config.local.yaml --submit
   ```

On-chain USDT allowance / ERC-1155 approvals are set once via the predict.fun UI
at deposit time; `verify` confirms them.

## Config knobs that matter

- `live.min_edge` - the margin over fee before firing. The stalked wallet's
  profile suggests ~2% fee + margin; start wide, tighten with paper data.
- `live.kelly_multiplier`, `live.bankroll` - sizing aggression. Win/loss size
  asymmetry in the reference data pointed to Kelly-style scaling.
- `model.vol_half_life_sec` - vol reactivity. Shorter = trusts recent bursts.
- `live.max_notional_per_order/window/day` - hard exposure rails.
- `live.min_order_value` - venue floor (~0.90 USD); qualifying edges are bumped
  up to it, and skipped when caps/ask depth can't fund it.
- `live.order_slippage_bps` - MARKET taker slippage bound.
- `live.end_blackout_sec` - stop firing near resolution.
- `model.vol_min_samples` - warmup; no orders until the vol estimate is real.

## Log events (JSONL, `logs/live_YYYYMMDD.jsonl`)

- `status` heartbeat: mid, sigma, p_up, book, block_reason, exposure, PnL.
- `market_switch` / `start_price` - window tracking.
- `order_intent` (dry-run) / `order_submitted` / `order_rejected` - each with
  p_model, edge, Kelly fraction, and sizing detail.
- `settlement` - per-position win/loss and cumulative paper/live PnL, so a
  dry-run session directly measures model hit-rate vs price paid.

## Safety defaults

- `dry_run: true` by default; live needs the config flag AND `--submit`.
- Orders are MARKET + `isFillOrKill` (the only FOK type predict.fun allows) with
  a slippage bound - nothing rests, and a stale sweep just kills.
- Startup verifies on-chain that your key owns the Predict Account before trading.
- Per-order / per-window / per-day notional caps, per-outcome cooldown,
  end-of-window blackout, stale-feed and stale-book guards.
- No keys, JWTs, or addresses are committed.

## Legacy commands

The original Polymarket-anchor tooling still works (`python bot.py dry-run`,
`predictfun-snapshot`, `predictfun-auth`, `predictfun-preflight`,
`predictfun-order-draft`, `predictfun-open-orders`, `predictfun-cancel`,
`fee-check`). See git history / `STRATEGY.md` in the sibling repos for that
approach.
