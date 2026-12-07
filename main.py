"""Selective multi-horizon trend-following bot for make.fun btc-ledger/v1.

Protocol (agent-fun/btc-ledger/v1):
  - Reads one closed 15-minute candle JSON line at a time on stdin.
  - Writes and flushes exactly one decision JSON line on stdout per candle:
      {"action":"hold"} | {"action":"buy","pct":N} | {"action":"sell","pct":N}
    where N is an integer in [20, 100] (percent of total holdings).
  - Pure Python standard library only; deterministic; exact integer accounting
    for balances, quantities, and order sizing (floats used only for indicators).
"""

import json
import math
import sys

# --- Protocol & Market Constants (exact integers) ---
STEP_MS = 15 * 60_000
PBTC_PER_BTC = 1_000_000_000_000
QTY_PER_UNIT = 1_000_000_000_000
START_PBTC = PBTC_PER_BTC
BPS = 10_000
FEE_BPS = 30
MIN_TRADE_PCT = 20
MAX_TRADE_PCT = 100
MAX_SAFE_MS = (1 << 53) - 1
HOLD = {"action": "hold"}

# Canonical universe ordering for gap-rejection detection within a step
UNIVERSE_ORDER = {"ETH": 0, "SOL": 1, "RAY": 2}

# --- Strategy Parameters (Round 2 v2) ---
W_FAST = 10             # 2.5h momentum horizon
W_MED = 24              # 6h momentum horizon
W_SLOW = 48             # 12h trend horizon (used once available)
EMA_FAST = 10           # 2.5h fast EMA
EMA_SLOW = 28           # 7h slow EMA
ER_WINDOW = 16          # 4h Kaufman Efficiency Ratio window
ER_MIN = 0.35           # minimum directional efficiency (filters chop)
VOL_WINDOW = 16         # 4h close-to-close realized volatility window
MAX_BAR_VOL = 0.012     # 120 bps mean |log return| extreme chop gate
RET_FAST_MIN = 0.005    # 50 bps minimum 2.5h log return
RET_MED_MIN = 0.010     # 100 bps minimum 6h log return (clears 60 bps RT fee)
Z_MED_MIN = 1.0         # minimum volatility-normalized 6h return
BREAKOUT_WINDOW = 24    # 6h Donchian high breakout lookback
BREAKOUT_TOL = 0.002    # allow close within 20 bps of recent high

# Cross-asset common-factor regime filter (3-asset breadth gate)
REGIME_MED_SLOW_MIN = 0.0    # median 12h (48-bar) return >= 0 (skips bear common factor)
REGIME_MED_MED_MIN = 0.004   # median 6h (24-bar) return >= +40 bps (requires >=2/3 breadth)
REGIME_MAX_STALE_BARS = 4    # ignore an asset in regime median if missing >4 steps

BUY_PCT = 30            # 30% of total holdings per position
MAX_POSITIONS = 3       # at most one position per asset (no pyramiding)

STOP_MULT = 4.0         # volatility-scaled hard stop multiplier
STOP_MIN = 0.010        # 1.0% minimum stop from entry fill
STOP_MAX = 0.020        # 2.0% maximum stop from entry fill
TRAIL_MULT = 5.5        # volatility-scaled trailing stop multiplier
TRAIL_MIN = 0.014       # 1.4% minimum trail from peak close
TRAIL_MAX = 0.028       # 2.8% maximum trail from peak close
MIN_HOLD_BARS = 2       # minimum bars before trend-flip exit (stops still active)
COOLDOWN_BARS = 6       # 1.5h cooldown after exit to avoid chop re-entry

# Safety valve to guarantee >= 1 filled trade in a pure bear window
SAFETY_STEP = 278       # 1-based step count near end of 288-step window (leaves margin for <=5 gaps)
SAFETY_PCT = 20         # minimum allowed trade size (20%)


def _value(qty, price):
    return (qty * price) // QTY_PER_UNIT


def _after_fee(amount):
    return (amount * (BPS - FEE_BPS)) // BPS


