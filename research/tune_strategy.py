"""Offline parameter scan for TrendRider (long side, ATR bracket).

Pulls Binance spot OHLCV through CCXT, caches CSV, and simulates the same
rules as TrendRider_Strategy.pine so we can shortlist parameters before
re-checking finalists in TradingView's Strategy Tester.

Usage:
    python research/tune_strategy.py            # baseline + grid
    python research/tune_strategy.py --fetch    # refresh cached candles
"""
from __future__ import annotations

import argparse
import csv
import math
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

import ccxt
import numpy as np

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"

COMMISSION = 0.0004  # 0.04% per execution, matches Pine commission_value
SLIPPAGE_TICKS = 0.0  # set to 1 to approximate TradingView slippage=1


# ──────────────────────────────────────────────────────────────────────────────
# Data
# ──────────────────────────────────────────────────────────────────────────────
def fetch_ohlcv(symbol: str, timeframe: str, start_iso: str) -> list[list[float]]:
    ex = ccxt.binance({"enableRateLimit": True, "options": {"defaultType": "spot"}})
    since = ex.parse8601(start_iso)
    out: list[list[float]] = []
    while True:
        batch = ex.fetch_ohlcv(symbol, timeframe, since=since, limit=1000)
        if not batch:
            break
        out.extend(batch)
        if len(batch) < 1000:
            break
        since = int(batch[-1][0]) + 1
        time.sleep(ex.rateLimit / 1000)
    # Deduplicate and drop the still-forming candle? Keep all: last closed bar is fine.
    seen = {}
    for row in out:
        seen[int(row[0])] = row
    rows = [seen[k] for k in sorted(seen)]
    DATA.mkdir(parents=True, exist_ok=True)
    path = DATA / f"{symbol.replace('/', '')}_{timeframe}.csv"
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["ts", "open", "high", "low", "close", "volume"])
        w.writerows(rows)
    return rows


def load_ohlcv(symbol: str, timeframe: str, start_iso: str, refresh: bool = False) -> np.ndarray:
    path = DATA / f"{symbol.replace('/', '')}_{timeframe}.csv"
    if refresh or not path.exists():
        rows = fetch_ohlcv(symbol, timeframe, start_iso)
    else:
        with path.open(newline="", encoding="utf-8") as f:
            rows = [[float(v) for v in r] for r in list(csv.reader(f))[1:]]
    arr = np.array(rows, dtype=float)
    start_ms = _iso_to_ms(start_iso)
    arr = arr[arr[:, 0] >= start_ms]
    return arr


def _iso_to_ms(iso: str) -> int:
    # Minimal UTC ISO parser (YYYY-MM-DD or YYYY-MM-DDTHH:MM:SSZ)
    import datetime as dt
    s = iso.replace("Z", "+00:00")
    d = dt.datetime.fromisoformat(s)
    if d.tzinfo is None:
        d = d.replace(tzinfo=dt.timezone.utc)
    return int(d.timestamp() * 1000)


# ──────────────────────────────────────────────────────────────────────────────
# Indicators (Pine-compatible: EMA seed = SMA, RMA/Wilder smoothing)
# ──────────────────────────────────────────────────────────────────────────────
def ema(values: np.ndarray, length: int) -> np.ndarray:
    out = np.full(len(values), np.nan)
    if len(values) < length:
        return out
    alpha = 2.0 / (length + 1.0)
    out[length - 1] = values[:length].mean()
    for i in range(length, len(values)):
        out[i] = alpha * values[i] + (1 - alpha) * out[i - 1]
    return out


def rma(values: np.ndarray, length: int) -> np.ndarray:
    out = np.full(len(values), np.nan)
    if len(values) < length:
        return out
    alpha = 1.0 / length
    out[length - 1] = values[:length].mean()
    for i in range(length, len(values)):
        out[i] = alpha * values[i] + (1 - alpha) * out[i - 1]
    return out


def rsi(close: np.ndarray, length: int) -> np.ndarray:
    diff = np.diff(close, prepend=close[0])
    up = np.where(diff > 0, diff, 0.0)
    down = np.where(diff < 0, -diff, 0.0)
    avg_up = rma(up, length)
    avg_dn = rma(down, length)
    rs = np.divide(avg_up, avg_dn, out=np.full_like(avg_up, np.inf), where=avg_dn != 0)
    out = 100.0 - 100.0 / (1.0 + rs)
    out[np.isnan(avg_up) | np.isnan(avg_dn)] = np.nan
    return out


def atr(high: np.ndarray, low: np.ndarray, close: np.ndarray, length: int) -> np.ndarray:
    prev_close = np.concatenate(([close[0]], close[:-1]))
    tr = np.maximum(high - low, np.maximum(np.abs(high - prev_close), np.abs(low - prev_close)))
    tr[0] = high[0] - low[0]
    return rma(tr, length)


