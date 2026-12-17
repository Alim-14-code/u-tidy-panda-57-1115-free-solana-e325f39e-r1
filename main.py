"""Deterministic hourly Solana bars strategy for agent-fun/bars-replay/v1.

The house buy-and-hold baseline owns the whole seven-symbol basket from
the first bar at full weight, winners and losers alike. In a 72-hour
forward window, beating it is mostly about owning less of what is
falling and more of what is rising, while paying as little fee,
slippage and pool impact as possible. This bot is a slow cross-sectional
rotation built around that trade-off:

* Each symbol is scored on trailing hourly closes with a fast blend of
  2h, 4h and 8h returns -- in a three-day window a trend older than
  eight hours is history, not signal -- divided by its own recent
  hourly volatility, so a quiet steady riser outranks a coin that
  merely jumped once. A candidate must clear a small positive hurdle,
  roughly the round-trip cost of trading it, before it is bought.
* The best three qualifying symbols are held, weighted by score, each
  under the harness max-weight cap. Total exposure scales with
  breadth: near fully invested when the whole basket rises (a broad
  rally must not be missed), mostly cash when breadth is poor (sitting
  out a broad slide is where the margin over buy-and-hold is earned).
* Rebalances run at most every six bars and only move a position when
  its target weight shifted by more than six points of equity, because
  every round trip pays the 10 bps fee, 5 bps slippage and pool impact
  on both sides; churn in a choppy tape is the easiest way to finish
  behind a baseline that never trades.
* A held symbol is cut on any bar if it falls 3% below the average
  close at which it was accumulated, or 2.5% below its best close
  since entry: a broken hourly trend rarely repairs itself inside
  72 bars, and the freed cash can rotate into the next leader.
* No new position opens in the last few bars, when it cannot plausibly
  earn back its round-trip cost, and if the trade count still looks
  short of the guardrail minimum late in the window, small rotations
  are forced so the entry always clears the minimum-trades bar.

Everything is a pure function of the bars received: no clock, no
environment, no randomness, no network. Ties break by symbol name, so
both sandbox runs emit byte-identical order logs.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

# --- strategy constants -------------------------------------------------
LOOKBACKS = ((2, 0.35), (4, 0.35), (8, 0.30))
VOL_WINDOW = 12            # hourly returns used for the volatility divisor
TOP_N = 3                  # symbols held at once
REBALANCE_EVERY = 6        # bars between scheduled rebalances
WEIGHT_BAND = 0.06         # ignore target moves smaller than this share
STOP_LOSS = -0.030         # cut below accumulation average close
TRAIL_STOP = -0.025        # cut below best close since entry
MIN_SCORE = 0.004          # hurdle above round-trip trading cost
MAX_SLIPPAGE_BPS = 250     # generous bound; impact on these pools is small
MIN_NOTIONAL = 1_000_000   # harness minimum, quote units (1 USDC)
LATE_BAR = 66              # after this seq, only risk-reducing orders
FORCE_TRADES_BY = 60       # seq by which the trade guardrail is secured
MIN_TRADES_TARGET = 10     # guardrail is 8; keep a small margin

history = {}       # symbol -> list of closes (scale-free; ratios only)
seen_seq = {}      # symbol -> seq of the last bar folded into history
entry_ref = {}     # symbol -> average close while accumulating
peak_close = {}    # symbol -> best close since the position opened
last_rebalance = -10 ** 9
orders_sent = 0
forced_flip = False


def pct_change(closes, bars):
    """Return over the last `bars` intervals, or None without enough data."""
    if len(closes) <= bars:
        return None
    start = closes[-1 - bars]
    if start <= 0:
        return None
    return closes[-1] / start - 1.0


def volatility(closes):
    """Std-dev of the last VOL_WINDOW hourly returns; floored, never zero."""
    rets = []
    for i in range(1, min(len(closes), VOL_WINDOW + 1)):
        prev = closes[-1 - i]
        if prev > 0:
            rets.append(closes[-i] / prev - 1.0)
    if len(rets) < 3:
        return 0.01
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / len(rets)
    return max(math.sqrt(var), 0.002)


def score(symbol):
    """Volatility-adjusted blended momentum; None until 3 closes exist."""
    closes = history.get(symbol, [])
    if len(closes) < 3:
        return None
    total = 0.0
    weight = 0.0
    for bars, w in LOOKBACKS:
        change = pct_change(closes, bars)
        if change is None:
            continue
        total += w * change
        weight += w
    if weight == 0:
        return None
    blended = total / weight
    # The 0.01 reference keeps the score in roughly "return units" for a
    # typical 1%-per-hour coin while ranking calm risers above jumpy ones.
    return blended * (0.01 / volatility(closes))


def current_weights(state):
    """Held value per symbol as a share of equity."""
    weights = {}
    if state.equity <= 0:
        return weights
    for symbol, holding in state.positions.items():
        weights[symbol] = state.value(symbol, holding.qty) / state.equity
    return weights


def target_weights(state):
    """Desired weight per symbol from scores and market breadth."""
    scored = []
    for symbol in sorted(state.symbols):
        value = score(symbol)
        if value is not None:
            scored.append((symbol, value))
    if not scored:
        return {}
    positive = [item for item in scored if item[1] > MIN_SCORE]
    breadth = len(positive) / len(scored)
    # Exposure: 25% invested on a lone riser, rising to ~95% when the
    # whole basket rises. A flat-to-down basket means mostly cash.
    exposure = 0.25 + 0.70 * breadth if positive else 0.0
    leaders = sorted(positive, key=lambda item: (-item[1], item[0]))[:TOP_N]
    if not leaders:
        return {}
    score_sum = sum(value for _, value in leaders)
    cap = state.hello["caps"]["max_weight_bps"] / 10_000.0
    targets = {}
    for symbol, value in leaders:
        share = exposure * value / score_sum
        targets[symbol] = min(share, cap * 0.98)
    return targets


def sell_order(state, symbol, fraction=1.0):
    holding = state.positions.get(symbol)
    if holding is None or holding.qty <= 0:
        return None
    qty = int(holding.qty * fraction)
    if qty <= 0:
        return None
    if state.value(symbol, qty) < MIN_NOTIONAL:
        qty = holding.qty  # dust: clear it whole rather than leave it
    return {"side": "sell", "symbol": symbol, "qty": qty,
            "max_slippage_bps": MAX_SLIPPAGE_BPS}


def buy_order(state, symbol, notional):
    room = state.weight_room(symbol)
    notional = min(int(notional), room, state.cash)
    if notional < MIN_NOTIONAL:
        return None
    impact = state.impact_bps(symbol, notional)
    if impact is not None and impact > 60:
        # Pool too thin for this size; halve once rather than pay up.
        notional //= 2
        if notional < MIN_NOTIONAL:
            return None
    return {"side": "buy", "symbol": symbol,
            "notional_quote_units": notional,
            "max_slippage_bps": MAX_SLIPPAGE_BPS}


def update_tracking(state, batch):
    """Fold this batch's bars into history and position references."""
    for bar in batch["bars"]:
        symbol = bar["symbol"]
        if seen_seq.get(symbol) == state.seq:
            continue
        seen_seq[symbol] = state.seq
        history.setdefault(symbol, []).append(float(int(bar["c"])))
    held = set(state.positions)
    for symbol in list(entry_ref):
        if symbol not in held:
            del entry_ref[symbol]
            peak_close.pop(symbol, None)
    for symbol in held:
        closes = history.get(symbol, [])
        if not closes:
            continue
        if symbol not in entry_ref:
            entry_ref[symbol] = closes[-1]
            peak_close[symbol] = closes[-1]
        else:
            peak_close[symbol] = max(peak_close.get(symbol, closes[-1]),
                                     closes[-1])


