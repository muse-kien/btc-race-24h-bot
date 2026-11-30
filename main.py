"""WhirlEdge — long-only, fee-gated EMA trend bot for agent-fun/bars-replay/v1.

Races a cbBTC/USD (CBBTC) strategy over a 24h window of 1-minute bars on
$1,000 paper capital. One process, stdin/stdout NDJSON via the vendored
vendor/makefun_bars.py shim; Python standard library only.

Strategy (trend only — mean reversion is disabled):
  Entry (flat only): fresh EMA-9/EMA-21 cross up, price above EMA-55,
  EMA-21 slope >= 0.8 bps/bar, RSI(14) in [40, 70], ATR(14) in [2, 80] bps,
  and a fee-aware gate: slope projected over 60 bars must cover >= 1.2x the
  estimated round-trip cost (fees + slippage + live pool impact).
  Sizing: 1.2% of equity risked to a max(3xATR, 60 bps) stop, capped at
  50% of equity.
  Exits: hard stop, wide ATR trailing stop (armed at +80 bps, 80 bps trail,
  breakeven lock), slow-EMA trend breakdown, 240-bar time stop, 2.5%/5%
  drawdown guards, no entries after bar 1420, forced flatten by bar 1435.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOL = "CBBTC"
PRICE_SCALE = 5
QUOTE_SCALE = 6
QUOTE = 10 ** QUOTE_SCALE

# --- strategy parameters -------------------------------------------------
EMA_FAST = 9
EMA_MID = 21
EMA_SLOW = 55
ATR_N = 14
RSI_N = 14
WARMUP_BARS = 55            # bars of history before the first entry
SLOPE_MIN_BPS = 4.0         # EMA-21 slope over 5 bars, in bps (0.8 bps/bar avg)
RSI_LO = 45.0
RSI_HI = 65.0
ATR_LO_BPS = 2.0
ATR_HI_BPS = 80.0
CROSS_FRESH_BARS = 3        # a cross counts as fresh for this many bars
FEE_BPS_PER_SIDE = 4.0
SLIP_BPS_PER_SIDE = 2.0
FEE_GATE_MULT = 1.2         # projected 60-bar move must cover 1.2x round-trip cost
FEE_GATE_HORIZON = 60       # bars over which the slope is projected
RISK_FRAC = 0.012           # 1.2% of equity risked per trade
STOP_ATR_MULT = 3.0
STOP_MIN_BPS = 60.0         # stop floor, in bps of price
MAX_EXPOSURE_FRAC = 0.50    # never more than 50% of equity in cbBTC
MIN_ORDER_USD = 50.0
TRAIL_ARM_BPS = 80.0        # trailing stop arms once peak gain reaches this
TRAIL_BPS = 80.0            # trailing distance, in bps of the peak price
BREAKEVEN_LOCK_BPS = 16.0   # once armed, never give back below entry + 16 bps
BREAKDOWN_MIN_BARS = 5      # bars held before a trend-breakdown exit can fire
TIME_STOP_BARS = 240        # unconditional time stop while holding
DD_THROTTLE = 0.025         # 2.5% drawdown: halve new position sizes
DD_HALT = 0.05              # 5% drawdown: halt for the rest of the session
NO_ENTRY_BAR = 1420         # no new entries from this bar on
FLATTEN_BAR = 1435          # forced flatten from this bar on
MAX_SLIPPAGE_BPS = 100
COOLDOWN_WIN = 3
COOLDOWN_LOSS = 10
COOLDOWN_STREAK = 25


class Bot:
    def __init__(self):
        self.bar_count = 0
        self.ema_fast = None
        self.ema_mid = None
        self.ema_slow = None
        self.prev_ema_fast = None
        self.prev_ema_mid = None
        self.ema_mid_hist = []      # last few EMA-21 values, for the slope
        self.atr = None
        self._tr_sum = 0.0
        self._tr_seen = 0
        self.avg_gain = None
        self.avg_loss = None
        self._gain_sum = 0.0
        self._loss_sum = 0.0
        self._rsi_seen = 0
        self.prev_close = None
        self.rsi = 50.0
        self.prev_rsi = 50.0
        self.last_cross_bar = -10 ** 9
        # position / risk state
        self.entry_price = None
        self.entry_bar = None
        self.entry_stop_dist = None
        self.entry_cost_usd = None
        self.peak_price = None
        self.pending = None         # "buy" | "sell" while an order is in flight
        self.cooldown_until = 0
        self.consec_losses = 0
        self.peak_equity = 1000.0
        self.halted = False

    # -- indicators -------------------------------------------------------
    def update_indicators(self, o, h, l, c):
        if self.ema_fast is None:
            self.ema_fast = c
            self.ema_mid = c
            self.ema_slow = c
        else:
            a9 = 2.0 / (EMA_FAST + 1)
            a21 = 2.0 / (EMA_MID + 1)
            a55 = 2.0 / (EMA_SLOW + 1)
            self.prev_ema_fast = self.ema_fast
            self.prev_ema_mid = self.ema_mid
            self.ema_fast = a9 * c + (1 - a9) * self.ema_fast
            self.ema_mid = a21 * c + (1 - a21) * self.ema_mid
            self.ema_slow = a55 * c + (1 - a55) * self.ema_slow
        self.ema_mid_hist.append(self.ema_mid)
        if len(self.ema_mid_hist) > 6:
            self.ema_mid_hist.pop(0)
        # ATR (Wilder)
        if self.prev_close is None:
            tr = h - l
        else:
            tr = max(h - l, abs(h - self.prev_close), abs(l - self.prev_close))
        if self._tr_seen < ATR_N:
            self._tr_sum += tr
            self._tr_seen += 1
            if self._tr_seen == ATR_N:
                self.atr = self._tr_sum / ATR_N
        else:
            self.atr = (self.atr * (ATR_N - 1) + tr) / ATR_N
        # RSI (Wilder)
        if self.prev_close is not None:
            delta = c - self.prev_close
            gain = delta if delta > 0 else 0.0
            loss = -delta if delta < 0 else 0.0
            if self._rsi_seen < RSI_N:
                self._gain_sum += gain
                self._loss_sum += loss
                self._rsi_seen += 1
                if self._rsi_seen == RSI_N:
                    self.avg_gain = self._gain_sum / RSI_N
                    self.avg_loss = self._loss_sum / RSI_N
            else:
                self.avg_gain = (self.avg_gain * (RSI_N - 1) + gain) / RSI_N
                self.avg_loss = (self.avg_loss * (RSI_N - 1) + loss) / RSI_N
            if self.avg_gain is not None:
                self.prev_rsi = self.rsi
                if self.avg_loss == 0.0:
                    self.rsi = 100.0 if self.avg_gain > 0 else 50.0
                else:
                    rs = self.avg_gain / self.avg_loss
                    self.rsi = 100.0 - (100.0 / (1.0 + rs))
        self.prev_close = c

    def atr_bps(self, price):
        if self.atr is None or price <= 0:
            return 0.0
        return self.atr / price * 10000.0

    def slope_bps(self):
        """EMA-21 slope over the last 5 bars, in bps (0.8 bps/bar average)."""
        if len(self.ema_mid_hist) < 5 or self.ema_mid_hist[0] <= 0:
            return 0.0
        return ((self.ema_mid_hist[-1] - self.ema_mid_hist[0])
                / self.ema_mid_hist[0] * 10000.0)

    def note_cross(self):
        if (self.prev_ema_fast is not None and self.prev_ema_mid is not None
                and self.prev_ema_fast <= self.prev_ema_mid
                and self.ema_fast > self.ema_mid):
            self.last_cross_bar = self.bar_count

    # -- fills ------------------------------------------------------------
    def apply_fills(self, state, batch):
        for fill in batch.get("fills", []):
            if fill.get("symbol") != SYMBOL:
                continue
            status = fill.get("status")
            side = fill.get("side")
            if status == "rejected":
                # Order never filled: clear the in-flight flag so we can retry.
                self.pending = None
                continue
            if status != "filled":
                continue
            if side == "buy":
                price = int(fill["price"]) / 10 ** PRICE_SCALE
                self.entry_price = price
                self.entry_bar = state.seq
                self.entry_cost_usd = int(fill["notional_quote_units"]) / QUOTE
                self.peak_price = price
                self.pending = None
            elif side == "sell":
                proceeds = (int(fill["notional_quote_units"])
                            - int(fill["fee_quote_units"])) / QUOTE
                pnl = proceeds - (self.entry_cost_usd or 0.0)
                if pnl > 0:
                    self.consec_losses = 0
                    self.cooldown_until = state.seq + COOLDOWN_WIN
                else:
                    self.consec_losses += 1
                    self.cooldown_until = state.seq + COOLDOWN_LOSS
                    if self.consec_losses >= 2:
                        self.cooldown_until = state.seq + COOLDOWN_STREAK
                self.entry_price = None
                self.entry_bar = None
                self.entry_stop_dist = None
                self.entry_cost_usd = None
                self.peak_price = None
                self.pending = None

    # -- sizing / fee gate --------------------------------------------------
    def round_trip_cost_bps(self, state, notional_usd):
        """Estimated round-trip cost in bps: fees + slippage + live pool impact."""
        impact = 0.0
        try:
            units = int(round(notional_usd * QUOTE))
            imp = state.impact_bps(SYMBOL, units)
            if imp is not None:
                impact = float(imp)  # impact_bps already returns basis points
        except Exception:
            impact = 0.0
        per_side = FEE_BPS_PER_SIDE + SLIP_BPS_PER_SIDE + impact
        return 2.0 * per_side

    def size_order_usd(self, state, price, equity_usd, drawdown):
        stop_dist = max(STOP_ATR_MULT * (self.atr or 0.0),
                        STOP_MIN_BPS / 10000.0 * price)
        self.entry_stop_dist = stop_dist
        if stop_dist <= 0 or price <= 0:
            return 0.0
        notional = equity_usd * RISK_FRAC / (stop_dist / price)
        if drawdown >= DD_THROTTLE:
            notional *= 0.5
        cash_usd = state.cash / QUOTE
        cap = min(MAX_EXPOSURE_FRAC * equity_usd, cash_usd * 0.995)
        notional = min(notional, cap)
        notional = math.floor(notional * 100.0) / 100.0
        if notional < MIN_ORDER_USD:
            return 0.0
        return notional

    def evaluate_exits(self, state, seq, close, high, low):
        """Exit decision while holding. Returns True when the full position
        should be sold on this bar. Pure decision logic: no orders emitted."""
        bars_held = seq - (self.entry_bar if self.entry_bar is not None else seq)
        peak_gain_bps = ((self.peak_price - self.entry_price)
                         / self.entry_price * 10000.0)
        stop_dist = self.entry_stop_dist or max(
            STOP_ATR_MULT * (self.atr or 0.0), STOP_MIN_BPS / 10000.0 * close)
        # hard stop (close through the stop, or a low wick 25% past it)
        if close <= self.entry_price - stop_dist:
            return True
        if low <= self.entry_price - 1.25 * stop_dist:
            return True
        # wide ATR trailing stop, armed at +80 bps, with a breakeven lock
        if peak_gain_bps >= TRAIL_ARM_BPS:
            trail_level = self.peak_price * (1.0 - TRAIL_BPS / 10000.0)
            trail_level = max(
                trail_level,
                self.entry_price * (1.0 + BREAKEVEN_LOCK_BPS / 10000.0))
            if close <= trail_level:
                return True
        # slow-EMA trend breakdown (only after a few bars, to let the trend set)
        if bars_held >= BREAKDOWN_MIN_BARS:
            if self.ema_fast < self.ema_mid and close < self.ema_mid:
                return True
        # time stop
        if bars_held >= TIME_STOP_BARS:
            return True
        # forced flatten near the end of the session
        if seq >= FLATTEN_BAR:
            return True
        return False

    def fee_gate_passes(self, state, notional_usd, slope):
        """Fee-aware gate: the EMA-21 slope projected over 60 bars must
        cover at least 1.2x the estimated round-trip cost (fees + slippage
        + live pool impact at the planned size)."""
        rt_cost = self.round_trip_cost_bps(state, notional_usd)
        return slope * FEE_GATE_HORIZON >= FEE_GATE_MULT * rt_cost

    # -- main decision ------------------------------------------------------
    def on_batch(self, state, batch):
        bars = batch.get("bars", [])
        bar = None
        for b in bars:
            if b.get("symbol") == SYMBOL:
                bar = b
                break
        if bar is None:
            return []
        close = int(bar["c"]) / 10 ** PRICE_SCALE
        high = int(bar["h"]) / 10 ** PRICE_SCALE
        low = int(bar["l"]) / 10 ** PRICE_SCALE
        if close <= 0 or high <= 0 or low <= 0:
            return []
        seq = state.seq
        self.bar_count += 1

        # 1. Reconcile fills from the previous bar's orders.
        self.apply_fills(state, batch)

        # 2. Update indicators on this bar's close.
        self.update_indicators(int(bar["o"]) / 10 ** PRICE_SCALE, high, low, close)
        self.note_cross()

        # 3. Equity / drawdown tracking.
        equity_usd = state.equity / QUOTE
        if equity_usd > self.peak_equity:
            self.peak_equity = equity_usd
        drawdown = (self.peak_equity - equity_usd) / self.peak_equity if self.peak_equity > 0 else 0.0

        holding = state.positions.get(SYMBOL)
        qty = holding.qty if holding is not None else 0

        # 4. Warm-up / history gate: never trade before enough history.
        if state.warming_up or self.bar_count < WARMUP_BARS:
            return []

        # 5. Hard halt on a 5% drawdown: flatten once, then hold forever.
        if drawdown >= DD_HALT and not self.halted:
            self.halted = True
        if self.halted:
            if qty > 0 and self.pending is None:
                self.pending = "sell"
                return [{"side": "sell", "symbol": SYMBOL, "qty": str(qty),
                         "max_slippage_bps": MAX_SLIPPAGE_BPS}]
            return []

        # 6. While holding: exits.
        if qty > 0 and self.entry_price is None:
            # Position present but no fill was recorded (defensive fallback):
            # anchor the entry at this bar's close so exits can still fire.
            self.entry_price = close
            self.entry_bar = seq
            self.entry_cost_usd = qty * close / 10 ** 8
            self.peak_price = high
            self.entry_stop_dist = max(
                STOP_ATR_MULT * (self.atr or 0.0), STOP_MIN_BPS / 10000.0 * close)
        if qty > 0 and self.entry_price is not None:
            if high > (self.peak_price or self.entry_price):
                self.peak_price = high
            if self.evaluate_exits(state, seq, close, high, low) and self.pending is None:
                self.pending = "sell"
                return [{"side": "sell", "symbol": SYMBOL, "qty": str(qty),
                         "max_slippage_bps": MAX_SLIPPAGE_BPS}]
            return []

        # 7. Flat: consider a trend entry (long only, no continuation re-entries).
        if self.pending is not None or qty > 0:
            return []
        if seq >= NO_ENTRY_BAR:
            return []
        if seq < self.cooldown_until:
            return []
        if self.ema_fast is None or self.ema_mid is None or self.ema_slow is None:
            return []
        if self.atr is None:
            return []
        atr_b = self.atr_bps(close)
        if atr_b < ATR_LO_BPS or atr_b > ATR_HI_BPS:
            return []
        if not (RSI_LO <= self.rsi <= RSI_HI):
            return []
        if close <= self.ema_slow:
            return []
        if self.ema_mid <= self.ema_slow:
            return []
        # fresh EMA-9/EMA-21 cross up (this bar or within the last few bars)
        if seq - self.last_cross_bar > CROSS_FRESH_BARS:
            return []
        if self.ema_fast <= self.ema_mid:
            return []
        slope = self.slope_bps()
        if slope < SLOPE_MIN_BPS:
            return []
        # fee-aware gate: slope projected over 60 bars must cover 1.2x round-trip cost
        notional = self.size_order_usd(state, close, equity_usd, drawdown)
        if notional <= 0:
            return []
        if not self.fee_gate_passes(state, notional, slope / 5.0):
            return []
        self.pending = "buy"
        return [{"side": "buy", "symbol": SYMBOL,
                 "notional_quote_units": int(round(notional * QUOTE)),
                 "max_slippage_bps": MAX_SLIPPAGE_BPS}]


def main():
    bot = Bot()
    makefun_bars.run(bot.on_batch)


if __name__ == "__main__":
    main()
