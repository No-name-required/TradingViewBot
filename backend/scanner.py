"""Market scanner for TrendRider paper-trade setups.

Fetches public Binance spot candles (never touches private keys or order
endpoints), reuses the exact pure indicator math from ``tools/signal_runner``,
scores each pair for long-side readiness, computes an ATR bracket + position
size, and attaches live news sentiment context.
"""
from __future__ import annotations

import logging
import math
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Callable, Optional, Sequence

from tools.signal_runner import (
    Candle,
    StrategyConfig,
    atr,
    ema,
    evaluate,
    iso_time,
    rsi,
)

LOGGER = logging.getLogger("trendrider.scanner")

DEFAULT_SYMBOLS: tuple[str, ...] = (
    "BTCUSDT",
    "ETHUSDT",
    "SOLUSDT",
    "BNBUSDT",
    "XRPUSDT",
    "AVAXUSDT",
)

TIMEFRAME_MAP: dict[str, tuple[str, str, int]] = {
    # api_tf -> (ccxt_tf, pine_tf, ms)
    "1h": ("1h", "60", 60 * 60 * 1000),
    "4h": ("4h", "240", 4 * 60 * 60 * 1000),
    "1d": ("1d", "D", 24 * 60 * 60 * 1000),
}

DEFAULT_EQUITY = 10_000.0
DEFAULT_CANDLE_LIMIT = 600
DEFAULT_CACHE_TTL = 60.0


def _safe_round(value: float | None, decimals: int = 4) -> float | None:
    if value is None or not math.isfinite(value):
        return None
    return round(float(value), decimals)


def _price_decimals(price: float) -> int:
    if price >= 1000:
        return 2
    if price >= 10:
        return 3
    if price >= 1:
        return 4
    return 5


def _qty_decimals(price: float) -> int:
    if price >= 1000:
        return 5
    if price >= 10:
        return 3
    if price >= 1:
        return 2
    return 1


def compute_bracket(
    price: float,
    atr_value: float,
    equity: float,
    config: StrategyConfig | None = None,
) -> dict[str, float]:
    """Compute stop-loss, take-profit and risk-sized quantity (long spot)."""
    cfg = config or StrategyConfig()
    if price <= 0 or atr_value <= 0 or equity <= 0:
        return {
            "stop_loss": 0.0,
            "take_profit": 0.0,
            "qty": 0.0,
            "risk_amount": 0.0,
            "notional": 0.0,
            "risk_pct": cfg.risk_pct,
            "rr_ratio": cfg.rr_ratio,
        }
    stop_dist = atr_value * cfg.atr_stop
    stop_loss = max(price - stop_dist, price * 0.01)
    effective_dist = price - stop_loss
    take_profit = price + effective_dist * cfg.rr_ratio
    risk_amount = equity * (cfg.risk_pct / 100.0)
    q_risk = risk_amount / effective_dist if effective_dist > 0 else 0.0
    q_cap = (equity * cfg.max_lev) / price
    qty = min(q_risk, q_cap)
    p_dec = _price_decimals(price)
    q_dec = _qty_decimals(price)
    rounded_qty = round(qty, q_dec)
    return {
        "stop_loss": round(stop_loss, p_dec),
        "take_profit": round(take_profit, p_dec),
        "qty": rounded_qty,
        "risk_amount": round(effective_dist * rounded_qty, 2),
        "notional": round(rounded_qty * price, 2),
        "risk_pct": cfg.risk_pct,
        "rr_ratio": cfg.rr_ratio,
    }