@dataclass
class Signals:
    long_entry: np.ndarray
    atr: np.ndarray
    close: np.ndarray
    high: np.ndarray
    low: np.ndarray
    ts: np.ndarray


def build_signals(arr: np.ndarray) -> Signals:
    ts, o, h, l, c = arr[:, 0], arr[:, 1], arr[:, 2], arr[:, 3], arr[:, 4]
    fast = ema(c, 21)
    slow = ema(c, 55)
    trend = ema(c, 200)
    rsi_v = rsi(c, 14)
    atr_v = atr(h, l, c, 14)
    cross_up = np.zeros(len(c), dtype=bool)
    cross_up[1:] = (fast[:-1] <= slow[:-1]) & (fast[1:] > slow[1:])
    ready = ~np.isnan(atr_v) & ~np.isnan(trend) & ~np.isnan(rsi_v)
    long_sig = cross_up & ready & (c > trend) & (rsi_v > 50.0)
    return Signals(long_sig, atr_v, c, h, l, ts)


# ──────────────────────────────────────────────────────────────────────────────
# Simulator
# ──────────────────────────────────────────────────────────────────────────────
@dataclass
class Result:
    net_pct: float
    max_dd_pct: float
    trades: int
    wins: int
    win_rate: float
    profit_factor: float
    cagr_pct: float
    avg_win_pct: float
    avg_loss_pct: float
    avg_hold_h: float
    avg_lev: float
    pct_capped: float


def backtest(
    sig: Signals,
    atr_stop: float = 2.0,
    rr_ratio: float = 2.0,
    risk_pct: float = 1.0,
    max_lev: float = 3.0,
    initial_capital: float = 10000.0,
    commission: float = COMMISSION,
    slippage_ticks: float = SLIPPAGE_TICKS,
    stop_first: bool = True,
) -> Result:
    c, h, l, atr_v = sig.close, sig.high, sig.low, sig.atr
    n = len(c)
    cash = initial_capital
    qty = 0.0
    entry_px = stop_px = target_px = 0.0
    entry_i = -1
    equity_curve = np.empty(n)
    trade_rets: list[float] = []
    hold_hours: list[float] = []
    leverages: list[float] = []
    capped_count = 0
    entries = 0

    # rough tick size for slippage: use 1e-4 of price if enabled
    def slip(px: float) -> float:
        return px * 1e-4 * slippage_ticks

    for i in range(n):
        # 1) intrabar exits for an existing position
        if qty > 0:
            hit_stop = l[i] <= stop_px
            hit_tp = h[i] >= target_px
            exit_px = None
            if hit_stop and hit_tp:
                if stop_first:
                    exit_px = stop_px - slip(stop_px)
                else:
                    exit_px = target_px
            elif hit_stop:
                exit_px = stop_px - slip(stop_px)
            elif hit_tp:
                exit_px = target_px
            if exit_px is not None:
                proceeds = qty * exit_px * (1 - commission)
                cash += proceeds
                cost_basis = qty * entry_px * (1 + commission)
                trade_rets.append(proceeds / cost_basis - 1.0)
                hold_hours.append((sig.ts[i] - sig.ts[entry_i]) / 3_600_000.0)
                qty = 0.0
                entry_i = -1

        # 2) mark-to-market equity (needed for sizing)
        equity = cash + qty * c[i]

        # 3) entry on close of signal bar (process_orders_on_close)
        if qty == 0 and sig.long_entry[i] and not math.isnan(atr_v[i]) and c[i] > 0:
            dist = atr_v[i] * atr_stop
            q_risk = (equity * risk_pct / 100.0) / dist
            q_cap = (equity * max_lev) / c[i]
            new_qty = min(q_risk, q_cap)
            if q_cap < q_risk:
                capped_count += 1
            if new_qty > 0:
                entries += 1
                entry_px = c[i] + slip(c[i])
                stop_px = c[i] - dist
                target_px = c[i] + dist * rr_ratio
                cost = new_qty * entry_px * (1 + commission)
                cash -= cost
                qty = new_qty
                entry_i = i
                leverages.append(new_qty * entry_px / equity)
                equity = cash + qty * c[i]

        equity_curve[i] = equity

    net_pct = (equity_curve[-1] / initial_capital - 1.0) * 100.0
    running_max = np.maximum.accumulate(equity_curve)
    dd = (equity_curve / running_max - 1.0) * 100.0
    max_dd_pct = float(dd.min()) if len(dd) else 0.0

    wins = [r for r in trade_rets if r > 0]
    losses = [r for r in trade_rets if r <= 0]
    gross_win = sum(r for r in wins)
    gross_loss = -sum(r for r in losses)
    pf = gross_win / gross_loss if gross_loss > 0 else (float("inf") if gross_win > 0 else 0.0)
    years = (sig.ts[-1] - sig.ts[0]) / (365.25 * 86_400_000.0)
    cagr = ((equity_curve[-1] / initial_capital) ** (1.0 / years) - 1.0) * 100.0 if years > 0 else 0.0

    return Result(
        net_pct=net_pct,
        max_dd_pct=max_dd_pct,
        trades=len(trade_rets),
        wins=len(wins),
        win_rate=100.0 * len(wins) / len(trade_rets) if trade_rets else 0.0,
        profit_factor=pf,
        cagr_pct=cagr,
        avg_win_pct=100.0 * (sum(wins) / len(wins)) if wins else 0.0,
        avg_loss_pct=100.0 * (sum(losses) / len(losses)) if losses else 0.0,
        avg_hold_h=sum(hold_hours) / len(hold_hours) if hold_hours else 0.0,
        avg_lev=sum(leverages) / len(leverages) if leverages else 0.0,
        pct_capped=100.0 * capped_count / entries if entries else 0.0,
    )


