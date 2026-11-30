"""WhirlEdge — a long-only, fee-gated 1-minute cbBTC regime-switching bot.

Speaks agent-fun/bars-replay/v1 through the kit's Python shim (vendored
byte-for-byte under vendor/makefun_bars.py). One asset (CBBTC), $1,000 paper
USDC, fills at the next bar's open with 4 bps fee + 2 bps slippage + pool
price impact, so a round trip costs roughly 25-35 bps: every entry must
earn its way past that before it is taken.

Strategy, in one paragraph: ride volatility-filtered EMA trends
(EMA 9/21/55 alignment + fresh cross or pullback reclaim + positive
21-EMA slope + RSI in [48, 68]) and catch oversold mean-reversion snaps
(RSI <= 26 and Z-score <= -2.1 with a reversal candle, vetoed in a
structural dump). Entries are sized by fractional risk to an ATR stop,
capped at 50% of equity (40% for mean reversion) to keep price impact
small on a thin pool. Exits are an ATR trailing stop with a breakeven
lock, a hard initial stop, a trend-breakdown exit, and a time stop.
A 2.5% drawdown halves size; a 5% drawdown halts trading for the rest
of the session. No new entries after bar 1420; everything is flattened
by bar 1435 so the session always ends in cash.

Deterministic: pure float arithmetic on the bars, no clock, no
environment, no randomness. The same bars always give the same orders.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars  # noqa: E402

SYMBOL = "CBBTC"
MAX_SLIPPAGE_BPS = 100  # 1% past the close the order was decided on.

# --- Indicator periods -------------------------------------------------------
EMA_FAST, EMA_MID, EMA_SLOW = 9, 21, 55
ATR_PERIOD = 14
RSI_PERIOD = 14
Z_WINDOW = 20
WARMUP_BARS = 55  # bars of indicator warm-up before any trade is allowed.

# --- Fee-aware gate ----------------------------------------------------------
# Per-leg friction: 4 bps fee + 2 bps modelled slippage = 6 bps. A round
# trip adds price impact on both legs, estimated live from the pool depth
# the shim reports (state.impact_bps). An entry is taken only when its
# projected move over a realistic holding horizon clears the cost.
# NOTE on scale: on this asset 1-minute closes move ~7 bps (1 sigma) and
# trends develop over hours, so the trend slope is measured in bps per bar
# (EMA-21 drift) and projected over a 60-bar horizon, not a single bar.
ATR_FLOOR_BPS = 2.0    # below this the tape is too dead to pay any round trip
ATR_CEIL_BPS = 80.0    # above this the tape is a liquidity vacuum; stay out
EDGE_MULTIPLE = 1.2
TREND_HORIZON_BARS = 60  # trend moves are projected over ~60 bars of slope

# --- Trend entry -------------------------------------------------------------
# Entry is ONLY a fresh EMA-9/EMA-21 cross up. (Tested on the dev window:
# "continuation" re-entries on every aligned bar churned 10 trades for
# -$9.21; the cross is the one clean signal, and the filters below decide
# whether it is worth paying ~30 bps of round-trip friction for.)
TREND_MIN_SLOPE_BPS = 0.8   # EMA-21 must be rising at least 0.8 bps per bar
TREND_RSI_LO, TREND_RSI_HI = 40.0, 70.0
TREND_RISK_FRAC = 0.012     # 1.2% of equity risked to the initial stop
TREND_MAX_EXP = 0.50        # never more than half the equity in cbBTC
TREND_STOP_ATR = 3.0
TREND_STOP_FLOOR_BPS = 60.0  # stops must clear multi-bar noise (~7 bps/min)
TREND_TRAIL_ATR = 3.0
TREND_TRAIL_FLOOR_BPS = 80.0  # wide trail: the trend pays over hours, not minutes
TREND_TRAIL_ARM_BPS = 80.0    # arm only once the trade is +80 bps
TREND_TIME_STOP = 240

# --- Mean-reversion entry ------------------------------------------------------
# DISABLED on this regime: both MR snaps the dev window offered (RSI 12 and
# RSI 16) gapped through their stops for a loss within 2-20 bars. On
# 1-minute bars the oversold snap is noise, not a tradable edge, so the bot
# trades trend only. The code stays, gated by MR_ENABLED, for reference.
MR_ENABLED = False
MR_RSI_MAX = 26.0
MR_Z_MAX = -2.1
MR_CRASH_VETO_BPS = -250.0  # block MR buys >2.5% below EMA-55
MR_RISK_FRAC = 0.008
MR_MAX_EXP = 0.40
MR_STOP_ATR = 1.8
MR_STOP_FLOOR_BPS = 25.0
MR_TIME_STOP = 30

# --- Risk guards ---------------------------------------------------------------
DD_THROTTLE = 0.025   # halve new size at 2.5% drawdown
DD_HALT = 0.05        # halt for the session at 5% drawdown
EQUITY_HALT = 950.0   # or if equity ever falls to $950
MAX_CONSEC_LOSSES = 5
COOLDOWN_WIN = 3
COOLDOWN_LOSS = 10
COOLDOWN_STREAK = 25

# --- End of session -------------------------------------------------------------
NO_ENTRY_BAR = 1420   # no new buys from bar 1420 on (23h40m)
FLATTEN_BAR = 1435     # force 100% sell from bar 1435 on (23h55m)
MIN_ORDER_USD = 50.0


class WhirlEdge:
    """Indicator state + position state for one symbol, one session."""

    def __init__(self, price_scale, qty_scale, quote_scale):
        self.price_scale = price_scale
        self.qty_scale = qty_scale
        self.quote_scale = quote_scale
        self.bar_count = 0
        self.closes = []          # rolling Z_WINDOW closes
        self.ema = {n: None for n in (EMA_FAST, EMA_MID, EMA_SLOW)}
        self.ema_warm = {n: [] for n in (EMA_FAST, EMA_MID, EMA_SLOW)}
        self.ema21_hist = []      # last 6 EMA-21 values, for slope + cross recency
        self.ema9_hist = []
        self.prev_close = None
        self.atr = None
        self.tr_sum = 0.0
        self.tr_count = 0
        self.avg_gain = None
        self.avg_loss = None
        self.gain_warm, self.loss_warm = [], []
        self.rsi = 50.0
        self.prev_rsi = 50.0
        # Position / session state (authoritative account comes from the harness).
        self.avg_entry = None     # USD per cbBTC, from the harness cost basis
        self.entry_bar = None
        self.entry_mode = None    # "trend" | "mr" | None
        self.entry_atr = None
        self.entry_stop_dist = None
        self.peak_since_entry = None
        self.pending = False      # an order was sent on the previous batch
        self.peak_equity = 1000.0
        self.halted = False
        self.cooldown_until = 0
        self.trades = 0
        self.consec_losses = 0

    # -- indicator helpers ----------------------------------------------------
    def _ema_step(self, n, close):
        v = self.ema[n]
        if v is not None:
            alpha = 2.0 / (n + 1)
            self.ema[n] = alpha * close + (1.0 - alpha) * v
            return
        warm = self.ema_warm[n]
        warm.append(close)
        if len(warm) == n:
            self.ema[n] = sum(warm) / n

    def _atr_step(self, high, low, close):
        if self.prev_close is None:
            tr = high - low
        else:
            tr = max(high - low, abs(high - self.prev_close), abs(low - self.prev_close))
        if self.atr is None:
            self.tr_sum += tr
            self.tr_count += 1
            if self.tr_count == ATR_PERIOD:
                self.atr = self.tr_sum / ATR_PERIOD
        else:
            self.atr = (13.0 * self.atr + tr) / 14.0
        return tr

    def _rsi_step(self, close):
        if self.prev_close is None:
            return
        delta = close - self.prev_close
        gain, loss = max(delta, 0.0), max(-delta, 0.0)
        if self.avg_gain is None:
            self.gain_warm.append(gain)
            self.loss_warm.append(loss)
            if len(self.gain_warm) == RSI_PERIOD:
                self.avg_gain = sum(self.gain_warm) / RSI_PERIOD
                self.avg_loss = sum(self.loss_warm) / RSI_PERIOD
        else:
            self.avg_gain = (13.0 * self.avg_gain + gain) / 14.0
            self.avg_loss = (13.0 * self.avg_loss + loss) / 14.0
        if self.avg_gain is not None:
            self.prev_rsi = self.rsi
            if self.avg_gain == 0.0 and self.avg_loss == 0.0:
                self.rsi = 50.0
            elif self.avg_loss == 0.0:
                self.rsi = 100.0
            else:
                rs = self.avg_gain / self.avg_loss
                self.rsi = 100.0 - (100.0 / (1.0 + rs))

    def update(self, o, h, l, c):
        """Fold one bar's OHLC (USD floats) into every indicator."""
        self.prev_low = getattr(self, "last_low", l)
        self.prev_high = getattr(self, "last_high", h)
        self.last_low, self.last_high = l, h
        self.bar_count += 1
        h = max(h, o, c)
        l = min(l, o, c)
        for n in (EMA_FAST, EMA_MID, EMA_SLOW):
            self._ema_step(n, c)
        self._atr_step(h, l, c)
        self._rsi_step(c)
        self.closes.append(c)
        if len(self.closes) > Z_WINDOW:
            self.closes.pop(0)
        if self.ema[EMA_MID] is not None:
            self.ema21_hist.append(self.ema[EMA_MID])
            self.ema21_hist = self.ema21_hist[-6:]
        if self.ema[EMA_FAST] is not None:
            self.ema9_hist.append(self.ema[EMA_FAST])
            self.ema9_hist = self.ema9_hist[-6:]
        self.prev_close = c

    # -- indicator views -------------------------------------------------------
    @property
    def ready(self):
        return self.bar_count >= WARMUP_BARS and self.ema[EMA_SLOW] is not None

    def atr_bps(self, price):
        if self.atr is None or price <= 0:
            return 0.0
        return self.atr / price * 10000.0

    def slope_bps(self):
        if len(self.ema21_hist) < 6 or self.ema21_hist[0] <= 0:
            return 0.0
        return (self.ema21_hist[-1] - self.ema21_hist[0]) / self.ema21_hist[0] * 10000.0 / 5.0

    def z20(self, price):
        if len(self.closes) < Z_WINDOW:
            return 0.0
        mean = sum(self.closes) / len(self.closes)
        var = sum((x - mean) ** 2 for x in self.closes) / len(self.closes)
        std = var ** 0.5
        return (price - mean) / max(std, 1e-9)

    def fresh_cross_up(self):
        """EMA-9 was at/below EMA-21 within the last 3 bars and is above now."""
        if len(self.ema9_hist) < 4 or len(self.ema21_hist) < 4:
            return False
        if self.ema9_hist[-1] <= self.ema21_hist[-1]:
            return False
        return any(
            self.ema9_hist[-1 - k] <= self.ema21_hist[-1 - k] for k in (1, 2, 3)
        )

    # -- sizing ------------------------------------------------------------------
    def round_trip_bps(self, state, notional_units):
        """Estimated round-trip friction in bps at a planned notional."""
        impact = state.impact_bps(SYMBOL, notional_units)
        impact = 0 if impact is None else impact
        return 12.0 + 2.0 * impact  # 6 bps per leg fee+slip, impact both legs

    def size_order(self, state, equity_usd, cash_usd, price, mode):
        """Risk-based notional in quote units, or 0 when the trade is too small."""
        if mode == "trend":
            risk_frac, max_exp, stop_atr, stop_floor = (
                TREND_RISK_FRAC, TREND_MAX_EXP, TREND_STOP_ATR, TREND_STOP_FLOOR_BPS,
            )
        else:
            risk_frac, max_exp, stop_atr, stop_floor = (
                MR_RISK_FRAC, MR_MAX_EXP, MR_STOP_ATR, MR_STOP_FLOOR_BPS,
            )
        stop_dist = max(stop_atr * self.atr, stop_floor / 10000.0 * price)
        stop_pct = stop_dist / price
        notional = equity_usd * risk_frac / stop_pct
        atr_bps = self.atr_bps(price)
        if atr_bps > 40.0:
            notional *= 40.0 / atr_bps
        dd = self.drawdown(equity_usd)
        if dd >= DD_THROTTLE:
            notional *= 0.5
        cap = min(max_exp * equity_usd, cash_usd * 0.995)
        notional = min(notional, cap)
        notional = int(notional * 100) / 100.0  # floor to cents
        if notional < MIN_ORDER_USD:
            return 0, 0.0
        units = int(notional * 10 ** self.quote_scale)
        return units, stop_dist

    def drawdown(self, equity_usd):
        self.peak_equity = max(self.peak_equity, equity_usd)
        if self.peak_equity <= 0:
            return 0.0
        return (self.peak_equity - equity_usd) / self.peak_equity

    # -- entries ------------------------------------------------------------------
    def trend_entry(self, state, o, l, c, price, equity_usd, cash_usd):
        e9, e21, e55 = self.ema[EMA_FAST], self.ema[EMA_MID], self.ema[EMA_SLOW]
        # Fast over mid, and price already above the slow EMA: in a
        # V-shaped recovery EMA-21 takes ~200 bars to climb over EMA-55,
        # so demanding e21 > e55 would enter hours late. Price > EMA-55 is
        # the equivalent "the slow trend has turned" test, available at once.
        if not (e9 > e21 and c > e55):
            return None
        if not self.fresh_cross_up():
            return None
        if self.slope_bps() < TREND_MIN_SLOPE_BPS:
            return None
        if not (TREND_RSI_LO <= self.rsi <= TREND_RSI_HI):
            return None
        atr_bps = self.atr_bps(price)
        if not (ATR_FLOOR_BPS <= atr_bps <= ATR_CEIL_BPS):
            return None
        # Projected move: the EMA-21 slope sustained over the horizon.
        expected = self.slope_bps() * TREND_HORIZON_BARS
        units, stop_dist = self.size_order(state, equity_usd, cash_usd, price, "trend")
        if units == 0:
            return None
        if expected < EDGE_MULTIPLE * self.round_trip_bps(state, units):
            return None
        return ("trend", units, stop_dist)

    def mr_entry(self, state, o, c, price, equity_usd, cash_usd):
        e21, e55 = self.ema[EMA_MID], self.ema[EMA_SLOW]
        if not (self.rsi <= MR_RSI_MAX and self.z20(price) <= MR_Z_MAX):
            return None
        # reversal confirmation: a bullish candle PLUS an RSI hook up or a
        # lower-wick rejection (don't catch a vertical falling knife).
        rng = max(self._last_high - self._last_low, 1e-9) if hasattr(self, "_last_high") else 0.0
        wick = (min(o, c) - self._last_low) if hasattr(self, "_last_low") else 0.0
        hook_up = self.rsi > self.prev_rsi
        wick_ok = wick >= 0.35 * rng
        if not (c > o and (hook_up or wick_ok)):
            return None
        if (price - e55) / e55 * 10000.0 < MR_CRASH_VETO_BPS:
            return None
        atr_bps = self.atr_bps(price)
        if not (ATR_FLOOR_BPS <= atr_bps <= ATR_CEIL_BPS):
            return None
        dist_bps = max(0.0, (e21 - price) / price * 10000.0)
        expected = max(2.2 * atr_bps, 0.70 * dist_bps)
        units, stop_dist = self.size_order(state, equity_usd, cash_usd, price, "mr")
        if units == 0:
            return None
        if expected < EDGE_MULTIPLE * self.round_trip_bps(state, units):
            return None
        return ("mr", units, stop_dist)

    # -- exits ----------------------------------------------------------------------
    def exit_reason(self, price, high, low=None):
        """Return a reason string when the held position must be sold, else None."""
        if self.avg_entry is None or self.entry_bar is None:
            return None
        bars_held = self.bar_count - self.entry_bar
        uret_bps = (price - self.avg_entry) / self.avg_entry * 10000.0
        self.peak_since_entry = max(self.peak_since_entry or price, high)
        peak_gain_bps = (self.peak_since_entry - self.avg_entry) / self.avg_entry * 10000.0
        entry_atr_bps = self.entry_atr / self.avg_entry * 10000.0 if self.entry_atr else 0.0
        if self.entry_mode == "trend":
            if price <= self.avg_entry - self.entry_stop_dist:
                return "hard-stop"
            if low is not None and low <= self.avg_entry - 1.25 * self.entry_stop_dist:
                return "hard-stop-low"
            # ATR trailing stop, armed once the trade is +80 bps, with a
            # breakeven lock (entry + 30 bps of friction) so a winner can
            # never turn into a loser. The trail is wide (3x ATR, min 80 bps)
            # because 1-minute noise alone is ~7 bps per bar.
            if peak_gain_bps >= TREND_TRAIL_ARM_BPS:
                trail = self.peak_since_entry - max(
                    TREND_TRAIL_ATR * self.atr,
                    TREND_TRAIL_FLOOR_BPS / 10000.0 * self.avg_entry)
                trail = max(trail, self.avg_entry * 1.003)
                if price <= trail:
                    return "trailing-stop"
            # Trend breakdown: the fast EMA is back under the mid EMA and
            # price is under the slow EMA. Tested variants on the dev window:
            # a 1-bar or 3-bar EMA-21 flip cut a winner at -18/-11 bps, and
            # no breakdown exit at all let the trailing stop bleed winners
            # down to +23/+29 bps. The slow-EMA break is the most patient
            # of the three and kept both dev trades profitable.
            if (bars_held >= 10 and self.ema[EMA_FAST] < self.ema[EMA_MID]
                    and price < self.ema[EMA_SLOW]):
                return "trend-breakdown"
            if bars_held >= TREND_TIME_STOP and uret_bps < 15.0:
                return "time-stop"
        else:  # mean reversion
            if price <= self.avg_entry - self.entry_stop_dist:
                return "hard-stop"
            if low is not None and low <= self.avg_entry - 1.25 * self.entry_stop_dist:
                return "hard-stop-low"
            if price >= self.ema[EMA_MID] or uret_bps >= max(30.0, 2.0 * entry_atr_bps):
                return "mr-target"
            if self.rsi >= 55.0 and uret_bps >= 18.0:
                return "rsi-profit-lock"
            if bars_held >= MR_TIME_STOP:
                return "mr-time-stop"
        return None


