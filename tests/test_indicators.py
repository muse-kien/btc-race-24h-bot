"""Unit tests for WhirlEdge (btc-race-24h-bot) indicator + fee-gate math.

Covers the pure calculations in main.py:
  - EMA seeding and step response (EMA-9/21/55)
  - Wilder RSI extremes (all gains -> 100, all losses -> 0, flat -> 50)
  - EMA-21 slope warmup and sign
  - round_trip_cost_bps (fees + slippage + pool impact, failure-tolerant)
  - fee_gate_passes boundary (projected slope must cover 1.2x round-trip)

Run from the repo root:  python3 -m unittest discover -s tests -v
Standard library only.
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

import main as botmod  # noqa: E402
from main import Bot  # noqa: E402


def feed(bot, prices):
    """Feed closes as zero-range bars (o=h=l=c=price)."""
    for p in prices:
        bot.update_indicators(p, p, p, p)


class StubState:
    """Minimal state for cost/gate calls: only impact_bps is consulted."""

    def __init__(self, impact):
        self._impact = impact

    def impact_bps(self, symbol, units):
        if isinstance(self._impact, Exception):
            raise self._impact
        return self._impact


class TestEMA(unittest.TestCase):
    def test_seeds_at_first_close(self):
        bot = Bot()
        feed(bot, [100.0])
        self.assertEqual(bot.ema_fast, 100.0)
        self.assertEqual(bot.ema_mid, 100.0)
        self.assertEqual(bot.ema_slow, 100.0)

    def test_constant_price_keeps_emas_flat(self):
        bot = Bot()
        feed(bot, [50.0] * 30)
        self.assertAlmostEqual(bot.ema_fast, 50.0)
        self.assertAlmostEqual(bot.ema_mid, 50.0)
        self.assertAlmostEqual(bot.ema_slow, 50.0)

    def test_step_response_fast_above_mid_above_slow(self):
        bot = Bot()
        feed(bot, [100.0, 110.0])
        # alpha: fast 2/10 = 0.2, mid 2/22, slow 2/56
        self.assertAlmostEqual(bot.ema_fast, 102.0, places=9)
        self.assertAlmostEqual(bot.ema_mid, 100.0 + (2.0 / 22.0) * 10.0, places=9)
        self.assertAlmostEqual(bot.ema_slow, 100.0 + (2.0 / 56.0) * 10.0, places=9)
        self.assertGreater(bot.ema_fast, bot.ema_mid)
        self.assertGreater(bot.ema_mid, bot.ema_slow)


class TestRSI(unittest.TestCase):
    def test_all_gains_rsi_is_100(self):
        bot = Bot()
        feed(bot, [100.0 + i for i in range(20)])
        self.assertEqual(bot.rsi, 100.0)

    def test_all_losses_rsi_is_0(self):
        bot = Bot()
        feed(bot, [100.0 - i for i in range(20)])
        self.assertEqual(bot.rsi, 0.0)

    def test_flat_series_rsi_is_50(self):
        bot = Bot()
        feed(bot, [100.0] * 20)
        self.assertEqual(bot.rsi, 50.0)

    def test_rsi_within_bounds_on_mixed_series(self):
        bot = Bot()
        feed(bot, [100.0, 102.0, 101.0, 103.0, 102.0, 104.0, 103.0, 105.0,
                   104.0, 106.0, 105.0, 107.0, 106.0, 108.0, 107.0, 109.0])
        self.assertGreaterEqual(bot.rsi, 0.0)
        self.assertLessEqual(bot.rsi, 100.0)


class TestSlope(unittest.TestCase):
    def test_slope_zero_during_warmup(self):
        bot = Bot()
        feed(bot, [100.0, 101.0, 102.0])
        self.assertEqual(bot.slope_bps(), 0.0)

    def test_slope_positive_in_uptrend(self):
        bot = Bot()
        feed(bot, [100.0 + 0.5 * i for i in range(12)])
        self.assertGreater(bot.slope_bps(), 0.0)

    def test_slope_negative_in_downtrend(self):
        bot = Bot()
        feed(bot, [100.0 - 0.5 * i for i in range(12)])
        self.assertLess(bot.slope_bps(), 0.0)


class TestFeeGate(unittest.TestCase):
    def test_round_trip_cost_without_impact(self):
        bot = Bot()
        state = StubState(None)
        expected = 2.0 * (botmod.FEE_BPS_PER_SIDE + botmod.SLIP_BPS_PER_SIDE)
        self.assertAlmostEqual(bot.round_trip_cost_bps(state, 500.0), expected)
        self.assertAlmostEqual(expected, 12.0)  # 2 x (4 + 2) bps

    def test_round_trip_cost_with_impact(self):
        bot = Bot()
        state = StubState(10.0)
        self.assertAlmostEqual(bot.round_trip_cost_bps(state, 500.0), 32.0)

    def test_round_trip_cost_tolerates_impact_failure(self):
        bot = Bot()
        state = StubState(RuntimeError("pool unavailable"))
        self.assertAlmostEqual(bot.round_trip_cost_bps(state, 500.0), 12.0)

    def test_fee_gate_rejects_zero_slope(self):
        bot = Bot()
        self.assertFalse(bot.fee_gate_passes(StubState(None), 500.0, 0.0))

    def test_fee_gate_boundary(self):
        bot = Bot()
        state = StubState(None)
        cost = bot.round_trip_cost_bps(state, 500.0)  # 12 bps
        threshold = botmod.FEE_GATE_MULT * cost / botmod.FEE_GATE_HORIZON
        self.assertTrue(bot.fee_gate_passes(state, 500.0, threshold))
        self.assertFalse(bot.fee_gate_passes(state, 500.0, threshold * 0.99))

    def test_fee_gate_harder_with_impact(self):
        bot = Bot()
        slope = 0.3  # passes vs 12 bps cost, fails vs 32 bps cost
        self.assertTrue(bot.fee_gate_passes(StubState(None), 500.0, slope))
        self.assertFalse(bot.fee_gate_passes(StubState(10.0), 500.0, slope))


if __name__ == "__main__":
    unittest.main()
