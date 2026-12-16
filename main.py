"""Solana hourly rotation bot for the 72-hour forward bars window.

The hello message names the universe and the caps; every batch then carries
one hourly bar per symbol, and this bot answers each batch with orders.
There is no warm-up history to lean on in the final window, so the plan is
deliberately two-stage:

1. Probe: on the first tradable batch, buy a near-equal slice of every
   priced symbol.  That keeps the bot invested like the buy-and-hold
   baseline if the window simply drifts upward, instead of sitting in
   cash while waiting for a signal that needs hours of bars to form.
2. Rotate: once a few bars exist, score every symbol on multi-hour
   momentum and a fast/slow EMA gap, keep only the strongest names,
   top them up toward the per-symbol weight cap, and sell the laggards.
   In a falling window the scores turn negative, the book empties into
   cash, and cash beats holding the universe down.  In a rising window
   the book concentrates in the leaders, which is how it can finish
   ahead of an equal-weight hold rather than merely matching it.

Risk exits run every bar, independent of the rotation clock: a hard
stop on position PnL, a trailing stop once a position has run, and a
trend exit when momentum and the EMA gap agree the move is over.
Everything is deterministic: no clock, no environment, no randomness,
so the two graded executions produce identical orders.
"""

import math
import os
import sys

# The grader runs ``python3 -P -s /bot/main.py``, so the script directory
# is not on sys.path; add the vendored shim directory explicitly.
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

# --- Tunables -----------------------------------------------------------
# Slippage guard for every order, in bps from the latest close.  Pool
# depth is millions of USDC against a ~10k book, so price impact is
# negligible; this bound only refuses fills after a violent hourly gap.
MAX_SLIPPAGE_BPS = 250
# Probe slice per symbol on the first batch, as a share of equity.  Seven
# symbols at 13% leaves a small cash buffer for later top-ups while
# staying close to fully invested like the baseline.
PROBE_WEIGHT = 0.13
# Target weights for the ranked leaders after rotation, strongest first.
# The 25% cap in the hello caps is the binding limit for the top two.
TARGET_WEIGHTS = (0.25, 0.25, 0.22, 0.18)
# Rotation is only reconsidered every few bars: hourly momentum is noisy
# and each round trip costs roughly 30 bps in fees plus slippage, so
# churning on every bar would hand the edge back to the house.
REBALANCE_EVERY = 12
# First rotation needs enough bars for a 12-hour momentum reading; the
# dev window showed 6-hour momentum whipsaws badly in a choppy tape, so
# the bot waits half a day before judging the probe positions.
FIRST_ROTATION_BAR = 12
# A fresh position gets several bars before trend exits apply, so a
# single noisy bar right after entry cannot shake it out immediately.
MIN_HOLD_BARS = 8
# Hard stop: cut a position whose value is this far under its cost.
# Hourly volatility near 1% makes a tighter stop mostly noise.
STOP_PNL = -0.04
# Trailing stop: once peak PnL passes the arming level, exit if PnL
# falls this far below the peak, locking in most of a good run.
TRAIL_ARM_PNL = 0.05
TRAIL_GIVEBACK = 0.04
# Score floor for a symbol to deserve fresh money at rotation time.
# Deliberately demanding: weak-positive scores are usually noise, and
# every round trip pays about 30 bps before it earns anything.
ENTRY_SCORE_FLOOR = 0.008
# After a risk exit, wait this many bars before re-buying the same name,
# unless its score is exceptionally strong (a genuine V-reversal).
COOLDOWN_BARS = 12
STRONG_SCORE = 0.025
# The scored window is 72 hourly bars; stop opening new risk near the
# end, where a fresh position has no time to earn back its fees.  The
# replay flattens whatever is still held at the final close.
NO_NEW_BUYS_AFTER = 66

# --- Mutable strategy state ---------------------------------------------
# Close history per symbol, oldest first, appended once per batch.
history = {}
# Bar index (tradable batches seen) when each position was first seen.
entered_at = {}
# Best PnL ratio observed for each held symbol, for the trailing stop.
peak_pnl = {}
# Earliest bar index at which a sold symbol may be bought again.
cooldown_until = {}
# Count of tradable batches answered so far (warm-up batches excluded).
bar_index = -1
# Whether the opening probe has been sent.
probe_sent = False
# Orders sent so far; the guardrail wants at least eight trades, and
# this count lets the bot guarantee activity late in a quiet window.
orders_sent = 0


def ema(values, span):
    """Exponential moving average of the last values, seeded at the first."""
    if not values:
        return None
    alpha = 2.0 / (span + 1.0)
    acc = values[0]
    for value in values[1:]:
        acc += alpha * (value - acc)
    return acc


def momentum(closes, hours):
    """Log return over the last ``hours`` bars, or None if too short."""
    if len(closes) <= hours:
        return None
    return math.log(closes[-1] / closes[-1 - hours])