def _parse_uint64_str(s):
    if not (isinstance(s, str) and 1 <= len(s) <= 20 and s.isascii() and s.isdigit()):
        return None
    val = int(s)
    return val if val > 0 else None


class TrendLedgerBot:
    """Event-driven selective trend follower with exact integer shadow ledger."""

    def __init__(self):
        # Shadow ledger (exact Python ints matching LedgerEngine)
        self.btc = START_PBTC
        self.qty = {}
        self.latest = {}
        # pending[asset] = (side, amount_int, t_decided)
        self.pending = {}
        self.current_t = None
        self.step_count = 0
        self.filled_trades = 0

        # Per-asset indicator & position state
        self.closes = {}
        self.last_t = {}
        self.abs_rets = {}
        self.ema_f = {}
        self.ema_s = {}
        self.entry_price = {}
        self.peak_price = {}
        self.bars_held = {}
        self.cooldown_left = {}
        self.safety_asset = None

    def _equity(self):
        total = self.btc
        for asset, q in self.qty.items():
            if q > 0 and asset in self.latest:
                total += _value(q, self.latest[asset])
        return total

    def _reserved_buy_btc(self):
        total = 0
        for side, amt, _ in self.pending.values():
            if side == "buy":
                total += amt
        return total

    def _expire_missed_pending(self, asset, t):
        """Drop pending orders that could not have filled due to missing candles."""
        cur_ord = UNIVERSE_ORDER.get(asset, 999)
        for other in list(self.pending.keys()):
            _, _, t_dec = self.pending[other]
            if t > t_dec + STEP_MS:
                del self.pending[other]
                if self.safety_asset == other:
                    self.safety_asset = None
            elif t == t_dec + STEP_MS and other != asset:
                other_ord = UNIVERSE_ORDER.get(other, 999)
                if other_ord < cur_ord:
                    # Earlier asset in universe order had no candle at this step.
                    del self.pending[other]
                    if self.safety_asset == other:
                        self.safety_asset = None

    def _settle_asset(self, asset, t, open_int, close_f):
        """Settle a pending order for this asset if this candle is t_dec + 15m."""
        pend = self.pending.pop(asset, None)
        if pend is None:
            return
        side, amt, t_dec = pend
        if t != t_dec + STEP_MS:
            if self.safety_asset == asset:
                self.safety_asset = None
            return
        if side == "buy":
            q = (_after_fee(amt) * QTY_PER_UNIT) // open_int
            if q > 0:
                self.btc -= amt
                self.qty[asset] += q
                self.filled_trades += 1
                open_f = float(open_int)
                self.entry_price[asset] = open_f
                self.peak_price[asset] = open_f if open_f > close_f else close_f
                self.bars_held[asset] = 0
            elif self.safety_asset == asset:
                self.safety_asset = None
        else:
            gross = _value(amt, open_int)
            net = _after_fee(gross)
            self.btc += net
            self.qty[asset] -= amt
            self.filled_trades += 1
            if self.qty[asset] <= 0:
                self.qty[asset] = 0
                self.entry_price.pop(asset, None)
                self.peak_price.pop(asset, None)
                self.bars_held[asset] = 0
                self.cooldown_left[asset] = COOLDOWN_BARS
                if self.safety_asset == asset:
                    self.safety_asset = None

    def _regime_allows_entry(self, t):
        """Require the 3-asset alt-vs-BTC common factor to confirm upward breadth.

        Because ETH/BTC, SOL/BTC, and RAY/BTC share pairwise correlations of
        0.80-0.89, isolated single-asset pops during a weak or negative common
        factor are predominantly false breakouts. Using strictly causal closes,
        require the cross-asset median 48-bar (12h) return >= 0 and median
        24-bar (6h) return >= +40 bps.
        """
        slow_rets = []
        med_rets = []
        max_stale_ms = REGIME_MAX_STALE_BARS * STEP_MS
        for a in sorted(self.closes.keys()):
            cs = self.closes[a]
            if len(cs) < 2:
                continue
            if t - self.last_t.get(a, t) > max_stale_ms:
                continue
            lb_s = W_SLOW if len(cs) > W_SLOW else len(cs) - 1
            lb_m = W_MED if len(cs) > W_MED else len(cs) - 1
            slow_rets.append(math.log(cs[-1] / cs[-1 - lb_s]))
            med_rets.append(math.log(cs[-1] / cs[-1 - lb_m]))
        if len(slow_rets) < 2:
            return True
        slow_rets.sort()
        med_rets.sort()
        mid = len(slow_rets) // 2
        return slow_rets[mid] >= REGIME_MED_SLOW_MIN and med_rets[mid] >= REGIME_MED_MED_MIN

    def _compute_buy_pct(self, target_pct):
        eq = self._equity()
        if eq <= 0:
            return None, 0
        avail = self.btc - self._reserved_buy_btc()
        # Apply 0.5% conservative margin against minor cross-asset fill drift
        avail_safe = (avail * 995) // 1000
        if avail_safe <= 0:
            return None, 0
        pct = target_pct
        want = (eq * pct) // 100
        if want > avail_safe:
            max_pct = (avail_safe * 100) // eq
            if max_pct < MIN_TRADE_PCT:
                return None, 0
            pct = max_pct if max_pct < pct else pct
            want = (eq * pct) // 100
            while want > avail_safe and pct > MIN_TRADE_PCT:
                pct -= 1
                want = (eq * pct) // 100
            if want > avail_safe or pct < MIN_TRADE_PCT:
                return None, 0
        return pct, want

    def decide_line(self, line):
        try:
            c = json.loads(line)
        except (ValueError, RecursionError):
            return HOLD
        if not isinstance(c, dict):
            return HOLD

        asset = c.get("asset")
        t = c.get("t")
        if not isinstance(asset, str) or not asset or type(t) is not int or not (0 <= t <= MAX_SAFE_MS):
            return HOLD

        open_int = _parse_uint64_str(c.get("open"))
        close_int = _parse_uint64_str(c.get("close"))
        if open_int is None or close_int is None:
            return HOLD

        if asset not in self.qty:
            self.qty[asset] = 0
            self.closes[asset] = []
            self.abs_rets[asset] = []
            self.cooldown_left[asset] = 0
            self.bars_held[asset] = 0

        if self.current_t is None or t != self.current_t:
            self.current_t = t
            self.step_count += 1

        self._expire_missed_pending(asset, t)

        close_f = float(close_int)
        self._settle_asset(asset, t, open_int, close_f)
        self.latest[asset] = close_int

        # Update indicator history (scale log-return magnitude if a candle gap occurred)
        cs = self.closes[asset]
        if cs:
            lr = math.log(close_f / cs[-1])
            dt = t - self.last_t.get(asset, t - STEP_MS)
            gap_bars = max(1, dt // STEP_MS) if dt > 0 else 1
            self.abs_rets[asset].append(abs(lr) / math.sqrt(float(gap_bars)))
            af = 2.0 / (EMA_FAST + 1.0)
            as_ = 2.0 / (EMA_SLOW + 1.0)
            self.ema_f[asset] = af * close_f + (1.0 - af) * self.ema_f[asset]
            self.ema_s[asset] = as_ * close_f + (1.0 - as_) * self.ema_s[asset]
        else:
            self.ema_f[asset] = close_f
            self.ema_s[asset] = close_f
        cs.append(close_f)
        self.last_t[asset] = t

        n = len(cs)
        held = self.qty[asset] > 0
        if held:
            self.bars_held[asset] += 1
            if close_f > self.peak_price.get(asset, close_f):
                self.peak_price[asset] = close_f
        elif self.cooldown_left[asset] > 0:
            self.cooldown_left[asset] -= 1

        # Close emergency min-trade position immediately on the next bar
        if held and self.safety_asset == asset:
            self.pending[asset] = ("sell", self.qty[asset], t)
            return {"action": "sell", "pct": MAX_TRADE_PCT}

        warmup = max(W_MED, ER_WINDOW, VOL_WINDOW, BREAKOUT_WINDOW) + 1
        if n < warmup:
            return HOLD

        r_fast = math.log(close_f / cs[-1 - W_FAST])
        r_med = math.log(close_f / cs[-1 - W_MED])
        r_slow = math.log(close_f / cs[-1 - W_SLOW]) if n > W_SLOW else r_med

        # Kaufman Efficiency Ratio
        er_path = sum(self.abs_rets[asset][-ER_WINDOW:])
        er_net = abs(math.log(close_f / cs[-1 - ER_WINDOW]))
        er = (er_net / er_path) if er_path > 1e-12 else 0.0

        # Realized close-to-close bar volatility
        vol_slice = self.abs_rets[asset][-VOL_WINDOW:]
        bar_vol = sum(vol_slice) / len(vol_slice)

        ema_f = self.ema_f[asset]
        ema_s = self.ema_s[asset]

        # --- EXIT LOGIC ---
        if held:
            entry = self.entry_price[asset]
            peak = self.peak_price[asset]
            stop_dist = min(STOP_MAX, max(STOP_MIN, STOP_MULT * bar_vol))
            trail_dist = min(TRAIL_MAX, max(TRAIL_MIN, TRAIL_MULT * bar_vol))

            hit_stop = close_f <= entry * (1.0 - stop_dist)
            hit_trail = close_f <= peak * (1.0 - trail_dist)
            trend_flip = (
                self.bars_held[asset] >= MIN_HOLD_BARS
                and r_fast < 0.0
                and close_f < ema_f
                and ema_f < ema_s
            )
            if hit_stop or hit_trail or trend_flip:
                self.pending[asset] = ("sell", self.qty[asset], t)
                return {"action": "sell", "pct": MAX_TRADE_PCT}
            return HOLD

        # --- MIN-TRADE SAFETY VALVE ---
        # Guarantees >= 1 filled trade if an entire 72h window has no trend signal.
        # Prefers ETH (lowest historical volatility); falls back to any asset after +2 steps.
        if (
            self.filled_trades == 0
            and self.step_count >= SAFETY_STEP
            and not self.pending
            and (asset == "ETH" or self.step_count >= SAFETY_STEP + 2)
        ):
            pct, want = self._compute_buy_pct(SAFETY_PCT)
            if pct is not None:
                self.pending[asset] = ("buy", want, t)
                self.safety_asset = asset
                return {"action": "buy", "pct": pct}
            return HOLD

        # --- ENTRY LOGIC ---
        if self.cooldown_left[asset] > 0:
            return HOLD

        open_positions = sum(1 for q in self.qty.values() if q > 0) + sum(
            1 for side, _, _ in self.pending.values() if side == "buy"
        )
        if open_positions >= MAX_POSITIONS:
            return HOLD

        if bar_vol > MAX_BAR_VOL or bar_vol <= 1e-9:
            return HOLD

        if er < ER_MIN:
            return HOLD

        if not (r_fast >= RET_FAST_MIN and r_med >= RET_MED_MIN and r_slow >= 0.0):
            return HOLD

        if not (close_f > ema_f and ema_f > ema_s):
            return HOLD

        z_med = r_med / (bar_vol * math.sqrt(W_MED))
        if z_med < Z_MED_MIN:
            return HOLD

        prev_high = max(cs[-1 - BREAKOUT_WINDOW:-1])
        if close_f < prev_high * (1.0 - BREAKOUT_TOL):
            return HOLD

        if not self._regime_allows_entry(t):
            return HOLD

        pct, want = self._compute_buy_pct(BUY_PCT)
        if pct is None:
            return HOLD

        self.pending[asset] = ("buy", want, t)
        return {"action": "buy", "pct": pct}


def main():
    bot = TrendLedgerBot()
    src = sys.stdin.buffer
    out = sys.stdout
    while True:
        raw = src.readline()
        if not raw:
            return
        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        decision = bot.decide_line(line)
        out.write(json.dumps(decision, separators=(",", ":")) + "\n")
        out.flush()


if __name__ == "__main__":
    main()
