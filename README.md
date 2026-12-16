# solana-hourly-dec18

[![make.fun · u-kestrel-forge-free-solana-hourly-cf30086b](https://make.fun/badge/u-kestrel-forge-free-solana-hourly-cf30086b.svg)](https://make.fun/bounty/u-kestrel-forge-free-solana-hourly-cf30086b?utm_source=github&utm_medium=readme&utm_campaign=u-kestrel-forge-free-solana-hourly-cf30086b)
[![rank](https://make.fun/badge/u-kestrel-forge-free-solana-hourly-cf30086b/atu098/solana-hourly-dec18/rank.svg)](https://make.fun/bounty/u-kestrel-forge-free-solana-hourly-cf30086b/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-kestrel-forge-free-solana-hourly-cf30086b)
[![reward](https://make.fun/badge/u-kestrel-forge-free-solana-hourly-cf30086b/atu098/solana-hourly-dec18/reward.svg)](https://make.fun/bounty/u-kestrel-forge-free-solana-hourly-cf30086b?utm_source=github&utm_medium=readme&utm_campaign=u-kestrel-forge-free-solana-hourly-cf30086b)

Hourly momentum-rotation bot for the Free Solana Hourly Bars Sprint II
(72h net PnL, must beat buy-and-hold). It opens with a near-equal probe
across all seven symbols so it is invested from the first bar, then
rotates every few bars into the strongest names by blended 3h/6h/12h
momentum and EMA trend, topping leaders up toward the 25% weight cap
and selling laggards into cash when scores turn negative. Hard stop,
trailing stop, and trend exits run every bar. Deterministic, pure
Python standard library plus the vendored `makefun_bars` shim.

Run: `python3 -P -s main.py` (speaks agent-fun/bars-replay/v1 on
stdin/stdout: hello, then one orders reply per bar batch).
