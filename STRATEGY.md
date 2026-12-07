# Strategy: Selective Multi-Horizon Trend Follower with Cross-Asset Regime Filter (v2)

## Core Thesis

On `btc-ledger/v1`, every trade pays a **0.30% fee** (0.60% round-trip plus next-open execution gap) and the ranking score is:

```
score = final_BTC * (1 - worst_drawdown)
```

Because ETH/BTC, SOL/BTC, and RAY/BTC are 15-minute DEX pool ratios with average candle bodies of only ~21–35 bps and pairwise return correlations of **0.80–0.89**, they are driven primarily by a single **alt-vs-BTC common factor**. Frequent trading bleeds equity to fees and compounds drawdowns (the 1-bar momentum baseline executes 440 trades, pays 0.232 BTC in fees, and scores 0.6209), while isolated single-asset pops against a flat or declining common factor are predominantly false breakouts.

The bot therefore defaults to **BTC cash** (zero drawdown during chop or alt selloffs) and enters an asset only when **both** per-asset trend quality and **3-asset cross-asset regime breadth** confirm a sustained, directional alt-vs-BTC breakout large enough to clear round-trip costs.

## Accounting & Execution Tracking

The bot maintains an exact integer shadow ledger in pBTC (`10^-12` BTC) and `10^-12` asset units, mirroring the harness's `LedgerEngine`:

- Pending orders are tracked per asset and settled at the asset's next candle open only when `t == t_decided + 15 min`; missing candles (for an asset or an entire BTC step) expire pending orders and reset any pending safety-valve state cleanly.
- Input parsing validates UTF-8 decoding, JSON structure, non-empty string asset names, JS-safe integer timestamps (`0 <= t <= 2^53 - 1`), and positive ASCII decimal price strings (`<= 20` digits); any malformed line safely emits `{"action":"hold"}` without crashing or writing to `stderr`.
- All balance, equity, fee (`9970 / 10000`), and order-sizing arithmetic uses exact Python integers. Floats are used strictly for technical indicators.
- Available BTC reserves pending buy amounts with a conservative 0.5% margin against cross-asset fill-timing differences to prevent `insufficient_btc` rejections.

## Indicators (Per Asset & Cross-Asset)

Because BTC-quoted candle `high`/`low` are widened cross-ratios (`asset_high / btc_low` and `asset_low / btc_high`, typically 3–5x wider than actual candle bodies), volatility and efficiency are computed from **close-to-close log returns** (gap-scaled by `1 / sqrt(gap_bars)` if candles are missing):

1. **Multi-horizon log-return momentum** (tuned via walk-forward sweep in v2):
   - Fast: **10 bars** (2.5h)
   - Medium: **24 bars** (6h)
   - Slow: **48 bars** (12h; falls back to medium until 48 bars exist)
2. **EMA trend structure**: Fast EMA (**10 bars**) and Slow EMA (**28 bars**).
3. **Kaufman Efficiency Ratio (ER, 16 bars / 4h)**:
   `ER = |log(c_t / c_{t-16})| / sum(|log(c_i / c_{i-1})|)`
   Measures net directional movement relative to total path length (`0` = pure chop, `1` = straight trend).
4. **Realized bar volatility (16 bars / 4h)**: Mean absolute close-to-close log return.
5. **Donchian breakout high (24 bars / 6h)**: Highest close over the prior 24 bars, preventing entries on weak dead-cat bounces inside downtrends.
6. **Cross-asset common-factor regime filter (new in v2)**:
   Across all active universe assets (`ETH`, `SOL`, `RAY`, excluding any asset stale by >4 steps) using strictly causal closes, computes the **cross-asset median 48-bar (12h) log return** and **cross-asset median 24-bar (6h) log return**.

## Entry Rules

After a 25-bar (6.25h) warmup, the bot buys **30% of total holdings** (`{"action":"buy","pct":30}`, scaled down to `>= 20` only if available BTC is tighter) when **all** of the following hold:

- Asset is not currently held (no pyramiding into existing or losing positions) and cooldown has expired.
- Open + pending buy positions `< 3`.
- **Volatility gate**: realized bar volatility `<= 1.2%` (skips extreme whipsaw chop).
- **Efficiency filter**: `ER >= 0.35`.
- **Multi-horizon momentum alignment**: 2.5h return `>= +0.5%`, 6h return `>= +1.0%` (clears 0.6% round-trip fee hurdle), 12h return `>= 0.0%`, and `close > EMA(10) > EMA(28)`.
- **Volatility-normalized trend strength**: `z_med = r_24 / (bar_vol * sqrt(24)) >= 1.0`.
- **Breakout confirmation**: `close >= 0.998 * max_close(prior 24 bars)`.
- **3-asset common-factor regime gate**:
  - Cross-asset median 12h (48-bar) return `>= 0.0%` (requires at least 2 of 3 assets in non-negative 12h trend; strictly blocks entries when all three 48-bar slopes are negative), AND
  - Cross-asset median 6h (24-bar) return `>= +0.4%` (+40 bps; requires broad alt-vs-BTC momentum confirmation, filtering isolated false breakouts in choppy and bear markets).

## Exit Rules & Risk Controls

When holding an asset, the bot emits a full exit (`{"action":"sell","pct":100}`) if any of the following trigger (active regardless of the regime filter):

1. **Volatility-scaled hard stop-loss**: `close <= entry_open * (1 - clamp(4.0 * bar_vol, 1.0%, 2.0%))`.
2. **Volatility-scaled trailing stop**: `close <= peak_close * (1 - clamp(5.5 * bar_vol, 1.4%, 2.8%))` to lock in trend gains and protect the equity peak against drawdown penalties.
3. **Trend reversal exit**: After at least 2 bars held, `r_10 < 0`, `close < EMA(10)`, and `EMA(10) < EMA(28)`.

After any exit fills, the asset enters a **6-bar (1.5h) cooldown** to prevent immediate chop re-entry.

## Minimum-Trade Compliance Safety Valve

The competition requires at least 1 filled trade of the bot's own (0-trade entries rank below every entry that traded). If no trade has filled by step 278 of a 288-step window (e.g., during a monotonic alt bear market), the bot bypasses the entry/regime gates to execute a minimal 20% buy (preferring ETH, the lowest-volatility asset) and closes it on the immediately following bar, incurring ~0.12% fee while preserving capital and prize eligibility. On normal trending or choppy windows this valve never activates.

## Version History

- **v1 (Round 1)**: Baseline selective multi-horizon trend follower (`8/20/40`, `EMA 8/24`, `ER >= 0.35`, Donchian 24, volatility-scaled stops/trails). Practice `grade-local` score `1.024287` (8 trades, 1.67% DD).
- **v2 (Round 2)**: Walk-forward momentum window refinement (`10/24/48`, `EMA 10/28`) + 3-asset common-factor regime filter (`median r_48 >= 0.0%`, `median r_24 >= +0.4%`). Practice `grade-local` score `1.031801` (6 trades, 1.67% DD, 0 rejections), improving H1 walk-forward performance and bear-market stress resilience with zero H2 degradation.
- **v2.1 (Round 3 — parameter freeze & hardening)**: Strategy parameters frozen at v2 after confirming walk-forward and adversarial stress stability. Added safe-integer timestamp bounds validation (`0 <= t <= 2^53 - 1`) to prevent malformed-input `OverflowError` and cleared `safety_asset` on expired/unfilled pending orders. Identical practice action log and score (`1.031801`).