def analyze_symbol(
    symbol: str,
    candles: Sequence[Candle],
    timeframe: str = "4h",
    equity: float = DEFAULT_EQUITY,
    config: StrategyConfig | None = None,
    change_24h: float | None = None,
    volume_24h: float | None = None,
    sentiment_ctx: dict[str, Any] | None = None,
    live_price: float | None = None,
) -> dict[str, Any]:
    """Pure TrendRider setup analysis for a single symbol."""
    cfg = config or StrategyConfig(equity=equity)
    if not candles:
        return {
            "symbol": symbol,
            "ticker": f"BINANCE:{symbol}",
            "timeframe": timeframe,
            "status": "no_data",
            "signal": None,
            "setup": "ERROR",
            "score": 0,
            "error": "No closed candles available",
        }

    closes = [c.close for c in candles]
    highs = [c.high for c in candles]
    lows = [c.low for c in candles]
    fast = ema(closes, cfg.fast_len)
    slow = ema(closes, cfg.slow_len)
    trend = ema(closes, cfg.trend_len)
    rsi_vals = rsi(closes, cfg.rsi_len)
    atr_vals = atr(highs, lows, closes, cfg.atr_len)

    last = candles[-1]
    e_fast = fast[-1]
    e_slow = slow[-1]
    e_trend = trend[-1]
    rsi_now = rsi_vals[-1]
    atr_now = atr_vals[-1]

    prev_fast = fast[-2] if len(fast) >= 2 else None
    prev_slow = slow[-2] if len(slow) >= 2 else None

    price = float(live_price) if (live_price and live_price > 0) else last.close
    p_dec = _price_decimals(price)

    # Derive 24h change from candles if ticker did not supply one.
    if change_24h is None:
        _, _, tf_ms = TIMEFRAME_MAP.get(timeframe, ("4h", "240", 4 * 60 * 60 * 1000))
        bars_24h = max(1, round((24 * 60 * 60 * 1000) / tf_ms))
        if len(candles) > bars_24h and candles[-1 - bars_24h].close > 0:
            ref = candles[-1 - bars_24h].close
            change_24h = ((price - ref) / ref) * 100.0
        elif last.open > 0:
            change_24h = ((price - last.open) / last.open) * 100.0

    # Check TrendRider exact signal on last closed bar.
    signal_event = evaluate(candles, None, cfg, symbol=symbol)
    ema_cross_up = (
        e_fast is not None
        and e_slow is not None
        and prev_fast is not None
        and prev_slow is not None
        and prev_fast <= prev_slow
        and e_fast > e_slow
    )
    ema_bull = e_fast is not None and e_slow is not None and e_fast > e_slow
    above_trend = e_trend is not None and last.close > e_trend
    rsi_ok = rsi_now is not None and rsi_now > cfg.rsi_long_min
    rsi_overbought = rsi_now is not None and rsi_now >= 70.0
    ema_gap_pct = (
        ((e_fast - e_slow) / e_slow) * 100.0
        if (e_fast is not None and e_slow is not None and e_slow > 0)
        else None
    )
    near_cross = ema_gap_pct is not None and -0.8 <= ema_gap_pct <= 0.0

    # Deterministic 0-100 readiness score.
    score = 0
    if ema_cross_up:
        score += 35
    elif ema_bull:
        score += 25
    elif near_cross:
        score += 15
    if above_trend:
        score += 30
    elif e_trend is not None and last.close >= e_trend * 0.98:
        score += 10
    if rsi_now is not None:
        if 52.0 <= rsi_now <= 68.0:
            score += 25
        elif 50.0 < rsi_now < 52.0 or 68.0 < rsi_now < 75.0:
            score += 18
        elif 45.0 <= rsi_now <= 50.0:
            score += 10
        elif rsi_now >= 75.0:
            score += 8
    sentiment_score = None
    sentiment_veto = False
    if sentiment_ctx and sentiment_ctx.get("sentiment") is not None:
        sentiment_score = float(sentiment_ctx["sentiment"])
        sentiment_veto = bool(sentiment_ctx.get("veto"))
        if sentiment_score >= 0.30:
            score += 10
        elif sentiment_score > 0.0:
            score += 5
        elif sentiment_score <= -0.35:
            score -= 15
    else:
        score += 5  # neutral news baseline
    score = max(0, min(100, int(round(score))))

    if signal_event is not None:
        setup = "SIGNAL"
        summary = "TrendRider entry triggered: EMA21 crossed above EMA55 with trend & RSI confirmation."
    elif ema_bull and above_trend and rsi_ok:
        setup = "BULLISH"
        summary = (
            "Trend aligned (EMA21 > EMA55 > price filter, RSI > 50)"
            + (" — RSI heated." if rsi_overbought else " — riding uptrend.")
        )
    elif (ema_bull and (above_trend or rsi_ok)) or (near_cross and above_trend):
        setup = "WATCH"
        if near_cross:
            summary = f"EMA21 within {abs(ema_gap_pct or 0):.2f}% of crossing EMA55 above trend."
        elif not above_trend:
            summary = "Momentum bullish, waiting for close above EMA200."
        else:
            summary = "EMA trend bullish, waiting for RSI(14) > 50."
    else:
        setup = "BEARISH"
        summary = "Below long-side trend criteria — wait for reclaim."

    bracket = compute_bracket(price, float(atr_now or 0.0), equity, cfg)
    atr_pct = ((float(atr_now) / price) * 100.0) if (atr_now and price > 0) else None

    return {
        "symbol": symbol,
        "base": symbol[:-4] if symbol.endswith("USDT") else symbol,
        "ticker": f"BINANCE:{symbol}",
        "timeframe": timeframe,
        "status": "ok",
        "price": round(price, p_dec),
        "close": round(last.close, p_dec),
        "change_24h": _safe_round(change_24h, 2),
        "volume_24h": _safe_round(volume_24h, 0),
        "bar": last.timestamp,
        "bar_time": iso_time(last.timestamp),
        "setup": setup,
        "signal": "entry" if signal_event is not None else None,
        "side": "long",
        "score": score,
        "summary": summary,
        "conditions": {
            "ema_bull": ema_bull,
            "ema_cross_up": ema_cross_up,
            "above_trend": above_trend,
            "rsi_ok": rsi_ok,
            "rsi_overbought": rsi_overbought,
            "near_cross": near_cross,
        },
        "indicators": {
            "ema21": _safe_round(e_fast, p_dec),
            "ema55": _safe_round(e_slow, p_dec),
            "ema200": _safe_round(e_trend, p_dec),
            "ema_gap_pct": _safe_round(ema_gap_pct, 2),
            "rsi14": _safe_round(rsi_now, 1),
            "atr14": _safe_round(atr_now, p_dec),
            "atr_pct": _safe_round(atr_pct, 2),
        },
        "bracket": bracket,
        "sentiment": {
            "score": _safe_round(sentiment_score, 2),
            "veto": sentiment_veto,
            "items": sentiment_ctx.get("items", 0) if sentiment_ctx else 0,
            "ticker": sentiment_ctx.get("ticker") if sentiment_ctx else None,
        },
    }


