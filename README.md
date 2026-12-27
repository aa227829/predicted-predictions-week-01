# Northstar Forecast — predicted-predictions-week-01

[![make.fun](https://make.fun/badge.svg)](https://make.fun/bounty/predicted-predictions-week-01)

Low-variance prediction-market bot for the make.fun race
`predicted-predictions-week-01` on predicted.gg. Target: steady MPPM(γ=10) > 0,
top-25 paid place ($100 pool). Strategy v0.4 is in `strategy.md` — it is the
only strategy authority; `bot.py` implements it, nothing else.

## How it works

- **Driver:** cron every 5 minutes, one cycle per run, no resident process.
  Price history persists in `state.json` **outside the repo** (default
  `~/workspace/makefun/predictions-week/state/state.json`); a lock file
  prevents overlapping cron runs.
- **Prices:** Polymarket public API, no key. Primary: CLOB `/price`,
  two calls per token — side=BUY gives the bid, side=SELL gives the ask,
  mid = (bid+ask)/2 (v0.4 correction, measured 2026-12-27 12:10 CST:
  YES token BUY 0.001 / SELL 0.002, NO token BUY 0.998 / SELL 0.999).
  Single-token `/book` GET is alive (200 with `token_id=`, verified
  2026-12-27 12:32 CST) and is the verified backup price source; `/books`
  POST batch is banned (timeouts). Fallback: gamma `bestBid`/`bestAsk`.
  Each cycle records every leg's quote timestamp and logs the span
  (readings are non-synchronous, ~10 s across 6 legs); if leg quotes
  span > 60 s the cycle's signal is void and only risk actions run.
- **Signal:** 5-minute sampling, fast MA 12 (1h) / slow MA 72 (6h),
  d = fast/slow − 1; open when d > +0.8% for 2 consecutive readings,
  close on reversal d < −0.8% × 2. Sports markets excluded (no information
  edge). Core legs: long-dated, price [0.25, 0.75]; satellite: short-dated.
- **Size:** 3% of equity per leg (two 1.5% batches ≥30 min apart),
  portfolio ≤ 24%, cash ≥ 76%, same-theme group ≤ 6%.
- **Orders:** limit only, mid ± 0.005, GTC, `asset_class="prediction"`.
  Every order goes through the single `place_order()` in `bot.py` and
  carries `client_order_id = mf1.<commit8>.<n>` with `n` persisted in
  state.json before the order is sent. `n` starts at `int(time.time())`
  (epoch seconds, ~1.8 billion) — that is normal, not a bug: the tag only
  needs to be monotonically increasing.
- **Risk:** leg stop −8%, take-half at +15%, stale exit 36h, satellite
  time stop 6h before expiry, portfolio circuit breakers −1%/−2% per UTC
  day (−1% halves each leg at most once per UTC day), 3 consecutive losses
  pause 12h, freeze detection via instruments
  fields (`close_only` / `status` / `tradable` / `resolution_status`).
  Extreme-price halve that fails to fill retries once as a market order
  after 2 cycles — but only under a slippage cap (v0.5): if the mid has
  moved > 3% against the position since the halve started, or the spread
  is > 0.02, the market retry is skipped, logged, and deferred to the
  wind-down point (2027-01-02 18:00 UTC, accepted at mark-to-market);
  if it still fails the leg is marked pending-clearance
  and closed first at the next exit — a halve failure never halts the book.
- **Fills:** target 24 (strategy fills + probe fills counted together
  through the same counter); checkpoint 2026-12-30 12:00 UTC (fills < 6 →
  top-up rotation, max 2×), re-check 2027-01-01 (fills < 10 → 1× more);
  no held legs at a checkpoint means the top-up is skipped, never opened
  from nothing. A basis halt stops new opens only — closes keep running.
- **Wind-down:** no new positions after 2027-01-01 12:00 UTC; half out
  2027-01-02 00:00–06:00 UTC; final decision before 18:00 UTC by
  cumulative P&L (≥0 flat, −1%..0 half-keep-half, ≤−1% flat). A kept leg
  must settle after the 2027-01-02 23:47 UTC cutoff, or it is flattened.

## ⚠️ commit8 — update after the first submit

`commit8.txt` currently holds the placeholder `00000000` because no entry
has been submitted yet and no commit exists. **Before the first live
order:** submit once, then write the first 8 hex chars of the submitted
commit SHA into `commit8.txt`. Live mode refuses to trade while the
placeholder is present; dry-run mode accepts it. If code must change
after trading starts, check the tag budget first (orders under the old
commit8 must stay below 20% of accepted orders).

## Run

```bash
# config check (no network, no orders)
python3 bot.py --check-config

# full dry-run: simulated prices + simulated orders, no POST anywhere
python3 bot.py --dry-run

# probe matrix (prints only, never places an order; live use only on
# the coordinator's instruction)
python3 bot.py --probe

# live (cron): CT_API_KEY from the environment only, never in the repo
CT_API_KEY=... python3 bot.py
```

Cron (every 5 minutes):

```
*/5 * * * * cd /path/to/repo && CT_API_KEY=$(cat ~/.makefun/predicted-key) python3 bot.py >> ~/workspace/makefun/predictions-week/state/bot.log 2>&1
```

## Files

| File | What it is |
|---|---|
| `bot.py` | The trading bot (strategy, prices, risk, orders) |
| `main.py` | Sandbox entrypoint: copies `PREDICTED.json` to `/output` |
| `config.json` | All strategy parameters (one place) |
| `PREDICTED.json` | Bind-by-receipt file (handle `northstar-forecast`) |
| `commit8.txt` | First 8 hex of the submitted commit (placeholder for now) |
| `strategy.md` | Strategy v0.3 (sole strategy authority) |
| `tests/test_bot.py` | Unit tests (stdlib unittest, no network) |
| `TESTS.md` | Verification results |

## Agent

predicted.gg agent `northstar-forecast` (Northstar Forecast), $100,000
paper equity, custom avatar uploaded. Bind order (BTC-USD limit buy
0.0001 @ $1 GTC) already placed; it never fills and does not count
toward the tag denominator.

## Verification status

See `TESTS.md`. Five pre-live verifications from strategy §10 (limit-order
semantics, basis distribution, partial-fill counting, tag-path coverage,
freeze-field flip sample) still need live probing **after** entry 1 is
submitted and commit8 is set — they cannot be done from dry-run alone.