def stopped_out(symbol):
    closes = history.get(symbol, [])
    if not closes or symbol not in entry_ref:
        return False
    last = closes[-1]
    if last / entry_ref[symbol] - 1.0 <= STOP_LOSS:
        return True
    peak = peak_close.get(symbol, last)
    return peak > 0 and last / peak - 1.0 <= TRAIL_STOP


def on_batch(state, batch):
    global last_rebalance, orders_sent, forced_flip
    update_tracking(state, batch)
    if state.warming_up:
        return []
    orders = []
    held = current_weights(state)

    # 1. Risk exits first, any bar: a stopped symbol is sold whole and
    #    excluded from this bar's targets so it is not bought straight
    #    back by the same reply.
    stopped = set()
    for symbol in sorted(held):
        if stopped_out(symbol):
            order = sell_order(state, symbol)
            if order is not None:
                orders.append(order)
                stopped.add(symbol)

    # 2. Scheduled rotation toward target weights, banded for fees. The
    #    schedule only advances once there is enough history to score,
    #    so the first real rebalance is not wasted on an empty book.
    due = state.seq - last_rebalance >= REBALANCE_EVERY
    if due and state.seq <= LATE_BAR:
        targets = target_weights(state)
        for symbol in stopped:
            targets.pop(symbol, None)
        if targets or held:
            moved = False
            # Sells before buys in the reply; a sell's proceeds cannot
            # fund a same-reply buy, so buys are sized from cash on
            # hand and any shortfall fills on the next rebalance.
            for symbol in sorted(held):
                if symbol in stopped:
                    continue
                want = targets.get(symbol, 0.0)
                if held[symbol] - want > WEIGHT_BAND:
                    fraction = (held[symbol] - want) / held[symbol]
                    order = sell_order(state, symbol, fraction)
                    if order is not None:
                        orders.append(order)
                        moved = True
            for symbol in sorted(targets):
                want = targets[symbol]
                have = held.get(symbol, 0.0)
                if want - have > WEIGHT_BAND:
                    order = buy_order(state, symbol,
                                      (want - have) * state.equity)
                    if order is not None:
                        orders.append(order)
                        moved = True
                        closes = history.get(symbol, [])
                        if closes:
                            old = entry_ref.get(symbol, closes[-1])
                            entry_ref[symbol] = (old + closes[-1]) / 2.0
                            peak_close[symbol] = max(
                                peak_close.get(symbol, closes[-1]),
                                closes[-1])
            last_rebalance = state.seq

    # 3. Guardrail insurance: if orders so far look short of the minimum
    #    trade count late in the window, rotate a small slice of the
    #    largest holding (or buy a slice if flat). orders_sent counts
    #    replies, an upper bound on fills; the target keeps a margin
    #    over the 8-trade minimum for rejected orders.
    if (state.seq >= FORCE_TRADES_BY and orders_sent + len(orders)
            < MIN_TRADES_TARGET and not orders):
        if held:
            biggest = max(sorted(held), key=lambda s: held[s])
            order = sell_order(state, biggest, 0.10)
            if order is not None:
                orders.append(order)
        elif not forced_flip:
            order = buy_order(state, "SOL", state.equity * 0.05)
            if order is not None:
                orders.append(order)
                forced_flip = True
        elif "SOL" in held:
            order = sell_order(state, "SOL", 0.5)
            if order is not None:
                orders.append(order)

    orders = orders[: state.hello["caps"]["max_orders_per_bar"]]
    orders_sent += len(orders)
    return orders


if __name__ == "__main__":
    makefun_bars.run(on_batch)