# ──────────────────────────────────────────────────────────────────────────────
# CLI
# ──────────────────────────────────────────────────────────────────────────────
DATASETS = [
    ("BTC/USDT", "4h", "2024-01-01T00:00:00Z"),
    ("ETH/USDT", "4h", "2024-01-01T00:00:00Z"),
    ("BTC/USDT", "1h", "2026-01-01T00:00:00Z"),
    ("ETH/USDT", "1h", "2026-01-01T00:00:00Z"),
]


def fmt(r: Result) -> str:
    return (
        f"net {r.net_pct:+6.2f}%  dd {r.max_dd_pct:6.2f}%  n {r.trades:3d}  "
        f"win {r.win_rate:5.1f}%  pf {r.profit_factor:4.2f}  cagr {r.cagr_pct:+5.1f}%  "
        f"lev {r.avg_lev:4.2f}x cap {r.pct_capped:4.0f}%"
    )


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--fetch", action="store_true", help="refresh candle cache")
    ap.add_argument("--symbols", default="BTC/USDT,ETH/USDT")
    ap.add_argument("--timeframes", default="4h,1h")
    args = ap.parse_args()

    sig_cache: dict[tuple[str, str], Signals] = {}
    for sym in [s.strip() for s in args.symbols.split(",") if s.strip()]:
        for tf in [t.strip() for t in args.timeframes.split(",") if t.strip()]:
            start = next((s for (sy, t, s) in DATASETS if sy == sym and t == tf), None)
            if start is None:
                start = "2024-01-01T00:00:00Z" if tf == "4h" else "2026-01-01T00:00:00Z"
            arr = load_ohlcv(sym, tf, start, refresh=args.fetch)
            sig = build_signals(arr)
            sig_cache[(sym, tf)] = sig
            n = len(arr)
            import datetime as dt
            d0 = dt.datetime.fromtimestamp(arr[0, 0] / 1000, dt.timezone.utc).strftime("%Y-%m-%d")
            d1 = dt.datetime.fromtimestamp(arr[-1, 0] / 1000, dt.timezone.utc).strftime("%Y-%m-%d")
            print(f"\n=== {sym} {tf}  bars={n}  {d0}..{d1} ===")
            base = backtest(sig)
            print("baseline (atr 2.0, rr 2.0, risk 1%, lev 3x): " + fmt(base))

    print("\n--- Grid: atrStop x rrRatio (risk 1%, maxLev 3) ---")
    atr_grid = [1.5, 2.0, 2.5, 3.0, 3.5]
    rr_grid = [1.5, 2.0, 2.5, 3.0]
    for key, sig in sig_cache.items():
        print(f"\n[{key[0]} {key[1]}]")
        best = None
        for a in atr_grid:
            row = []
            for rr in rr_grid:
                r = backtest(sig, atr_stop=a, rr_ratio=rr)
                row.append(f"{r.net_pct:+6.2f}%/pf{r.profit_factor:4.2f}/n{r.trades:2d}")
                score = r.net_pct / max(abs(r.max_dd_pct), 0.5)
                if best is None or score > best[0]:
                    best = (score, a, rr, r)
            print(f" atr {a:3.1f}: " + " | ".join(row))
        print(f" best score: atr={best[1]} rr={best[2]} -> {fmt(best[3])}")

    print("\n--- maxLev sensitivity at baseline (atr 2.0, rr 2.0, risk 1%) ---")
    for key, sig in sig_cache.items():
        print(f"[{key[0]} {key[1]}]")
        for lev in [0.5, 1.0, 2.0, 3.0, 5.0, 10.0]:
            print(f"  maxLev {lev:4.1f}: " + fmt(backtest(sig, max_lev=lev)))


if __name__ == "__main__":
    main()