def hourly_volatility(closes, hours=12):
    """Stdev of recent hourly log returns; a risk penalty for scoring."""
    window = closes[-(hours + 1):]
    if len(window) < 4:
        return 0.01
    rets = [math.log(window[i] / window[i - 1]) for i in range(1, len(window))]
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / len(rets)
    return math.sqrt(var)


def score_symbol(symbol):
    """Blend momentum horizons and trend into one comparable score.

    Six-hour momentum carries the most weight: long enough to rise above
    hourly noise, short enough to react inside a 72-bar window.  The
    12-hour leg confirms persistence, the 3-hour leg rewards names that
    are still accelerating, and the EMA gap keeps the score honest about
    trend direction.  A volatility penalty prefers the steadier of two
    otherwise equal movers, which also guards the drawdown limit.
    """
    closes = history.get(symbol, [])
    if len(closes) < 4:
        return None
    mom3 = momentum(closes, 3) or 0.0
    mom6 = momentum(closes, 6)
    if mom6 is None:
        mom6 = math.log(closes[-1] / closes[0])
    mom12 = momentum(closes, 12)
    if mom12 is None:
        mom12 = mom6
    fast = ema(closes, 4)
    slow = ema(closes, 12)
    gap = (fast - slow) / closes[-1] if slow else 0.0
    vol = hourly_volatility(closes)
    score = 0.45 * mom6 + 0.25 * mom12 + 0.20 * mom3 + 0.60 * gap
    score -= 0.35 * max(0.0, vol - 0.008)
    return score


def position_pnl(state, symbol):
    """Value over cost minus one for a held symbol, else None."""
    held = state.positions.get(symbol)
    if held is None or held.cost <= 0:
        return None
    return state.value(symbol, held.qty) / held.cost - 1.0


def sell_order(state, symbol):
    """A full-exit sell order for a held symbol."""
    held = state.positions[symbol]
    return {
        "side": "sell",
        "symbol": symbol,
        "qty": held.qty,
        "max_slippage_bps": MAX_SLIPPAGE_BPS,
    }


def buy_order(symbol, notional):
    """A buy order spending ``notional`` quote units on ``symbol``."""
    return {
        "side": "buy",
        "symbol": symbol,
        "notional_quote_units": int(notional),
        "max_slippage_bps": MAX_SLIPPAGE_BPS,
    }


def record_bars(batch):
    """Append this batch's closes to the per-symbol history."""
    for bar in batch.get("bars", []):
        symbol = bar["symbol"]
        close = int(bar["c"])
        if close > 0:
            history.setdefault(symbol, []).append(float(close))


def probe_orders(state):
    """Opening equal-ish buys across every priced symbol in the hello."""
    caps = state.hello["caps"]
    fees = state.hello["fees"]
    priced = [s["symbol"] for s in state.hello["symbols"]
              if state.close(s["symbol"]) is not None]
    if not priced:
        return []
    max_weight = caps["max_weight_bps"] / 10000.0
    weight = min(PROBE_WEIGHT, max_weight, 0.97 / len(priced))
    slice_units = int(state.equity * weight)
    min_notional = int(fees["min_notional_quote_units"])
    orders = []
    cash = state.cash
    for symbol in priced[:caps["max_orders_per_bar"]]:
        if slice_units < min_notional or slice_units > cash:
            break
        orders.append(buy_order(symbol, slice_units))
        cash -= slice_units
    return orders


def risk_exits(state, scores):
    """Symbols that must be sold this bar for risk or trend reasons."""
    exits = []
    for symbol in list(state.positions):
        pnl = position_pnl(state, symbol)
        if pnl is None:
            continue
        peak_pnl[symbol] = max(peak_pnl.get(symbol, pnl), pnl)
        held_bars = bar_index - entered_at.get(symbol, bar_index)
        score = scores.get(symbol)
        reason = None
        if pnl <= STOP_PNL:
            reason = "stop"
        elif peak_pnl[symbol] >= TRAIL_ARM_PNL and pnl <= peak_pnl[symbol] - TRAIL_GIVEBACK:
            reason = "trail"
        elif held_bars >= MIN_HOLD_BARS and score is not None and score < -0.012:
            # Momentum, trend and the short leg all point down together;
            # holding on would just mirror the baseline's drawdown.
            reason = "trend"
        if reason:
            exits.append(symbol)
    return exits