def debug(msg):
    sys.stderr.write("[whirledge] " + msg + "\n")
    sys.stderr.flush()


def main():
    bot = None
    held_qty = 0  # qty units held, from the harness account

    def on_hello(state):
        nonlocal bot
        sym = state.hello["symbols"][0]
        bot = WhirlEdge(sym["price_scale"], sym["qty_scale"],
                        state.hello["capital"]["quote_scale"])
        debug("hello: seed=%s warmup=%d" % (state.hello.get("seed"), state.warmup_bars))

    def on_batch(state, batch):
        nonlocal held_qty
        bars = [b for b in batch["bars"] if b["symbol"] == SYMBOL]
        # Reconcile fills first: a buy that filled sets the entry basis from
        # the harness cost; a sell that filled closes the trade.
        for f in batch.get("fills", []):
            if f["symbol"] != SYMBOL or f["status"] != "filled":
                continue
            if f["side"] == "buy":
                bot.pending = False
                held = state.positions.get(SYMBOL)
                if held is not None and held.qty > 0:
                    bot.avg_entry = held.cost * 100.0 / held.qty if held.qty else None
                    bot.entry_bar = bot.bar_count
                    bot.peak_since_entry = None
                    bot.trades += 1
            elif f["side"] == "sell":
                bot.pending = False
                if bot.avg_entry is not None:
                    # realized PnL vs the entry cost basis, in USD.
                    proceeds = int(f["notional_quote_units"]) / 10 ** bot.quote_scale
                    # cost basis is gone from positions; approximate with entry
                    # price times filled qty (fees already inside the fill).
                    qty_usd = int(f["qty"]) / 10 ** bot.qty_scale
                    pnl = proceeds - qty_usd * bot.avg_entry
                    bot.consec_losses = bot.consec_losses + 1 if pnl <= 0 else 0
                    bot.cooldown_until = bot.bar_count + (
                        COOLDOWN_WIN if pnl > 0 else
                        COOLDOWN_STREAK if bot.consec_losses >= 2 else COOLDOWN_LOSS)
                    debug("sell filled seq=%d pnl=%.2f consec_losses=%d"
                          % (state.seq, pnl, bot.consec_losses))
                bot.avg_entry = None
                bot.entry_bar = None
                bot.entry_mode = None
                bot.entry_atr = None
                bot.entry_stop_dist = None
                bot.peak_since_entry = None
        if bot.pending:
            # An order sent on the previous batch has not been reported yet;
            # never stack a second order on top of it. Fills arrive in the
            # very next batch, so if none was reported it was rejected and
            # the slot is free again — keep processing this bar normally.
            bot.pending = False

        if not bars:
            return []  # no bar for CBBTC this minute: hold, stay silent.
        bar = bars[0]
        scale = 10 ** bot.price_scale
        o = int(bar["o"]) / scale
        h = int(bar["h"]) / scale
        l = int(bar["l"]) / scale
        c = int(bar["c"]) / scale
        bot._last_high, bot._last_low = h, l
        bot.update(o, h, l, c)

        held = state.positions.get(SYMBOL)
        held_qty = held.qty if held is not None else 0
        equity_usd = state.equity / 10 ** bot.quote_scale
        cash_usd = state.cash / 10 ** bot.quote_scale

        # Drawdown guard, evaluated on every bar.
        dd = bot.drawdown(equity_usd)
        if (dd >= DD_HALT or equity_usd <= EQUITY_HALT
                or bot.consec_losses >= MAX_CONSEC_LOSSES):
            if not bot.halted:
                debug("HALT dd=%.3f equity=%.2f" % (dd, equity_usd))
            bot.halted = True
        if bot.halted:
            if held_qty > 0:
                bot.pending = True
                return [{"side": "sell", "symbol": SYMBOL, "qty": held_qty,
                         "max_slippage_bps": MAX_SLIPPAGE_BPS}]
            return []

        # End-of-session flatten: everything must be cash by bar 1435.
        if held_qty > 0 and bot.bar_count >= FLATTEN_BAR:
            bot.pending = True
            return [{"side": "sell", "symbol": SYMBOL, "qty": held_qty,
                     "max_slippage_bps": MAX_SLIPPAGE_BPS}]

        if state.warming_up or not bot.ready:
            return []

        # Exits, evaluated on every bar while holding.
        if held_qty > 0:
            reason = bot.exit_reason(c, h, l)
            if reason is not None:
                debug("exit %s seq=%d price=%.2f uret=%.1fbps"
                      % (reason, state.seq, c,
                         (c - bot.avg_entry) / bot.avg_entry * 10000.0))
                bot.pending = True
                return [{"side": "sell", "symbol": SYMBOL, "qty": held_qty,
                         "max_slippage_bps": MAX_SLIPPAGE_BPS}]
            return []

        # Entries, only when flat.
        if (bot.bar_count < bot.cooldown_until
                or bot.bar_count >= NO_ENTRY_BAR):
            return []
        entry = bot.trend_entry(state, o, l, c, c, equity_usd, cash_usd)
        if entry is None and MR_ENABLED:
            entry = bot.mr_entry(state, o, c, c, equity_usd, cash_usd)
        if entry is None:
            return []
        mode, units, stop_dist = entry
        bot.entry_mode = mode
        bot.entry_atr = bot.atr
        bot.entry_stop_dist = stop_dist
        bot.pending = True
        debug("buy %s seq=%d notional=%.2f price=%.2f atr=%.1fbps rsi=%.1f"
              % (mode, state.seq, units / 10 ** bot.quote_scale, c,
                 bot.atr_bps(c), bot.rsi))
        return [{"side": "buy", "symbol": SYMBOL, "notional_quote_units": units,
                 "max_slippage_bps": MAX_SLIPPAGE_BPS}]

    makefun_bars.run(on_batch, on_hello=on_hello)


if __name__ == "__main__":
    main()