class MarketScanner:
    """Thread-safe cached market scanner using public Binance spot data."""

    def __init__(
        self,
        symbols: Sequence[str] = DEFAULT_SYMBOLS,
        cache_ttl: float = DEFAULT_CACHE_TTL,
        candle_limit: int = DEFAULT_CANDLE_LIMIT,
        fetcher: Optional[Callable[[str, str, int], tuple[list[Candle], float | None, float | None, float | None]]] = None,
    ) -> None:
        self.symbols = tuple(s.strip().upper() for s in symbols if s.strip())
        self.cache_ttl = float(cache_ttl)
        self.candle_limit = int(candle_limit)
        self._fetcher = fetcher
        self._lock = threading.Lock()
        self._cache: dict[str, tuple[float, dict[str, Any]]] = {}

    def _default_fetch(
        self, symbol: str, timeframe: str, limit: int
    ) -> tuple[list[Candle], float | None, float | None, float | None]:
        """Fetch closed candles + live 24h ticker from Binance public REST API.

        Avoids CCXT's heavy ``load_markets()`` call per thread so a full
        6-pair scan completes in ~1 second instead of tens of seconds.
        """
        import requests

        _, _, tf_ms = TIMEFRAME_MAP.get(timeframe, ("4h", "240", 4 * 60 * 60 * 1000))
        binance_tf = timeframe if timeframe in TIMEFRAME_MAP else "4h"
        base_url = "https://api.binance.com/api/v3"

        resp = requests.get(
            f"{base_url}/klines",
            params={"symbol": symbol, "interval": binance_tf, "limit": min(1000, max(10, limit))},
            timeout=8,
        )
        resp.raise_for_status()
        rows = resp.json()

        now_ms = int(time.time() * 1000)
        candles: list[Candle] = []
        for row in rows:
            ts = int(row[0])
            if ts + tf_ms > now_ms:
                continue  # skip still-forming bar
            candles.append(
                Candle(
                    timestamp=ts,
                    open=float(row[1]),
                    high=float(row[2]),
                    low=float(row[3]),
                    close=float(row[4]),
                    volume=float(row[5]),
                )
            )
        live_price: float | None = None
        change_24h: float | None = None
        volume_24h: float | None = None
        try:
            t_resp = requests.get(f"{base_url}/ticker/24hr", params={"symbol": symbol}, timeout=6)
            if t_resp.ok:
                ticker = t_resp.json()
                if ticker.get("lastPrice") is not None:
                    live_price = float(ticker["lastPrice"])
                if ticker.get("priceChangePercent") is not None:
                    change_24h = float(ticker["priceChangePercent"])
                if ticker.get("quoteVolume") is not None:
                    volume_24h = float(ticker["quoteVolume"])
        except Exception as exc:
            LOGGER.debug("ticker fetch failed for %s: %s", symbol, exc)
        return candles, live_price, change_24h, volume_24h

    def scan(
        self,
        timeframe: str = "4h",
        equity: float = DEFAULT_EQUITY,
        force: bool = False,
        news_hub: Any | None = None,
        veto_threshold: float = -0.35,
    ) -> dict[str, Any]:
        tf = timeframe.lower().strip()
        if tf not in TIMEFRAME_MAP:
            tf = "4h"
        now = time.time()
        with self._lock:
            cached = self._cache.get(tf)
            if cached and not force and (now - cached[0]) < self.cache_ttl:
                return cached[1]

        fetch_fn = self._fetcher or self._default_fetch
        cfg = StrategyConfig(equity=equity if equity > 0 else DEFAULT_EQUITY)
        results: list[dict[str, Any]] = []

        def _scan_one(sym: str) -> dict[str, Any]:
            try:
                candles, live_price, change_24h, volume_24h = fetch_fn(sym, tf, self.candle_limit)
                ctx = (
                    news_hub.context_for(sym, f"BINANCE:{sym}", veto_threshold=veto_threshold)
                    if news_hub is not None
                    else None
                )
                return analyze_symbol(
                    sym,
                    candles,
                    timeframe=tf,
                    equity=cfg.equity,
                    config=cfg,
                    change_24h=change_24h,
                    volume_24h=volume_24h,
                    sentiment_ctx=ctx,
                    live_price=live_price,
                )
            except Exception as exc:
                LOGGER.warning("scanner failed for %s (%s): %s", sym, tf, exc)
                return {
                    "symbol": sym,
                    "base": sym[:-4] if sym.endswith("USDT") else sym,
                    "ticker": f"BINANCE:{sym}",
                    "timeframe": tf,
                    "status": "error",
                    "signal": None,
                    "setup": "ERROR",
                    "score": 0,
                    "error": f"{type(exc).__name__}: {exc}",
                }

        max_workers = min(4, max(1, len(self.symbols)))
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futs = {pool.submit(_scan_one, sym): sym for sym in self.symbols}
            for fut in as_completed(futs):
                results.append(fut.result())

        setup_rank = {"SIGNAL": 0, "BULLISH": 1, "WATCH": 2, "BEARISH": 3, "ERROR": 4}
        results.sort(key=lambda r: (setup_rank.get(r.get("setup", "ERROR"), 4), -(r.get("score") or 0)))

        summary = {
            "total": len(results),
            "signals": sum(1 for r in results if r.get("setup") == "SIGNAL"),
            "bullish": sum(1 for r in results if r.get("setup") == "BULLISH"),
            "watch": sum(1 for r in results if r.get("setup") == "WATCH"),
            "bearish": sum(1 for r in results if r.get("setup") == "BEARISH"),
            "errors": sum(1 for r in results if r.get("status") == "error"),
        }
        payload = {
            "scanned_at": now,
            "timeframe": tf,
            "pine_timeframe": TIMEFRAME_MAP[tf][1],
            "equity_used": round(cfg.equity, 2),
            "summary": summary,
            "opportunities": results,
        }
        with self._lock:
            self._cache[tf] = (now, payload)
        return payload

    def price_for(self, symbol: str, timeframe: str = "4h") -> float | None:
        sym = symbol.strip().upper()
        with self._lock:
            cached = self._cache.get(timeframe) or next(iter(self._cache.values()), None)
            if cached:
                for item in cached[1].get("opportunities", []):
                    if item.get("symbol") == sym and item.get("price"):
                        return float(item["price"])
        try:
            _, live_price, _, _ = (self._fetcher or self._default_fetch)(sym, timeframe, 5)
            return live_price
        except Exception:
            return None