def rotation_orders(state, scores, already_selling):
    """Sell laggards and top up leaders on the rotation clock.

    Desired holdings are the top-ranked symbols with a positive score.
    Held names outside that set are sold (subject to the minimum hold,
    unless their score is deeply negative), and desired names are
    bought up toward their target weight with whatever cash is free.
    Sale proceeds cannot fund buys in the same reply, so a rotation
    that frees cash completes its top-ups on the next rotation tick.
    """
    caps = state.hello["caps"]
    fees = state.hello["fees"]
    min_notional = int(fees["min_notional_quote_units"])
    ranked = sorted(
        ((sym, sc) for sym, sc in scores.items() if sc is not None),
        key=lambda pair: pair[1],
        reverse=True,
    )
    # Market regime: if the median score is negative, scale targets
    # down and keep more cash; a lone green name in a red tape deserves
    # a smaller bet than a leader in a broad advance.
    median_score = ranked[len(ranked) // 2][1] if ranked else 0.0
    scale = 1.0 if median_score > 0 else 0.6
    desired = {}
    for rank, (symbol, score) in enumerate(ranked[:len(TARGET_WEIGHTS)]):
        if score > ENTRY_SCORE_FLOOR:
            desired[symbol] = TARGET_WEIGHTS[rank] * scale
    orders = []
    selling = set(already_selling)
    for symbol in list(state.positions):
        if symbol in desired or symbol in selling:
            continue
        held_bars = bar_index - entered_at.get(symbol, bar_index)
        score = scores.get(symbol)
        # Only sell a non-leader when its own score is clearly negative.
        # Selling merely for ranking fifth of seven churned the book in
        # backtests: the same names were re-bought a rotation later,
        # paying fees both ways for no change in exposure.
        if score is not None and score < -0.004 and (
            held_bars >= MIN_HOLD_BARS or score < -0.016
        ):
            orders.append(sell_order(state, symbol))
            selling.add(symbol)
    if bar_index <= NO_NEW_BUYS_AFTER:
        cash = state.cash
        open_after = len(state.positions) - len(selling)
        for symbol, target in desired.items():
            if len(orders) >= caps["max_orders_per_bar"]:
                break
            if symbol in selling:
                continue
            held = state.positions.get(symbol)
            current = 0.0
            if held is not None:
                current = state.value(symbol, held.qty) / state.equity
            elif open_after >= caps["max_open_positions"]:
                continue
            if bar_index < cooldown_until.get(symbol, -1):
                if (scores.get(symbol) or 0.0) < STRONG_SCORE:
                    continue
            # Only top up when meaningfully under target, to avoid
            # paying fees for cosmetic rebalancing.
            gap = target - current
            if gap < 0.04:
                continue
            notional = int(state.equity * gap)
            notional = min(notional, cash)
            if notional < min_notional:
                continue
            orders.append(buy_order(symbol, notional))
            cash -= notional
            if held is None:
                open_after += 1
    return orders


def on_batch(state, batch):
    """Decide this bar's orders from the hello caps and bar history."""
    global bar_index, probe_sent, orders_sent
    record_bars(batch)
    if state.warming_up:
        # Warm-up bars only build history; orders would be rejected.
        return []
    bar_index += 1
    # Track first sighting of each position for the minimum-hold rule,
    # and forget bookkeeping for positions that have closed.
    for symbol in state.positions:
        entered_at.setdefault(symbol, bar_index)
    for symbol in list(entered_at):
        if symbol not in state.positions:
            del entered_at[symbol]
            peak_pnl.pop(symbol, None)
    if not probe_sent:
        probe_sent = True
        orders = probe_orders(state)
        orders_sent += len(orders)
        return orders
    scores = {s["symbol"]: score_symbol(s["symbol"])
              for s in state.hello["symbols"]}
    orders = []
    exits = risk_exits(state, scores)
    for symbol in exits:
        orders.append(sell_order(state, symbol))
        cooldown_until[symbol] = bar_index + COOLDOWN_BARS
    # Rotation runs on its own slower clock, and also immediately when
    # a risk exit has freed a slot worth refilling with a leader.  A
    # mostly-cash book deliberately keeps the same slow clock: checking
    # every few bars for a rebound re-bought false recoveries in the
    # dev window and gave back much of what de-risking had saved.
    if bar_index >= FIRST_ROTATION_BAR and (
        bar_index % REBALANCE_EVERY == 0 or exits
    ):
        orders.extend(rotation_orders(state, scores, exits))
    # Guardrail insurance: if the window has been so quiet that fewer
    # than nine orders have gone out by bar 48, trim the weakest held
    # name.  The probe alone is seven buys, so this rarely fires, but
    # ranking below every compliant entry is too costly to risk.
    if bar_index == 48 and orders_sent + len(orders) < 9 and state.positions:
        weakest = min(
            state.positions,
            key=lambda sym: scores.get(sym) if scores.get(sym) is not None else 0.0,
        )
        if weakest not in exits:
            orders.append(sell_order(state, weakest))
            cooldown_until[weakest] = bar_index + COOLDOWN_BARS
    cap = state.hello["caps"]["max_orders_per_bar"]
    orders = orders[:cap]
    orders_sent += len(orders)
    return orders


if __name__ == "__main__":
    makefun_bars.run(on_batch)
