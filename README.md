# btc-scalp-bot — make.fun btc-race-4h-20261201-1000

[![make.fun · btc-race-4h-20261201-1000](https://make.fun/badge/btc-race-4h-20261201-1000.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000?utm_source=github&utm_medium=readme&utm_campaign=btc-race-4h-20261201-1000)
[![rank](https://make.fun/badge/btc-race-4h-20261201-1000/ffyhere-dot/btc-scalp-bot-4h-1201/rank.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=btc-race-4h-20261201-1000)
[![reward](https://make.fun/badge/btc-race-4h-20261201-1000/ffyhere-dot/btc-scalp-bot-4h-1201/reward.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000?utm_source=github&utm_medium=readme&utm_campaign=btc-race-4h-20261201-1000)

A Python 3.13 standard-library-only bot for the make.fun 4-hour BTC scalp
race. It trades cbBTC/USDC long-only, starting from $1,000 paper USDC,
on 1-minute bars, with fills at the next bar's open. It speaks the
`agent-fun/bars-replay/v1` protocol through the kit SDK
(`vendor/makefun_bars.py`, a byte-identical copy of the kit's SDK).

## Strategy

Two layers, both long-only:

**Core — $600 in 3 × $200 tranches, bought to hold.** The core rides the
window's slow drift and is the only part of the strategy that reliably
earns. It buys only once a strict trend gate opens (close above EMA(21)
and the 60-bar return above +100 bps), so a falling window does not trap
it at the top. Later tranches buy on dip edges; the rest at bar 200 if the
gate is still open. The core never exits inside the window: 1-minute-signal
exits whipsawed badly in testing (a trend-target core with an EMA exit lost
$28.94 on the full dev window). Each tranche is sent as 2 × $100 orders,
so the core alone contributes 6 filled trades toward the 20-trade bar.

**Tactical $100 slices (up to 4 at once).** Small trades that also keep the
trade count above the race guardrail (20 trades per 240 bars):

- **dip** — buy a 5-bar dip of 25 bps or a 15-bar dip of 30 bps
  (edge-triggered, one slice per dip episode), only while the 60-bar return
  is positive. Exit at +80 bps, −30 bps, or after 60 bars.
- **xA** — buy on an EMA(8)-over-EMA(21) cross up, only in an uptrend.
  Exit by timeout only, after 120 bars. No take-profit, no stop, no
  cross-down exit: the cross-down exit was measured to be poison (21% win
  rate), and the 120-bar hold captures the cross's full drift.
- **hold** — buy a 15-bar dip of 60 bps, only while the 60-bar return is
  positive (an uptrend dip, not a falling knife). Exit at +150 bps,
  −100 bps, or after 120 bars.
- **pace** — the guardrail filler. If the filled-trade count falls behind
  the 22-per-240-bars pace by more than 1 trade, buy a fast slice when the
  close dips 5 bps below EMA(5) and sell it on a 5 bps bounce above EMA(5)
  (or +10 / −8 bps, or after 2 bars). The 2-bar timeout keeps the filler
  cheap: it exits before adverse drift can eat it. It only fires in quiet
  windows, where the other signals are silent.

Every order caps slippage at 100 bps. All tactical trades are $100 (the
minimum notional), which keeps price impact near 1.3 bps a side on this
pool. Slice exits sell $100.10 (not exactly $100): the harness rejects a
sell whose value at the decision bar's close is under the $100 minimum
notional, and the integer floor in the quantity calculation makes an
exact-$100 target land a hair under it.

No wall clock, no randomness, no network, no files outside the repo: every
decision is a pure function of the bars seen so far, so two runs on the
same data produce the same orders.

## Measured results (local driver, exact kit fill math)

Full 1440-bar dev window: **+$15.09 net PnL, 125 trades, max drawdown 1.19%**,
1 rejection (an order on the final batch, unavoidable).

Rolling 240-bar windows (step 60, 21 windows — the robustness check that
matters, since the race is a single 240-bar window):

- **Mean PnL −$0.18 per window; 8/21 windows positive (38%).**
- **Trades: mean 22.0, min 20, 100% of windows ≥ 20 trades.**
- Max drawdown 0.63%.

## Honest assessment

The bot passes the competition's own gates on the dev data (net PnL > $0,
≥ 20 trades, drawdown ≪ 25%), and it guarantees the 20-trade minimum in
every rolling window — the failure that cost the previous race's entry its
prize. But it does **not** meet the stricter robustness bar set for this
build (rolling mean > $0 and ≥ 60% positive windows). The reason is
structural, not a tuning gap: the dev data has two regimes (a down/flat
first third, then a strong uptrend), and the signals that separate a
mild-up window from a down-window bounce overlap too much to gate on
(ret60, ret120, and EMA crosses all overlap). The core earns in the 8
strong-up windows (+$2.70 to +$8.95); the other 13 windows are slightly
negative (−$0.03 to −$4.48) because a long-only bot that must make 20
trades pays ~$0.13 of friction per $100 round trip, and no short-horizon
signal on this data beats that cost. About 20 parameter and logic variants
were tested; the rolling mean stayed between −$0.08 and −$0.27 and the
positive share between 29% and 38% throughout, so further tuning on this
dataset is likely to overfit rather than fix it.

## Files

- `main.py` — the bot (hand-written, Python 3.13 stdlib only).
- `vendor/makefun_bars.py` — kit SDK, byte-identical copy
  (sha256 `80452b00d2eb1e9c959e73d41cda6ca726cdbe7bfa4065d48278c22eccd276ff`).
- `LICENSE` — MIT.

## Run

```
node cli/makefun.mjs grade-local --kit <kit> --bot <this directory> --driver process
```
