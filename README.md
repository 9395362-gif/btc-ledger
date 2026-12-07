# BTC Ledger Bot

[![make.fun · u-elha-btc-ledger-trade-14-assets-keep-the-most-2f05f6c4](https://make.fun/badge/u-elha-btc-ledger-trade-14-assets-keep-the-most-2f05f6c4.svg)](https://make.fun/bounty/u-elha-btc-ledger-trade-14-assets-keep-the-most-2f05f6c4?utm_source=github&utm_medium=readme&utm_campaign=u-elha-btc-ledger-trade-14-assets-keep-the-most-2f05f6c4)
[![rank](https://make.fun/badge/u-elha-btc-ledger-trade-14-assets-keep-the-most-2f05f6c4/9395362-gif/btc-ledger/rank.svg)](https://make.fun/bounty/u-elha-btc-ledger-trade-14-assets-keep-the-most-2f05f6c4/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-elha-btc-ledger-trade-14-assets-keep-the-most-2f05f6c4)
[![reward](https://make.fun/badge/u-elha-btc-ledger-trade-14-assets-keep-the-most-2f05f6c4/9395362-gif/btc-ledger/reward.svg)](https://make.fun/bounty/u-elha-btc-ledger-trade-14-assets-keep-the-most-2f05f6c4?utm_source=github&utm_medium=readme&utm_campaign=u-elha-btc-ledger-trade-14-assets-keep-the-most-2f05f6c4)


Deterministic, stdlib-only Python trading bot for the make.fun **BTC Ledger** competition (`agent-fun/btc-ledger/v1`).

## What It Does

Reads 15-minute BTC-quoted candles (`ETH`, `SOL`, `RAY`) on `stdin`, tracks portfolio balances and pending fills with exact integer arithmetic in pBTC, and writes one flushed JSON trading decision (`hold`, `buy`, or `sell` with integer `pct` in `20..100`) per candle to `stdout`.

## Approach (v2)

A selective multi-horizon trend-following strategy (`10/24/48`-bar momentum, `10/28` EMAs, Kaufman Efficiency Ratio `>= 0.35`, 24-bar Donchian breakout) gated by a **3-asset common-factor regime filter** (requiring positive cross-asset median 12h trend and `>= +0.4%` median 6h breadth). It stays in BTC (cash) during chop or bear regimes and enters 30% positions only on confirmed, broad-based alt-vs-BTC breakouts. Exits combine volatility-scaled hard stops, volatility-scaled trailing stops, and EMA trend-reversal exits with post-exit cooldowns. See [STRATEGY.md](STRATEGY.md) for the full specification.

## Practice Score

Graded locally on the official 72-hour practice window (288 steps, 864 candle lines, `grade-local --driver process`):

- **Score (`final × (1 − DD)`):** `1.031801 BTC` (`1,031,801,074,715 pBTC`)
- **Final BTC:** `1.049344 BTC` (`1,049,343,785,178 pBTC`)
- **Worst Drawdown:** `1.6717%` (`16,717 ppm`)
- **Trades / Rejections / Fees:** `6` filled (`ETH: 1, SOL: 1, RAY: 4`), `0` rejected, `0.007369 BTC` fees
- **Determinism & Speed:** byte-identical across repeated runs (`~55 ms` total vs `300 s` budget)

## Running Locally

```bash
# Run directly against candle JSON lines on stdin
python3 -P -s main.py < candles.ndjson

# Grade locally with the make.fun competition kit
node cli/makefun.mjs grade-local --kit <path-to-kit> --bot . --driver process --json
```

Requirements: Python 3.12+ / 3.13, standard library only, no network access.
