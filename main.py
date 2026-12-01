#!/usr/bin/env python3
"""btc-scalp-bot: a 1-minute cbBTC scalp bot for make.fun btc-race-4h-20261201-1000.

Strategy (long only, $1,000 paper USDC, 1-minute bars, fills at next bar's open):
  - Core ($600 in 3 x $200 tranches): rides the window's slow drift. It is
    bought only once the trend gate opens (close above EMA(21) and the
    60-bar return above +100 bps), so a falling window does not trap the
    core at the top; later tranches buy on dip edges, the rest at bar 200
    if the gate is still open. Each tranche is sent as 2 x $100 orders, so
    the core alone contributes 6 filled trades toward the 20-trade bar.
  - Tactical $100 slices (up to 4 at once), each a small trade that also
    keeps the trade count above the race guardrail (20 trades per 240 bars):
      * dip: buy a 5-bar dip of 25 bps or a 15-bar dip of 30 bps
        (edge-triggered, one slice per dip episode). Exit at +80 bps,
        -30 bps, or after 60 bars.
      * xA: buy on an EMA(8)-over-EMA(21) cross up. Exit by timeout only,
        after 120 bars (no take-profit, no stop, no cross-down exit: a
        cross-down exit whipsaws, and the 120-bar hold captures the
        cross's full drift; the slice is a trend rider, not a scalp).
      * hold: buy a 15-bar dip of 60 bps, but only while the 60-bar
        return is positive (an uptrend dip, not a falling knife). Exit at
        +150 bps, -100 bps, or after 120 bars. Deep dips in an uptrend
        recover most strongly.
      * pace: if the filled-trade count falls behind the 22-per-240-bars
        pace by more than 1 trade, buy a fast slice when the close dips
        5 bps below EMA(5) and sell it on a 5 bps bounce above EMA(5)
        (or +10 / -8 bps, or after 2 bars). The 2-bar timeout keeps the
        filler cheap: it exits before adverse drift can eat it. This
        only fires in quiet windows, where the other signals are silent,
        so it guards the 20-trade minimum.
  - Every order caps slippage at 100 bps. All tactical trades are $100
    (the minimum notional), which keeps price impact near 1.3 bps a side
    on this pool.
  - No wall clock, no randomness, no network, no files outside the repo:
    every decision is a pure function of the bars seen so far, so two runs
    on the same data produce the same orders.

The bot is written against the kit SDK (vendor/makefun_bars.py), which owns
the wire protocol (agent-fun/bars-replay/v1).
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOL = "CBBTC"
# Core position, bought in $200 tranches once the trend gate opens.
CORE_TRANCHE_UNITS = 200_000_000  # $200
CORE_TRANCHES = 3
CORE_FALLBACK_BAR = 200
# Trend gate: close above EMA(21) and 60-bar return above this (bps).
GATE_RET60_BPS = 100
# One tactical slice, the minimum notional.
SLICE_UNITS = 100_000_000  # $100
# What a slice exit sells for: $100.10, not exactly $100. The harness
# rejects a sell whose value at the decision bar's close is under the $100
# minimum notional (below_min_notional), and the integer floor in qty_for
# makes an exact-$100 target land a hair under it. The extra $0.10 is a
# rounding cushion.
SLICE_SELL_UNITS = 100_100_000  # $100.10
MAX_SLICES = 4
MAX_SLIPPAGE_BPS = 100

# Dip slice: 5-bar / 15-bar return thresholds (bps), take-profit / stop-loss / timeout.
DIP5_BPS = 25
DIP15_BPS = 30
DIP_TP_BPS = 80
DIP_SL_BPS = 30
DIP_TIMEOUT_BARS = 60
# Cross slices: EMA spans, take-profit / stop-loss / timeout.
XA_FAST = 8
XA_SLOW = 21
XB_FAST = 5
XB_SLOW = 15
X_TP_BPS = 10000
X_SL_BPS = 10000
X_TIMEOUT_BARS = 120
# Hold slice: 15-bar dip that buys only while the 60-bar return is
# positive (an uptrend dip, not a falling knife); exits on a big recovery,
# a 100 bps stop, or after 120 bars.
HOLD_DIP_BPS = 60
HOLD_TP_BPS = 150
HOLD_SL_BPS = 100
HOLD_TIMEOUT_BARS = 120
# Pace guardrail: target trades per 240 bars, catch up when behind by more than this.
PACE_TARGET = 22
PACE_WINDOW = 240
PACE_SLACK = 1
# Pace slice: buy 5 bps below EMA(5), sell 5 bps above it (or TP/SL/timeout).
PACE_BAND_BPS = 5
PACE_TP_BPS = 10
PACE_SL_BPS = 8
PACE_TIMEOUT_BARS = 2


class Ema:
    """One EMA: the closes seen until it starts, then its value."""

    def __init__(self, span):
        self.span = span
        self.warm = []
        self.value = None

    def step(self, close):
        if self.value is not None:
            self.value += (2.0 / (self.span + 1)) * (close - self.value)
            return
        self.warm.append(close)
        if len(self.warm) == self.span:
            self.value = sum(self.warm) / self.span


class Slice:
    __slots__ = ("kind", "entry", "i")

    def __init__(self, kind, entry, i):
        self.kind = kind
        # Close (USDC, float) of the bar the slice was decided on.
        self.entry = entry
        # Batch index (absolute) the slice was decided on.
        self.i = i


class Bot:
    def __init__(self):
        self.closes = []
        self.emas = {span: Ema(span) for span in (XA_FAST, XA_SLOW, XB_FAST, XB_SLOW)}
        self.prev_gap = {}
        self.prev_dip = False
        self.core_bought = False
        self.core_tranches = 0
        self.pending_core_qty_before = None
        self.slices = []
        self.trades_sent = 0
        self.start_seq = None

    def trend_gate(self, c):
        """True when the trend is strong enough to buy the core: close above
        EMA(21) and the 60-bar return above GATE_RET60_BPS."""
        n = len(self.closes)
        ema21 = self.emas[XA_SLOW]
        return (n > 60 and ema21.value is not None and c > ema21.value
                and (c / self.closes[n - 61] - 1) * 10000 > GATE_RET60_BPS)

    def uptrend(self):
        """True when the 60-bar return is positive: the window is drifting up,
        so mean-reversion slices (dip / cross / hold) are allowed. In a
        downtrend only the pace filler trades, at the cheapest cost, because
        every signal slice loses money there."""
        n = len(self.closes)
        return n > 60 and (self.closes[n - 1] / self.closes[n - 61] - 1) * 10000 > 0

    def cross(self, fast, slow):
        """Cross up / down of EMA(fast) over EMA(slow) on this bar."""
        f = self.emas[fast]
        s = self.emas[slow]
        if f.value is None or s.value is None:
            return False, False
        gap = f.value - s.value
        key = (fast, slow)
        prev = self.prev_gap.get(key)
        self.prev_gap[key] = gap
        return (prev is not None and gap > 0 and prev <= 0,
                prev is not None and gap < 0 and prev >= 0)

    @staticmethod
    def qty_for(amount, close_raw):
        """Quantity of CBBTC worth `amount` quote units at `close_raw` (a u64 price string)."""
        return amount * 10 ** 13 // (int(close_raw) * 10 ** 6)

    def buy_chunks(self, orders, amount):
        """Append buy orders for `amount`, split into $100 chunks (the minimum
        notional): each chunk's fill counts as a trade, at the same total cost
        as one order, since fills at one open share the pool."""
        remaining = amount
        while remaining >= SLICE_UNITS:
            orders.append({"side": "buy", "symbol": SYMBOL,
                           "notional_quote_units": SLICE_UNITS,
                           "max_slippage_bps": MAX_SLIPPAGE_BPS})
            self.trades_sent += 1
            remaining -= SLICE_UNITS

    def on_batch(self, state, batch):
        bar = None
        for b in batch["bars"]:
            if b["symbol"] == SYMBOL:
                bar = b
                break
        # Confirm the core buy filled (positions grew since the buy was decided).
        if self.pending_core_qty_before is not None:
            held = state.positions.get(SYMBOL)
            if held is not None and held.qty > self.pending_core_qty_before:
                self.core_bought = True
            self.pending_core_qty_before = None
        if self.start_seq is None:
            self.start_seq = batch["seq"]
        # A gap minute (no bar for CBBTC): nothing new to decide on.
        if bar is None:
            return []
        if state.warming_up:
            # Still feed the indicators from warm-up bars, but send no order.
            c = int(bar["c"]) / 1e5
            self.closes.append(c)
            for e in self.emas.values():
                e.step(c)
            return []
        c = int(bar["c"]) / 1e5
        self.closes.append(c)
        for e in self.emas.values():
            e.step(c)
        n = len(self.closes)
        i = batch["seq"]
        orders = []

        # --- signals ---
        dip_on = False
        if n > 5 and (c / self.closes[n - 6] - 1) * 10000 <= -DIP5_BPS:
            dip_on = True
        if n > 15 and (c / self.closes[n - 16] - 1) * 10000 <= -DIP15_BPS:
            dip_on = True
        dip_edge = dip_on and not self.prev_dip
        self.prev_dip = dip_on
        cross_a_up, cross_a_down = self.cross(XA_FAST, XA_SLOW)
        ema5 = self.emas[XB_FAST]

        # Core: first $200 tranche once the trend gate opens.
        if not self.core_bought and self.pending_core_qty_before is None:
            if self.trend_gate(c):
                amt = CORE_TRANCHE_UNITS if CORE_TRANCHE_UNITS < state.cash else state.cash
                if amt >= 100_000_000:
                    held = state.positions.get(SYMBOL)
                    self.pending_core_qty_before = 0 if held is None else held.qty
                    self.buy_chunks(orders, amt)
                    self.core_tranches += 1
                return orders
            # Gate closed: fall through to the slices, so it still trades.

        # --- exits (sells first) ---
        still_open = []
        sold_qty = 0  # qty already committed to sell in this reply
        for sl in self.slices:
            gain_bps = (c / sl.entry - 1) * 10000
            exit_it = False
            if sl.kind == "dip":
                if gain_bps >= DIP_TP_BPS or gain_bps <= -DIP_SL_BPS or i - sl.i >= DIP_TIMEOUT_BARS:
                    exit_it = True
            elif sl.kind == "hold":
                if (gain_bps >= HOLD_TP_BPS or gain_bps <= -HOLD_SL_BPS
                        or i - sl.i >= HOLD_TIMEOUT_BARS):
                    exit_it = True
            elif sl.kind == "pace":
                if ((ema5.value is not None and c >= ema5.value * (1 + PACE_BAND_BPS / 10000))
                        or gain_bps >= PACE_TP_BPS or gain_bps <= -PACE_SL_BPS
                        or i - sl.i >= PACE_TIMEOUT_BARS):
                    exit_it = True
            else:
                if gain_bps >= X_TP_BPS or gain_bps <= -X_SL_BPS or i - sl.i >= X_TIMEOUT_BARS:
                    exit_it = True
            if exit_it:
                held = state.positions.get(SYMBOL)
                held_qty = 0 if held is None else held.qty
                sell_qty = self.qty_for(SLICE_SELL_UNITS, bar["c"])
                if sell_qty > held_qty - sold_qty:
                    sell_qty = held_qty - sold_qty
                if sell_qty > 0:
                    orders.append({"side": "sell", "symbol": SYMBOL, "qty": sell_qty,
                                   "max_slippage_bps": MAX_SLIPPAGE_BPS})
                    sold_qty += sell_qty
                    self.trades_sent += 1
            else:
                still_open.append(sl)
        self.slices = still_open

        # --- core tranches: $200 on a dip edge while tranches remain; the rest
        # at bar 200 if the trend gate is still open.
        # (j = bars since the window start.)
        j = i - (self.start_seq or 0) - state.warmup_bars
        tranche_amt = 0
        if self.core_bought and self.core_tranches < CORE_TRANCHES:
            remaining = CORE_TRANCHES - self.core_tranches
            fallback_due = j == CORE_FALLBACK_BAR and self.trend_gate(c)
            if dip_edge or fallback_due:
                amt = CORE_TRANCHE_UNITS * remaining if fallback_due else CORE_TRANCHE_UNITS
                if state.cash >= amt:
                    held = state.positions.get(SYMBOL)
                    self.pending_core_qty_before = 0 if held is None else held.qty
                    self.buy_chunks(orders, amt)
                    self.core_tranches += remaining if fallback_due else 1
                    tranche_amt = amt

        # --- entries (one slice per bar, by priority) ---
        # When the trade count is behind pace, the pace filler goes first:
        # it is the only entry that can always fire, so it guarantees the
        # 20-trade bar. Otherwise signals go first (dip, cross, hold).
        if len(self.slices) < MAX_SLICES and state.cash - tranche_amt >= SLICE_UNITS:
            # Pace: trades per 240-bar window, counted from the window's first batch.
            expected = ((j + 1) * PACE_TARGET) / PACE_WINDOW
            behind = self.trades_sent < expected - PACE_SLACK
            pace_on = ema5.value is not None and c <= ema5.value * (1 - PACE_BAND_BPS / 10000)
            if behind and pace_on:
                orders.append({"side": "buy", "symbol": SYMBOL,
                               "notional_quote_units": SLICE_UNITS,
                               "max_slippage_bps": MAX_SLIPPAGE_BPS})
                self.slices.append(Slice("pace", c, i))
                self.trades_sent += 1
            elif dip_edge and self.uptrend():
                orders.append({"side": "buy", "symbol": SYMBOL,
                               "notional_quote_units": SLICE_UNITS,
                               "max_slippage_bps": MAX_SLIPPAGE_BPS})
                self.slices.append(Slice("dip", c, i))
                self.trades_sent += 1
            elif cross_a_up and self.uptrend():
                orders.append({"side": "buy", "symbol": SYMBOL,
                               "notional_quote_units": SLICE_UNITS,
                               "max_slippage_bps": MAX_SLIPPAGE_BPS})
                self.slices.append(Slice("xA", c, i))
                self.trades_sent += 1
            elif (n > 15 and (c / self.closes[n - 16] - 1) * 10000 <= -HOLD_DIP_BPS
                    and n > 60 and (c / self.closes[n - 61] - 1) * 10000 > 0):
                orders.append({"side": "buy", "symbol": SYMBOL,
                               "notional_quote_units": SLICE_UNITS,
                               "max_slippage_bps": MAX_SLIPPAGE_BPS})
                self.slices.append(Slice("hold", c, i))
                self.trades_sent += 1
        return orders


makefun_bars.run(Bot().on_batch)
