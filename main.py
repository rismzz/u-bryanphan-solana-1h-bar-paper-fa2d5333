"""Exposure-rung Solana hourly-bar bot (bars-replay/v1, 72h forward window).

Seven assets, hourly bars, orders decided on a bar fill at the next open.
Fees are 10 bps plus 5 bps modelled slippage; a paid place needs net PnL
above the equal-weight buy-and-hold baseline, at least 8 trades, and
drawdown under 25%. Capital is $10k paper, per-name cap 25%.

Rules chosen on the kit dev window replayed as rolling 72h slices plus its
sign-flipped mirror, so nothing is fitted to one tape direction. In that
sweep 6h/8h re-checks whipsawed badly (hourly alts mean-revert and each
round trip costs ~30 bps), while a 12h cadence kept most of the defensive
value; per-asset trend filters and volatility damping did no better.

* Open 88% equal-weight on the first tradable bar: no signal exists yet,
  and the 12% reserve softens a falling start for little cost if it rises.
* Every 12 bars, set total exposure from the equal-weight index's 12h
  drift: 99% when flat/up, 45% on a soft slide, 15% in a clear downtrend.
  Breadth veto: if at most 2 of 7 names rose over 6h and the trend is
  negative, cap exposure at the middle rung. If equity sits 8% under its
  peak, cut the rung by a further third.
* Lean each name toward 12h relative strength versus the index (clipped
  0.35x-1.85x); a name down over 12% in 24h and lagging the index by 8%+
  over 12h is dropped until it recovers.
* A 2.5%-of-equity no-trade band keeps drift untraded. Sell proceeds
  cannot fund buys in the same reply, so a selling rebalance queues its
  targets and the next bar completes the buy leg.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

CHECK_EVERY = 12
ENTRY_EXPOSURE = 0.88
RUNGS = (0.99, 0.45, 0.15)
NAME_CAP = 0.235
BAND = 0.025
MIN_TRADE = 200_000_000
SLIP_BPS = 250
TILT = 2.5

closes = {}
peak_equity = 0
queued_targets = None


def drift(symbol, lag):
    series = closes.get(symbol) or []
    if len(series) <= lag or series[-1 - lag] <= 0:
        return None
    return series[-1] / series[-1 - lag] - 1.0


def index_drift(symbols, lag):
    known = [d for d in (drift(s, lag) for s in symbols) if d is not None]
    return sum(known) / len(known) if known else 0.0


def exposure_rung(state, symbols):
    if state.seq <= state.warmup_bars:
        return ENTRY_EXPOSURE
    trend = index_drift(symbols, 12)
    if trend > -0.005:
        exposure = RUNGS[0]
    elif trend > -0.02:
        exposure = RUNGS[1]
    else:
        exposure = RUNGS[2]
    rising = sum(1 for s in symbols if (drift(s, 6) or 0.0) > 0)
    if rising <= 2 and trend < 0:
        exposure = min(exposure, RUNGS[1])
    if peak_equity and state.equity < 0.92 * peak_equity:
        exposure *= 0.65
    return exposure


def target_values(state, symbols):
    exposure = exposure_rung(state, symbols)
    idx12 = index_drift(symbols, 12)
    lean = {}
    for s in symbols:
        rel = (drift(s, 12) or 0.0) - idx12
        weight = max(0.35, min(1.85, 1.0 + TILT * rel))
        day = drift(s, 24)
        if day is not None and day < -0.12 and rel < -0.08:
            weight = 0.0
        lean[s] = weight
    total = sum(lean.values()) or 1.0
    return {s: min(NAME_CAP, exposure * lean[s] / total) * state.equity
            for s in symbols}


def held_value(state, symbol):
    held = state.positions.get(symbol)
    return state.value(symbol, held.qty) if held and held.qty > 0 else 0


def sell_orders(state, symbols, targets):
    orders = []
    for s in symbols:
        held = state.positions.get(s)
        if not held or held.qty <= 0:
            continue
        value = held_value(state, s)
        excess = value - targets.get(s, 0.0)
        if value > 0 and excess > BAND * state.equity:
            frac = min(1.0, excess / value)
            qty = held.qty if frac > 0.92 else int(held.qty * frac)
            if qty > 0:
                orders.append({"side": "sell", "symbol": s, "qty": qty,
                               "max_slippage_bps": SLIP_BPS})
    return orders


def buy_orders(state, symbols, targets):
    orders = []
    cash = state.cash
    floor = max(MIN_TRADE,
                int(state.hello["fees"]["min_notional_quote_units"]))
    # Keep a small cash buffer so fee/impact rounding never rejects a buy
    # for insufficient cash; the buffer is far below one no-trade band.
    reserve = int(0.004 * state.equity)
    for s in symbols:
        gap = targets.get(s, 0.0) - held_value(state, s)
        if gap <= BAND * state.equity:
            continue
        spend = int(min(gap, max(0, cash - reserve), state.weight_room(s)))
        if spend >= floor:
            orders.append({"side": "buy", "symbol": s,
                           "notional_quote_units": spend,
                           "max_slippage_bps": SLIP_BPS})
            cash -= spend
    return orders


def on_batch(state, batch):
    global peak_equity, queued_targets
    for bar in batch["bars"]:
        closes.setdefault(bar["symbol"], []).append(int(bar["c"]))
    if state.warming_up:
        return []
    symbols = sorted(s["symbol"] for s in state.hello["symbols"]
                     if closes.get(s["symbol"]))
    if not symbols or state.equity <= 0:
        return []
    peak_equity = max(peak_equity, state.equity)
    if queued_targets is not None:
        targets, queued_targets = queued_targets, None
        return buy_orders(state, symbols, targets)
    if (state.seq - state.warmup_bars) % CHECK_EVERY != 0:
        return []
    targets = target_values(state, symbols)
    sells = sell_orders(state, symbols, targets)
    if sells:
        queued_targets = targets
    orders = sells + buy_orders(state, symbols, targets)
    return orders[:state.hello["caps"]["max_orders_per_bar"]]


if __name__ == "__main__":
    makefun_bars.run(on_batch)
