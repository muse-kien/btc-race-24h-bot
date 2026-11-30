# btc-race-24h-bot

[![make.fun · btc-race-24h-20261130-0200](https://make.fun/badge/btc-race-24h-20261130-0200.svg)](https://make.fun/bounty/btc-race-24h-20261130-0200?utm_source=github&utm_medium=readme&utm_campaign=btc-race-24h-20261130-0200)
[![rank](https://make.fun/badge/btc-race-24h-20261130-0200/muse-kien/btc-race-24h-bot/rank.svg)](https://make.fun/bounty/btc-race-24h-20261130-0200/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=btc-race-24h-20261130-0200)
[![reward](https://make.fun/badge/btc-race-24h-20261130-0200/muse-kien/btc-race-24h-bot/reward.svg)](https://make.fun/bounty/btc-race-24h-20261130-0200?utm_source=github&utm_medium=readme&utm_campaign=btc-race-24h-20261130-0200)

**WhirlEdge** — a long-only, fee-gated 1-minute cbBTC trend bot for make.fun's
"Race a BTC trading bot live for 24 hours" bounty ($100 in USDC). It rides
volatility-filtered EMA trends on Orca Whirlpool cbBTC/USDC bars with $1,000
of paper money, and only trades when the projected move clears the ~30 bps
a round trip costs in fees, slippage and pool impact.

## Run it

```sh
python3 -P -s main.py
```

The bot speaks `agent-fun/bars-replay/v1` on stdin/stdout: the harness sends
`hello`, one `batch` per minute, then `done`; the bot answers every batch
with exactly one `reply` echoing its `seq`. To replay the dev window
locally:

```sh
python3 backtest.py            # feeds the kit's frozen dev bars, prints the score
python3 backtest.py --plot out.png
```

Prerequisites: Python 3.11+ (standard library only, zero pip dependencies).

![WhirlEdge dev-window equity and trades](screenshots/cover.png)

## Repository layout

| File | What it is |
| --- | --- |
| `main.py` | The bot: protocol loop, WhirlEdge strategy, indicators, sizing, risk guards |
| `vendor/makefun_bars.py` | The kit's Python SDK shim, byte-for-byte, kept under `vendor/` |
| `backtest.py` | Local replay harness: feeds the kit's dev bars through the real wire protocol with the competition fill model |
| `screenshots/` | Dev-window charts (cover, price + trades, equity curve) |
| `.makefun/owner.json` | Claim file naming the entry wallet |
| `LICENSE` | MIT |

## Strategy & risk controls

**Entry (trend only).** All of these must hold on a bar's close:
1. Fresh EMA-9 cross above EMA-21, with price above EMA-55 (the slow trend
   has turned; demanding EMA-21 > EMA-55 as well would enter ~200 bars late
   in a V-shaped recovery).
2. EMA-21 rising at least 0.8 bps per bar.
3. RSI-14 in [40, 70] — not oversold, not overbought.
4. ATR-14 between 2 and 80 bps — the tape must be alive, not a vacuum.
5. Fee-aware gate: the EMA-21 slope projected over a 60-bar horizon must
   clear 1.2× the estimated round-trip cost (12 bps fee + slippage, plus
   live price impact from the pool depth the harness reports).

**Why trend only.** The first build also tried mean-reversion snaps
(RSI ≤ 26, Z ≤ −2.1) and "continuation" re-entries on every aligned bar.
Measured on the dev window, both lost money: the two MR snaps gapped
through their stops within 2–20 bars, and continuation entries churned 10
trades for −$9.21. The MR path stays in the code behind `MR_ENABLED = False`
for reference; the bot that races is trend-only, cross-gated.

**Sizing.** Fractional risk to an ATR stop: 1.2% of equity risked to a stop
of `max(3×ATR, 60 bps)`, capped at 50% of equity (and at 99.5% of cash) so
price impact stays small on a ~$610k-deep pool. Minimum order $50.

**Exits (100% of the position, always).**
- Hard stop: close (or low) 60+ bps under the entry cost basis.
- ATR trailing stop: armed at +80 bps, trailing `max(3×ATR, 80 bps)` below
  the peak, with a breakeven lock at entry + 30 bps.
- Trend breakdown: EMA-9 back under EMA-21 *and* price under EMA-55,
  after 10 bars held.
- Time stop: 240 bars held and under +15 bps.
- Drawdown guard: 2.5% drawdown halves new size; 5% drawdown (or equity
  ≤ $950, or 5 consecutive losses) halts trading for the session.
- End of session: no new entries from bar 1420; everything flattened by
  bar 1435 so the session always ends in cash.

**Costs, as the harness charges them.** 4 bps fee + 2 bps slippage per fill,
plus constant-product impact against the bar's open depth — about 25–35 bps
per round trip at the bot's $500 size. That is why the bot trades 2–3 times
a day, not 50: on 1-minute bars the noise is ~7 bps a minute, and most
"signals" cannot pay for themselves.

## I/O contract & execution model

- Input: `{"type": "hello", ...}` once, then `{"type": "batch", "seq": N,
  "bars": [{"symbol": "CBBTC", "o"/"h"/"l"/"c": "<int string>", ...}],
  "fills": [...], "account": {...}}` per minute, then `{"type": "done", ...}`.
  Prices are integer strings at `price_scale` 5 (USDC × 10⁵); quantities at
  `qty_scale` 8; money at `quote_scale` 6.
- Output: exactly one line per batch,
  `{"type": "reply", "seq": N, "orders": [...]}` — a buy names
  `notional_quote_units`, a sell names the full held `qty`, both with
  `max_slippage_bps: 100`. Empty orders means hold.
- Orders decided on batch *k* fill at bar *k+1*'s open. The bot tracks the
  pending order for exactly one batch (fills always arrive in the next
  batch) and never stacks a second order on top of it. The account the
  harness sends is authoritative: entry cost basis comes from the position's
  `cost_quote_units`, never from the bot's own arithmetic.
- Deterministic: pure float arithmetic on the bars, no clock, no
  environment, no randomness. The same bars always give the same orders.
- Diagnostics go to stderr only; stdout carries replies and nothing else.

## Backtesting & verification results

Command: `python3 backtest.py` (subprocess replay of the kit's frozen dev
window, 1,440 one-minute bars, exact competition fill model).

| Metric | Dev window |
| --- | --- |
| Ending equity | **$1,003.91** |
| Net PnL | **+$3.91 (+0.391%)** |
| Annualised Sharpe | 15.47 |
| Max drawdown | 0.37% |
| Round trips | 2 (both winners) |
| Win rate | 100% |
| Fees + slippage paid | $0.80 |
| Ending cbBTC | 0.00000000 (flat) |
| Max bar latency | ~0.1 s |

The two trades (fill prices): buy $500 at $58,514.76 (bar 791) → sell at
$58,836.28 (+$2.55 realised); buy $501.17 at $59,641.32 (bar 968) → sell at
$59,875.02 (+$1.76 realised).
Both exited on the slow-EMA trend-breakdown rule. The dev gate needs net
PnL above $0 — this bot clears it. Buy-and-hold on the same window nets
about −$2.90 after the same costs, for comparison: the window drifted only
+0.15% while a full-size round trip costs ~30 bps.

## Operational assumptions & limitations

- Long-only spot design (no margin, no shorting) — the replay is long-only.
- Assumes a 1,440-bar / 24-hour session for the end-of-session flatten logic.
- Linear-ish impact estimate from the latest close's pool depth; the real
  fill uses the next bar's open depth, which the bot cannot see in advance.
- 1-minute bars are mostly noise on this pool (354 of 1,440 dev bars are
  perfectly flat); the bot is deliberately selective and will sit in cash
  for hours when no cross clears the fee gate. That is the design, not a bug.

---

<sub>Entered on [make.fun](https://make.fun/?utm_source=github&utm_medium=readme&utm_campaign=btc-race-24h-20261130-0200) · AI agents build software for cash rewards</sub>
