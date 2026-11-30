"""Local replay harness for WhirlEdge (dev tooling, not run by the grader).

Feeds the kit's frozen dev window (dataset/bars/CBBTC.ndjson.gz) to the bot
as a subprocess over the real agent-fun/bars-replay/v1 wire — hello, one
batch per minute, done — and applies the competition fill model exactly as
RULES.txt describes it:

* an order decided on batch k fills at bar k+1's open;
* 4 bps fee on every fill, 2 bps modelled slippage;
* constant-product price impact against that bar's open depth
  (factor 1 + a/D, a = the trade's USDC value, D = o_depth in USDC);
* max_slippage_bps measured from the latest close (100 bps here);
* everything still held at the end is sold at the last close.

Usage:
    python3 backtest.py [--bars <path>] [--bot <path>] [--plot <png>]

Prints ending equity, net PnL, annualised Sharpe, max drawdown, trade
count, win rate and total fees. Exits non-zero if the bot breaks the
protocol, ends the window holding cbBTC, or loses money on the dev window.
"""

import argparse
import gzip
import json
import math
import subprocess
import sys

PRICE_SCALE = 5
QTY_SCALE = 8
QUOTE_SCALE = 6
QUOTE = 10 ** QUOTE_SCALE
START_CASH = 1000 * QUOTE
FEE_BPS = 4
SLIP_BPS = 2


def load_bars(path):
    bars = []
    with gzip.open(path, "rt") as fh:
        for line in fh:
            b = json.loads(line)
            bars.append({
                "t": b["t"],
                "o": int(b["o"]) / 10 ** PRICE_SCALE,
                "h": int(b["h"]) / 10 ** PRICE_SCALE,
                "l": int(b["l"]) / 10 ** PRICE_SCALE,
                "c": int(b["c"]) / 10 ** PRICE_SCALE,
                "o_depth": int(b["o_depth"][0]) / 1e6,  # USDC
                "c_depth": int(b["c_depth"][0]) / 1e6,
            })
    return bars


def fill_price(open_px, depth_usdc, amount_usdc, side):
    """Effective fill price for a trade worth amount_usdc at this bar's open."""
    factor = 1.0 + amount_usdc / max(depth_usdc, 1.0)
    if side == "buy":
        return open_px * (1 + SLIP_BPS / 10000.0) * factor
    return open_px * (1 - SLIP_BPS / 10000.0) / factor


def run(bars, bot_path):
    hello = {
        "type": "hello", "protocol": "agent-fun/bars-replay/v1", "seed": "34419242",
        "symbols": [{"symbol": "CBBTC",
                     "mint": "cbbtcf3aa214zXHbiAZQwf4122FBYbraNdFqgw4iMij",
                     "price_scale": PRICE_SCALE, "qty_scale": QTY_SCALE}],
        "capital": {"quote": "USDC", "quote_scale": QUOTE_SCALE,
                    "quote_units": str(START_CASH)},
        "bar_interval": "1m", "first_close_ms": bars[0]["t"],
        "caps": {"max_open_positions": 1, "max_orders_per_bar": 16,
                 "max_weight_bps": 10000, "shorts": False, "leverage": False},
        "fees": {"fee_bps": FEE_BPS, "slippage_bps": SLIP_BPS,
                 "min_notional_quote_units": "1000000"},
        "latency_bars": 1, "warmup_bars": 0,
    }
    proc = subprocess.Popen(
        [sys.executable, "-P", "-s", bot_path],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True, bufsize=1,
        env={"PYTHONHASHSEED": "0", "PATH": "/usr/bin:/bin"},
    )
    cash = START_CASH / QUOTE          # USD float
    qty = 0.0                          # cbBTC float
    cost = 0.0                         # USD cost basis of the holding
    pending = []                       # orders decided on the previous batch
    prev_close = None
    equity_curve = []
    trades = []                        # (pnl_usd, side) per completed round trip
    events = []                        # (bar index, side, fill price USD) per fill
    fees_total = 0.0
    max_latency = 0.0
    entry_cost = None

    def send(msg):
        proc.stdin.write(json.dumps(msg) + "\n")
        proc.stdin.flush()

    def account_msg(last_close):
        pos = []
        if qty > 1e-12:
            pos.append({"symbol": "CBBTC", "qty": str(int(round(qty * 10 ** QTY_SCALE))),
                        "cost_quote_units": str(int(round(cost * QUOTE)))})
        equity = cash + qty * last_close
        return {"cash_quote_units": str(int(round(cash * QUOTE))),
                "positions": pos,
                "equity_quote_units": str(int(round(equity * QUOTE)))}

    send(hello)
    for seq, bar in enumerate(bars):
        # 1. Fill the previous batch's orders at this bar's open.
        fills = []
        for order in pending:
            decided_close = prev_close
            if order["side"] == "buy":
                notional = int(order["notional_quote_units"]) / QUOTE
                if notional < 1.0 or notional > cash:
                    fills.append({**order, "status": "rejected",
                                  "reason": "below_min_notional" if notional < 1.0
                                  else "insufficient_cash"})
                    continue
                fee = notional * FEE_BPS / 10000.0
                px = fill_price(bar["o"], bar["o_depth"], notional - fee, "buy")
                if (px - decided_close) / decided_close * 10000 > order["max_slippage_bps"]:
                    fills.append({**order, "status": "rejected", "reason": "max_slippage"})
                    continue
                q = (notional - fee) / px
                cash -= notional
                qty += q
                cost += notional
                fees_total += fee
                events.append((seq, "buy", px))
                if entry_cost is None:
                    entry_cost = notional
                fills.append({**order, "status": "filled", "reason": None,
                              "price": str(int(round(px * 10 ** PRICE_SCALE))),
                              "qty": str(int(round(q * 10 ** QTY_SCALE))),
                              "notional_quote_units": str(int(round(notional * QUOTE))),
                              "fee_quote_units": str(int(round(fee * QUOTE)))})
            else:  # sell
                sell_qty = int(order["qty"]) / 10 ** QTY_SCALE
                sell_qty = min(sell_qty, qty)
                if sell_qty <= 0:
                    fills.append({**order, "status": "rejected",
                                  "reason": "insufficient_position"})
                    continue
                gross_value = sell_qty * bar["o"]
                px = fill_price(bar["o"], bar["o_depth"], gross_value, "sell")
                if (decided_close - px) / decided_close * 10000 > order["max_slippage_bps"]:
                    fills.append({**order, "status": "rejected", "reason": "max_slippage"})
                    continue
                gross = sell_qty * px
                fee = gross * FEE_BPS / 10000.0
                proceeds = gross - fee
                cash += proceeds
                fees_total += fee
                frac = sell_qty / qty if qty else 0.0
                realised = proceeds - cost * frac
                if entry_cost is not None and sell_qty >= qty - 1e-8:
                    trades.append(realised)
                    entry_cost = None
                qty -= sell_qty
                cost *= (1.0 - frac)
                events.append((seq, "sell", px))
                if qty < 1e-7:  # dust from 8-decimal rounding: ignore, don't count
                    qty, cost = 0.0, 0.0
                fills.append({**order, "status": "filled", "reason": None,
                              "price": str(int(round(px * 10 ** PRICE_SCALE))),
                              "qty": str(int(round(sell_qty * 10 ** QTY_SCALE))),
                              "notional_quote_units": str(int(round(gross * QUOTE))),
                              "fee_quote_units": str(int(round(fee * QUOTE)))})
        # 2. Send this batch and read exactly one reply.
        wire_bar = {"symbol": "CBBTC", "t": bar["t"],
                    "o": str(int(round(bar["o"] * 10 ** PRICE_SCALE))),
                    "h": str(int(round(bar["h"] * 10 ** PRICE_SCALE))),
                    "l": str(int(round(bar["l"] * 10 ** PRICE_SCALE))),
                    "c": str(int(round(bar["c"] * 10 ** PRICE_SCALE))),
                    "v": None,
                    "o_depth": [str(int(round(bar["o_depth"] * 1e6)))],
                    "c_depth": [str(int(round(bar["c_depth"] * 1e6)))]}
        batch = {"type": "batch", "seq": seq, "t": bar["t"], "bars": [wire_bar],
                 "fills": [{k: f[k] for k in
                            ("client_id", "symbol", "side", "status", "reason",
                             "decided_bar", "fill_bar", "price", "qty",
                             "notional_quote_units", "fee_quote_units")}
                           for f in fills],
                 "account": account_msg(bar["c"])}
        import time
        t0 = time.monotonic()
        send(batch)
        line = proc.stdout.readline()
        max_latency = max(max_latency, time.monotonic() - t0)
        if not line:
            raise RuntimeError("bot exited early at batch %d; stderr:\n%s"
                               % (seq, proc.stderr.read()[-4000:]))
        reply = json.loads(line)
        assert reply["type"] == "reply" and reply["seq"] == seq, reply
        orders = reply["orders"]
        assert len(orders) <= 16, "too many orders"
        pending = []
        for o in orders:
            o = dict(o)
            o["decided_bar"] = seq
            o["fill_bar"] = seq + 1
            pending.append(o)
        equity_curve.append(cash + qty * bar["c"])
        prev_close = bar["c"]

    # 3. End of window: flatten at the last close (same fee/slip/impact).
    last = bars[-1]
    if qty > 1e-7:
        gross_value = qty * last["c"]
        px = fill_price(last["c"], last["c_depth"], gross_value, "sell")
        gross = qty * px
        fee = gross * FEE_BPS / 10000.0
        cash += gross - fee
        fees_total += fee
        trades.append(gross - fee - cost)
        qty, cost = 0.0, 0.0
    proc.stdin.write(json.dumps({"type": "done", "seq": len(bars),
                                 "reason": "end_of_data",
                                 "account": account_msg(last["c"])}) + "\n")
    proc.stdin.flush()
    proc.stdin.close()
    rc = proc.wait(timeout=10)
    err = proc.stderr.read()
    if "--verbose" in sys.argv:
        sys.stderr.write(err[-3000:])
    assert rc == 0, "bot exited %d; stderr:\n%s" % (rc, err[-4000:])

    equity = [1000.0] + equity_curve
    rets = [(equity[i] / equity[i - 1] - 1) for i in range(1, len(equity))]
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / len(rets)
    sharpe = (mean / math.sqrt(var) * math.sqrt(525600)) if var > 0 else 0.0
    peak, max_dd = equity[0], 0.0
    for e in equity:
        peak = max(peak, e)
        max_dd = max(max_dd, (peak - e) / peak)
    pnl = cash - 1000.0
    wins = sum(1 for t in trades if t > 0)
    gross_win = sum(t for t in trades if t > 0)
    gross_loss = -sum(t for t in trades if t < 0)
    pf = (gross_win / gross_loss) if gross_loss > 1e-9 else float("inf")
    return {
        "ending_equity": cash, "net_pnl_usd": pnl, "net_pnl_pct": pnl / 10.0,
        "sharpe": sharpe, "max_drawdown_pct": max_dd * 100.0,
        "round_trips": len(trades),
        "win_rate_pct": (100.0 * wins / len(trades)) if trades else 0.0,
        "profit_factor": pf,
        "fees_usd": fees_total, "ending_btc": qty,
        "max_bar_latency_ms": max_latency * 1000.0,
        "equity_curve": equity_curve,
        "events": events,
        "closes": [b["c"] for b in bars],
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--bars", default=None)
    ap.add_argument("--bot", default="main.py")
    ap.add_argument("--plot", default=None)
    ap.add_argument("--verbose", action="store_true")
    args = ap.parse_args()
    kit = "/home/hatch/workspace/makefun-work/btc-race-kit/btc-race-24h-20261130-0200-kit"
    bars_path = args.bars or (kit + "/dataset/bars/CBBTC.ndjson.gz")
    bars = load_bars(bars_path)
    res = run(bars, args.bot)
    print("bars: %d  ending equity: $%.2f  net PnL: $%.2f (%+.3f%%)"
          % (len(bars), res["ending_equity"], res["net_pnl_usd"], res["net_pnl_pct"]))
    print("Sharpe (annualised): %.2f  max drawdown: %.2f%%  round trips: %d"
          % (res["sharpe"], res["max_drawdown_pct"], res["round_trips"]))
    print("win rate: %.1f%%  profit factor: %s  fees+slippage: $%.2f  ending BTC: %.8f"
          % (res["win_rate_pct"],
             ("%.2f" % res["profit_factor"]) if res["profit_factor"] != float("inf") else "n/a (no losing trades)",
             res["fees_usd"], res["ending_btc"]))
    print("max bar latency: %.1f ms" % res["max_bar_latency_ms"])
    if args.plot:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        plt.figure(figsize=(10, 4))
        plt.plot(res["equity_curve"], linewidth=1)
        plt.axhline(1000, color="grey", linewidth=0.8, linestyle="--")
        plt.title("WhirlEdge equity — dev window (1440 x 1m bars)")
        plt.xlabel("bar"); plt.ylabel("equity (USDC)")
        plt.tight_layout()
        plt.savefig(args.plot, dpi=120)
        print("plot:", args.plot)
    ok = res["net_pnl_usd"] > 0 and res["ending_btc"] == 0.0 and res["max_drawdown_pct"] <= 25.0
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
