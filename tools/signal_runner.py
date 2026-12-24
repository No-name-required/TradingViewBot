"""Standalone TrendRider long-side signal runner for paper testing.

This module reads Binance spot 1H candles, applies the long-side rules from
``TrendRider_Strategy.pine`` and POSTs entry/exit payloads to the existing
``/webhook`` receiver. It never talks to an exchange order endpoint.

Run modes:
  * ``python tools/signal_runner.py --once``          evaluate last closed bar, print only
  * ``python tools/signal_runner.py --once --send``   evaluate and POST if there is an event
  * ``python tools/signal_runner.py``                 poll every 60 seconds and POST on events
"""
from __future__ import annotations

import argparse
import json
import logging
import math
import os
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence
from urllib.parse import urlparse

import httpx

LOGGER = logging.getLogger("trendrider.signal_runner")

TIMEFRAME = "1h"
TIMEFRAME_PINE = "60"
TIMEFRAME_MS = 1 * 60 * 60 * 1000
SYMBOLS = ("BTCUSDT", "ETHUSDT")
EXCHANGE = "BINANCE"
STRATEGY = "TrendRider"
DEFAULT_TARGET_URL = "http://127.0.0.1:8000/webhook"
DEFAULT_STATE_PATH = Path(__file__).resolve().parent / "state.json"
DEFAULT_EQUITY = 10_000.0
DEFAULT_POLL_SECONDS = 60
# 2000 1H bars (~83 days) keeps EMA200 aligned with TradingView/Pine, which
# seeds EMAs from the full loaded history. Binance returns at most 1000 bars
# per request, so fetch_closed_candles paginates with `since`.
DEFAULT_LIMIT = 2000
PAGE_LIMIT = 1000
HTTP_TIMEOUT = 10.0
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


# ═══════════════════════════════════════════════════════════════════════════════
#  DATA TYPES
# ═══════════════════════════════════════════════════════════════════════════════
@dataclass(frozen=True)
class Candle:
    """One OHLCV bar. ``timestamp`` is the UTC open time in milliseconds."""

    timestamp: int
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0


@dataclass(frozen=True)
class StrategyConfig:
    """Long-side defaults mirroring TrendRider_Strategy.pine."""

    fast_len: int = 21
    slow_len: int = 55
    trend_len: int = 200
    use_trend: bool = True
    rsi_len: int = 14
    rsi_long_min: float = 50.0
    atr_len: int = 14
    atr_stop: float = 1.7
    rr_ratio: float = 2.2
    risk_pct: float = 1.0
    max_lev: float = 3.0
    equity: float = DEFAULT_EQUITY


@dataclass(frozen=True)
class Position:
    """Open long position tracked by the runner."""

    side: str
    qty: float
    entry_price: float
    stop_loss: float
    take_profit: float
    entry_bar: int
    entry_time: str


@dataclass(frozen=True)
class SignalEvent:
    """An entry or exit signal produced by the pure engine."""

    event: str  # "entry" | "exit"
    side: str  # "long"
    symbol: str
    price: float
    qty: float
    stop_loss: float
    take_profit: float
    bar: int
    time: str
    reason: str = ""


class PosterError(RuntimeError):
    """Raised when the runner refuses or fails to POST an event."""


# ═══════════════════════════════════════════════════════════════════════════════
#  INDICATORS — pure functions matching Pine ta.ema / ta.rsi / ta.atr
# ═══════════════════════════════════════════════════════════════════════════════
def _rma(series: Sequence[float], n: int) -> list[float | None]:
    """Wilder's smoothing (Pine ta.rma): SMA seed, then alpha = 1/n."""
    if n < 1:
        raise ValueError("length must be >= 1")
    values = [float(v) for v in series]
    out: list[float | None] = [None] * len(values)
    if len(values) < n:
        return out
    alpha = 1.0 / n
    prev = sum(values[:n]) / n
    out[n - 1] = prev
    for i in range(n, len(values)):
        prev = alpha * values[i] + (1.0 - alpha) * prev
        out[i] = prev
    return out


def ema(series: Sequence[float], n: int) -> list[float | None]:
    """Pine ta.ema: SMA seed of the first n values, then alpha = 2/(n+1)."""
    if n < 1:
        raise ValueError("length must be >= 1")
    values = [float(v) for v in series]
    out: list[float | None] = [None] * len(values)
    if len(values) < n:
        return out
    alpha = 2.0 / (n + 1.0)
    prev = sum(values[:n]) / n
    out[n - 1] = prev
    for i in range(n, len(values)):
        prev = alpha * values[i] + (1.0 - alpha) * prev
        out[i] = prev
    return out


def rsi(series: Sequence[float], n: int = 14) -> list[float | None]:
    """Pine ta.rsi: Wilder RMA of gains/losses, aligned with the input series."""
    if n < 1:
        raise ValueError("length must be >= 1")
    values = [float(v) for v in series]
    out: list[float | None] = [None] * len(values)
    if len(values) <= n:
        return out
    gains: list[float] = []
    losses: list[float] = []
    for i in range(1, len(values)):
        change = values[i] - values[i - 1]
        gains.append(max(change, 0.0))
        losses.append(max(-change, 0.0))
    avg_gain = _rma(gains, n)
    avg_loss = _rma(losses, n)
    for j in range(len(avg_gain)):
        gain = avg_gain[j]
        loss = avg_loss[j]
        if gain is None or loss is None:
            continue
        idx = j + 1
        if loss == 0:
            out[idx] = 100.0
        elif gain == 0:
            out[idx] = 0.0
        else:
            out[idx] = 100.0 - 100.0 / (1.0 + gain / loss)
    return out


def _true_range(high: Sequence[float], low: Sequence[float], close: Sequence[float]) -> list[float]:
    out: list[float] = []
    for i in range(len(close)):
        if i == 0:
            out.append(float(high[i]) - float(low[i]))
        else:
            out.append(
                max(
                    float(high[i]) - float(low[i]),
                    abs(float(high[i]) - float(close[i - 1])),
                    abs(float(low[i]) - float(close[i - 1])),
                )
            )
    return out


def atr(
    high: Sequence[float],
    low: Sequence[float],
    close: Sequence[float],
    n: int = 14,
) -> list[float | None]:
    """Pine ta.atr: ta.rma(ta.tr(true), n); first bar TR = high - low."""
    if n < 1:
        raise ValueError("length must be >= 1")
    if not (len(high) == len(low) == len(close)):
        raise ValueError("high, low and close must have the same length")
    if not close:
        return []
    return _rma(_true_range(high, low, close), n)


# ═══════════════════════════════════════════════════════════════════════════════
#  SIGNAL ENGINE — pure, no network
# ═══════════════════════════════════════════════════════════════════════════════
def iso_time(timestamp_ms: int) -> str:
    """Format a UTC millisecond timestamp like the Pine webhook ``time`` field."""
    return datetime.fromtimestamp(timestamp_ms / 1000.0, tz=timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


def evaluate(
    candles: Sequence[Candle],
    position: Position | None,
    config: StrategyConfig | None = None,
    symbol: str = "",
) -> SignalEvent | None:
    """Evaluate the last closed bar and return at most one signal event.

    * Flat: entry when EMA fast crosses above slow, close > EMA200 (when the
      trend filter is enabled), RSI > threshold and ATR > 0.
    * In a long position: exit on a later bar when low <= stop (or close <
      stop), or when high >= target. If both levels are touched on one bar the
      stop is taken first (conservative).
    """
    config = config or StrategyConfig()
    if not candles:
        return None
    last = candles[-1]

    if position is not None:
        if position.side != "long":
            return None
        # A bracket can only be hit on a bar after the entry bar.
        if last.timestamp <= position.entry_bar:
            return None
        if last.low <= position.stop_loss or last.close < position.stop_loss:
            return SignalEvent(
                event="exit",
                side="long",
                symbol=symbol,
                price=position.stop_loss,
                qty=position.qty,
                stop_loss=position.stop_loss,
                take_profit=position.take_profit,
                bar=last.timestamp,
                time=iso_time(last.timestamp),
                reason="stop",
            )
        if last.high >= position.take_profit:
            return SignalEvent(
                event="exit",
                side="long",
                symbol=symbol,
                price=position.take_profit,
                qty=position.qty,
                stop_loss=position.stop_loss,
                take_profit=position.take_profit,
                bar=last.timestamp,
                time=iso_time(last.timestamp),
                reason="target",
            )
        return None

    if len(candles) < 2:
        return None

    closes = [c.close for c in candles]
    highs = [c.high for c in candles]
    lows = [c.low for c in candles]

    fast = ema(closes, config.fast_len)
    slow = ema(closes, config.slow_len)
    trend = ema(closes, config.trend_len)
    rsi_values = rsi(closes, config.rsi_len)
    atr_values = atr(highs, lows, closes, config.atr_len)

    fast_prev, fast_last = fast[-2], fast[-1]
    slow_prev, slow_last = slow[-2], slow[-1]
    trend_last = trend[-1]
    rsi_last = rsi_values[-1]
    atr_last = atr_values[-1]
    if any(v is None for v in (fast_prev, fast_last, slow_prev, slow_last, rsi_last, atr_last)):
        return None
    if config.use_trend and trend_last is None:
        return None

    # Pine ta.crossover(fastEMA, slowEMA)
    if not (fast_prev <= slow_prev and fast_last > slow_last):
        return None
    if config.use_trend and not (last.close > trend_last):
        return None
    if not (rsi_last > config.rsi_long_min):
        return None
    if not (atr_last > 0 and last.close > 0):
        return None

    stop_loss = last.close - atr_last * config.atr_stop
    dist = last.close - stop_loss
    if dist <= 0:
        return None
    take_profit = last.close + dist * config.rr_ratio
    risk_qty = (config.equity * config.risk_pct / 100.0) / dist
    cap_qty = (config.equity * config.max_lev) / last.close
    qty = min(risk_qty, cap_qty)
    if not (qty > 0) or not math.isfinite(qty):
        return None

    return SignalEvent(
        event="entry",
        side="long",
        symbol=symbol,
        price=last.close,
        qty=qty,
        stop_loss=stop_loss,
        take_profit=take_profit,
        bar=last.timestamp,
        time=iso_time(last.timestamp),
        reason="cross",
    )


def indicator_snapshot(
    candles: Sequence[Candle],
    config: StrategyConfig | None = None,
    count: int = 2,
) -> list[dict[str, Any]]:
    """Return indicator values for the last ``count`` closed bars (diagnostics)."""
    config = config or StrategyConfig()
    if not candles or count < 1:
        return []
    closes = [c.close for c in candles]
    highs = [c.high for c in candles]
    lows = [c.low for c in candles]
    fast = ema(closes, config.fast_len)
    slow = ema(closes, config.slow_len)
    trend = ema(closes, config.trend_len)
    rsi_values = rsi(closes, config.rsi_len)
    atr_values = atr(highs, lows, closes, config.atr_len)
    start = max(0, len(candles) - count)
    rows: list[dict[str, Any]] = []
    for i in range(start, len(candles)):
        rows.append(
            {
                "bar": candles[i].timestamp,
                "time": iso_time(candles[i].timestamp),
                "close": candles[i].close,
                "ema21": fast[i],
                "ema55": slow[i],
                "ema200": trend[i],
                "rsi14": rsi_values[i],
                "atr14": atr_values[i],
            }
        )
    return rows


def _fmt_indicator(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.6f}"


def print_indicator_snapshot(symbol: str, rows: Sequence[Mapping[str, Any]]) -> None:
    """Print indicator diagnostics for ``--once`` (no secrets involved)."""
    print(f"{symbol}: last {len(rows)} closed bar indicators:")
    for row in rows:
        print(
            f"  {row['time']} bar={row['bar']} close={row['close']:.6f} "
            f"ema21={_fmt_indicator(row['ema21'])} "
            f"ema55={_fmt_indicator(row['ema55'])} "
            f"ema200={_fmt_indicator(row['ema200'])} "
            f"rsi14={_fmt_indicator(row['rsi14'])} "
            f"atr14={_fmt_indicator(row['atr14'])}"
        )


# ═══════════════════════════════════════════════════════════════════════════════
#  WEBHOOK PAYLOAD + POSTER
# ═══════════════════════════════════════════════════════════════════════════════
def build_payload(event: SignalEvent, key: str) -> dict[str, Any]:
    """Build the JSON object documented in README §1 (Webhook payload)."""
    symbol = event.symbol.upper()
    return {
        "key": key,
        "event": event.event,
        "side": event.side,
        "symbol": symbol,
        "ticker": f"{EXCHANGE}:{symbol}",
        "exchange": EXCHANGE,
        "price": event.price,
        "qty": event.qty,
        "stop_loss": event.stop_loss,
        "take_profit": event.take_profit,
        "strategy": STRATEGY,
        "timeframe": TIMEFRAME_PINE,
        "time": event.time,
        "bar": int(event.bar),
    }


def redact_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Return a copy safe to print/log (the shared secret is masked)."""
    out = dict(payload)
    if "key" in out:
        out["key"] = "<redacted>"
    return out


def resolve_target_url(env: Mapping[str, str] | None = None) -> str:
    """Resolve TRENDRIDER_TARGET_URL, defaulting to localhost.

    An explicitly empty value is kept empty so the poster refuses to send.
    """
    env = os.environ if env is None else env
    raw = env.get("TRENDRIDER_TARGET_URL")
    if raw is None:
        return DEFAULT_TARGET_URL
    return raw.strip()


def validate_target_url(url: str, env: Mapping[str, str] | None = None) -> str:
    """Allow localhost by default; non-localhost needs explicit opt-in."""
    env = os.environ if env is None else env
    if not url:
        raise PosterError("TRENDRIDER_TARGET_URL is empty; refusing to POST")
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise PosterError("TRENDRIDER_TARGET_URL must be an http(s) URL")
    host = parsed.hostname.lower()
    if host not in LOCAL_HOSTS:
        allow_remote = (env.get("TRENDRIDER_ALLOW_REMOTE") or "").strip() == "true"
        if not allow_remote:
            raise PosterError(
                "refusing non-localhost target URL without TRENDRIDER_ALLOW_REMOTE=true"
            )
    return url


def _health_url(target_url: str) -> str:
    parsed = urlparse(target_url)
    return f"{parsed.scheme}://{parsed.netloc}/health"


def check_testnet_health(
    client: httpx.Client,
    target_url: str,
    timeout: float = HTTP_TIMEOUT,
) -> None:
    """GET /health first and refuse to send unless the server is in testnet."""
    url = _health_url(target_url)
    try:
        response = client.get(url, timeout=timeout)
    except httpx.HTTPError as exc:
        raise PosterError(f"health check failed: {type(exc).__name__}") from exc
    LOGGER.info("health GET status=%s", response.status_code)
    if response.status_code != 200:
        raise PosterError(
            f"health check returned HTTP {response.status_code}; refusing to POST"
        )
    try:
        data = response.json()
    except ValueError as exc:
        raise PosterError("health check returned invalid JSON; refusing to POST") from exc
    mode = data.get("mode") if isinstance(data, dict) else None
    if mode != "testnet":
        raise PosterError(f"server mode is {mode!r}, not 'testnet'; refusing to POST")


def send_event(
    event: SignalEvent,
    *,
    env: Mapping[str, str] | None = None,
    client: httpx.Client | None = None,
    timeout: float = HTTP_TIMEOUT,
) -> int:
    """POST one event to /webhook after key/target/health checks.

    The key is read from TRENDRIDER_WEBHOOK_KEY at call time and is never
    logged. Only HTTP status codes are logged.
    """
    env = os.environ if env is None else env
    key = (env.get("TRENDRIDER_WEBHOOK_KEY") or "").strip()
    if not key:
        raise PosterError("TRENDRIDER_WEBHOOK_KEY is not set; refusing to POST")

    target_url = validate_target_url(resolve_target_url(env), env)
    payload = build_payload(event, key)

    owns_client = client is None
    if client is None:
        client = httpx.Client(timeout=timeout)
    try:
        check_testnet_health(client, target_url, timeout=timeout)
        try:
            response = client.post(target_url, json=payload, timeout=timeout)
        except httpx.HTTPError as exc:
            raise PosterError(f"webhook POST failed: {type(exc).__name__}") from exc
        LOGGER.info("webhook POST status=%s", response.status_code)
        if response.status_code < 200 or response.status_code >= 300:
            raise PosterError(f"webhook POST returned HTTP {response.status_code}")
        return response.status_code
    finally:
        if owns_client:
            client.close()


# ═══════════════════════════════════════════════════════════════════════════════
#  CANDLES (ccxt public market data only)
# ═══════════════════════════════════════════════════════════════════════════════
def to_ccxt_symbol(symbol: str) -> str:
    upper = symbol.strip().upper()
    if upper.endswith("USDT") and len(upper) > 4:
        return f"{upper[:-4]}/USDT"
    raise ValueError(f"unsupported symbol: {symbol!r}")


def closed_candles_from_ohlcv(
    rows: Iterable[Sequence[Any]],
    timeframe_ms: int = TIMEFRAME_MS,
    now_ms: int | None = None,
) -> list[Candle]:
    """Convert ccxt OHLCV rows and keep only bars whose close time has passed."""
    now = int(time.time() * 1000) if now_ms is None else int(now_ms)
    candles: list[Candle] = []
    for row in rows:
        if row is None or len(row) < 5:
            continue
        timestamp = int(row[0])
        if timestamp + timeframe_ms > now:
            continue
        open_, high, low, close = (float(row[1]), float(row[2]), float(row[3]), float(row[4]))
        volume = float(row[5]) if len(row) > 5 and row[5] is not None else 0.0
        candles.append(Candle(timestamp, open_, high, low, close, volume))
    candles.sort(key=lambda c: c.timestamp)
    deduped: list[Candle] = []
    for candle in candles:
        if deduped and deduped[-1].timestamp == candle.timestamp:
            deduped[-1] = candle
        else:
            deduped.append(candle)
    return deduped


def fetch_closed_candles(
    symbol: str,
    *,
    limit: int = DEFAULT_LIMIT,
    now_ms: int | None = None,
    exchange: Any | None = None,
) -> list[Candle]:
    """Fetch Binance spot 4H candles with ccxt and drop the open bar.

    Requests up to ``limit`` bars newest-first, then walks backwards with
    ``since`` in ``PAGE_LIMIT`` pages when the exchange truncates a page.
    """
    if exchange is None:
        import ccxt  # lazy import so indicator/engine tests need no exchange

        exchange = ccxt.binance({"enableRateLimit": True})
    ccxt_symbol = to_ccxt_symbol(symbol)
    rows_by_ts: dict[int, Sequence[Any]] = {}
    remaining = max(1, int(limit))
    since: int | None = None
    while remaining > 0:
        page_limit = min(PAGE_LIMIT, remaining)
        kwargs: dict[str, Any] = {"limit": page_limit}
        if since is not None:
            kwargs["since"] = since
        page = exchange.fetch_ohlcv(ccxt_symbol, TIMEFRAME, **kwargs)
        if not page:
            break
        new_rows = 0
        earliest: int | None = None
        for row in page:
            if row is None or len(row) < 5:
                continue
            ts = int(row[0])
            if earliest is None or ts < earliest:
                earliest = ts
            if ts not in rows_by_ts:
                rows_by_ts[ts] = row
                new_rows += 1
        if new_rows:
            remaining -= new_rows
        # Only paginate when the page was full; a short page means no more
        # history. Stop on duplicates or a non-advancing cursor.
        if len(page) < page_limit or new_rows == 0 or earliest is None:
            break
        next_since = earliest - page_limit * TIMEFRAME_MS
        if since is not None and next_since >= since:
            break
        since = next_since
    rows = [rows_by_ts[ts] for ts in sorted(rows_by_ts)]
    return closed_candles_from_ohlcv(rows, TIMEFRAME_MS, now_ms=now_ms)


# ═══════════════════════════════════════════════════════════════════════════════
#  STATE — tools/state.json (no secrets)
# ═══════════════════════════════════════════════════════════════════════════════
def new_state() -> dict[str, Any]:
    return {"version": 1, "symbols": {}}


def position_to_dict(position: Position | None) -> dict[str, Any] | None:
    return asdict(position) if position is not None else None


def position_from_dict(raw: Any) -> Position | None:
    if not isinstance(raw, dict):
        return None
    try:
        return Position(
            side=str(raw["side"]),
            qty=float(raw["qty"]),
            entry_price=float(raw["entry_price"]),
            stop_loss=float(raw["stop_loss"]),
            take_profit=float(raw["take_profit"]),
            entry_bar=int(raw["entry_bar"]),
            entry_time=str(raw.get("entry_time") or ""),
        )
    except (KeyError, TypeError, ValueError):
        return None


def _normalise_symbol_state(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raw = {}
    last_bar: int | None
    try:
        last_bar = int(raw["last_bar"]) if raw.get("last_bar") is not None else None
    except (TypeError, ValueError):
        last_bar = None
    position = position_from_dict(raw.get("position"))
    return {"last_bar": last_bar, "position": position_to_dict(position)}


def ensure_symbol_state(state: dict[str, Any], symbol: str) -> dict[str, Any]:
    symbols = state.setdefault("symbols", {})
    if not isinstance(symbols, dict):
        symbols = {}
        state["symbols"] = symbols
    key = symbol.upper()
    symbols[key] = _normalise_symbol_state(symbols.get(key))
    return symbols[key]


def load_state(path: Path = DEFAULT_STATE_PATH) -> dict[str, Any]:
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except FileNotFoundError:
        return new_state()
    except (OSError, json.JSONDecodeError) as exc:
        LOGGER.warning("state file unreadable (%s); starting fresh", type(exc).__name__)
        return new_state()
    if not isinstance(data, dict):
        return new_state()
    data.setdefault("version", 1)
    if not isinstance(data.get("symbols"), dict):
        data["symbols"] = {}
    return data


def save_state(state: dict[str, Any], path: Path = DEFAULT_STATE_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


# ═══════════════════════════════════════════════════════════════════════════════
#  RUN MODES
# ═══════════════════════════════════════════════════════════════════════════════
def select_bars_to_process(
    candles: Sequence[Candle], last_bar: int | None
) -> list[Candle]:
    """Pick unprocessed closed bars, evaluating only the latest on first run."""
    if not candles:
        return []
    if last_bar is None:
        return [candles[-1]]
    if last_bar < candles[0].timestamp:
        LOGGER.warning(
            "state last_bar is older than fetched history; evaluating only the latest closed bar"
        )
        return [candles[-1]]
    return [c for c in candles if c.timestamp > last_bar]


def process_symbol_bars(
    symbol: str,
    candles: Sequence[Candle],
    sym_state: dict[str, Any],
    config: StrategyConfig,
    send_fn: Callable[[SignalEvent], bool],
) -> list[SignalEvent]:
    """Replay new closed bars for one symbol, persisting progress in sym_state."""
    events: list[SignalEvent] = []
    last_bar = sym_state.get("last_bar")
    position = position_from_dict(sym_state.get("position"))
    bars = select_bars_to_process(candles, last_bar)
    if not bars:
        return events

    index_by_ts = {c.timestamp: i for i, c in enumerate(candles)}
    for bar in bars:
        idx = index_by_ts[bar.timestamp]
        event = evaluate(candles[: idx + 1], position, config, symbol)
        if event is None:
            sym_state["last_bar"] = bar.timestamp
            sym_state["position"] = position_to_dict(position)
            continue

        if not send_fn(event):
            # Leave state at the previous bar so the next poll retries.
            break

        events.append(event)
        if event.event == "entry":
            position = Position(
                side=event.side,
                qty=event.qty,
                entry_price=event.price,
                stop_loss=event.stop_loss,
                take_profit=event.take_profit,
                entry_bar=event.bar,
                entry_time=event.time,
            )
        else:
            position = None
        sym_state["last_bar"] = bar.timestamp
        sym_state["position"] = position_to_dict(position)
    return events


def run_cycle(
    symbols: Sequence[str],
    config: StrategyConfig,
    state: dict[str, Any],
    state_path: Path,
    *,
    fetch_fn: Callable[[str], Sequence[Candle]] | None = None,
    sender: Callable[[SignalEvent], Any] | None = None,
) -> list[SignalEvent]:
    """One polling pass across all symbols; saves state only when it changes."""
    fetch = fetch_fn or fetch_closed_candles
    send = sender or send_event
    all_events: list[SignalEvent] = []

    for symbol in symbols:
        try:
            candles = list(fetch(symbol))
        except Exception as exc:  # network/ccxt failure should not kill the loop
            LOGGER.error("fetch failed for %s: %s", symbol, type(exc).__name__)
            continue
        if not candles:
            LOGGER.warning("no closed candles for %s", symbol)
            continue

        symbols_state = state.get("symbols")
        existing = (
            symbols_state.get(symbol.upper())
            if isinstance(symbols_state, dict)
            else None
        )
        # Work on a detached copy so a failed POST cannot dirty persisted state.
        sym_state = _normalise_symbol_state(existing)
        before = json.dumps(sym_state, sort_keys=True)

        def _send(event: SignalEvent) -> bool:
            try:
                status = send(event)
            except PosterError as exc:
                LOGGER.error("not sent %s %s: %s", event.event, event.symbol, exc)
                return False
            except Exception as exc:
                LOGGER.error(
                    "not sent %s %s: unexpected %s",
                    event.event,
                    event.symbol,
                    type(exc).__name__,
                )
                return False
            LOGGER.info(
                "sent %s %s %s bar=%s (HTTP %s)",
                event.event,
                event.side,
                event.symbol,
                event.bar,
                status,
            )
            return True

        try:
            all_events.extend(
                process_symbol_bars(symbol, candles, sym_state, config, _send)
            )
        except Exception as exc:
            LOGGER.error("processing failed for %s: %s", symbol, type(exc).__name__)
            continue

        if json.dumps(sym_state, sort_keys=True) == before:
            # No progress (e.g. the only event failed to POST): leave the
            # in-memory state and tools/state.json untouched for a clean retry.
            continue

        symbols_map = state.setdefault("symbols", {})
        if not isinstance(symbols_map, dict):
            symbols_map = {}
            state["symbols"] = symbols_map
        symbols_map[symbol.upper()] = sym_state
        try:
            save_state(state, state_path)
        except OSError as exc:
            LOGGER.error("state save failed: %s", type(exc).__name__)
    return all_events


def run_once(
    symbols: Sequence[str],
    config: StrategyConfig,
    state: dict[str, Any],
    state_path: Path,
    *,
    send: bool = False,
    fetch_fn: Callable[[str], Sequence[Candle]] | None = None,
    sender: Callable[[SignalEvent], Any] | None = None,
    env: Mapping[str, str] | None = None,
) -> list[SignalEvent]:
    """Evaluate the last closed bar; print events and POST only when send=True."""
    fetch = fetch_fn or fetch_closed_candles
    if sender is None:
        def post(event: SignalEvent) -> Any:
            return send_event(event, env=env)
    else:
        post = sender
    events: list[SignalEvent] = []

    for symbol in symbols:
        try:
            candles = list(fetch(symbol))
        except Exception as exc:
            LOGGER.error("fetch failed for %s: %s", symbol, type(exc).__name__)
            continue
        if not candles:
            LOGGER.warning("no closed candles for %s", symbol)
            continue

        print_indicator_snapshot(symbol, indicator_snapshot(candles, config, count=2))

        sym_state = ensure_symbol_state(state, symbol)
        position = position_from_dict(sym_state.get("position"))
        event = evaluate(candles, position, config, symbol)
        if event is None:
            print(
                f"{symbol}: no event on last closed bar "
                f"{candles[-1].timestamp} ({iso_time(candles[-1].timestamp)})"
            )
            continue

        events.append(event)
        env_map = os.environ if env is None else env
        display_key = (env_map.get("TRENDRIDER_WEBHOOK_KEY") or "").strip()
        print(f"{symbol}: {event.event} signal on bar {event.bar} ({event.time})")
        print(json.dumps(redact_payload(build_payload(event, display_key)), indent=2))

        if not send:
            continue

        try:
            status = post(event)
        except PosterError as exc:
            LOGGER.error("not sent %s %s: %s", event.event, symbol, exc)
            continue
        except Exception as exc:
            LOGGER.error(
                "not sent %s %s: unexpected %s",
                event.event,
                symbol,
                type(exc).__name__,
            )
            continue
        LOGGER.info(
            "sent %s %s %s bar=%s (HTTP %s)",
            event.event,
            event.side,
            event.symbol,
            event.bar,
            status,
        )

        if event.event == "entry":
            position = Position(
                side=event.side,
                qty=event.qty,
                entry_price=event.price,
                stop_loss=event.stop_loss,
                take_profit=event.take_profit,
                entry_bar=event.bar,
                entry_time=event.time,
            )
        else:
            position = None
        sym_state["last_bar"] = event.bar
        sym_state["position"] = position_to_dict(position)
        save_state(state, state_path)
    return events


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Standalone TrendRider long-side signal runner (Binance spot 4H)"
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="evaluate the last closed bar, print the event and exit",
    )
    parser.add_argument(
        "--send",
        action="store_true",
        help="with --once, POST events to /webhook (default loop always POSTs on events)",
    )
    parser.add_argument(
        "--equity",
        type=float,
        default=DEFAULT_EQUITY,
        help=f"account equity used for sizing (default {DEFAULT_EQUITY:.0f})",
    )
    parser.add_argument(
        "--poll-seconds",
        type=int,
        default=DEFAULT_POLL_SECONDS,
        help=f"loop poll interval in seconds (default {DEFAULT_POLL_SECONDS})",
    )
    parser.add_argument(
        "--state",
        type=Path,
        default=DEFAULT_STATE_PATH,
        help=f"position state file (default {DEFAULT_STATE_PATH})",
    )
    parser.add_argument(
        "--symbols",
        nargs="+",
        default=list(SYMBOLS),
        help="Binance spot symbols (default BTCUSDT ETHUSDT)",
    )
    parser.add_argument(
        "--log-level",
        default="INFO",
        help="logging level (default INFO)",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    config = StrategyConfig(equity=float(args.equity))
    symbols = [s.strip().upper() for s in args.symbols if s.strip()]
    state_path = Path(args.state)
    state = load_state(state_path)

    if args.once:
        try:
            run_once(symbols, config, state, state_path, send=bool(args.send))
        except KeyboardInterrupt:
            return 130
        return 0

    if args.send:
        LOGGER.warning("--send is only used with --once; the loop always POSTs on events")
    LOGGER.info(
        "signal runner started: symbols=%s poll=%ss state=%s",
        ",".join(symbols),
        args.poll_seconds,
        state_path,
    )
    try:
        while True:
            try:
                run_cycle(symbols, config, state, state_path)
            except Exception as exc:  # keep the unattended loop alive
                LOGGER.error("cycle failed: %s", type(exc).__name__)
            time.sleep(max(1, int(args.poll_seconds)))
    except KeyboardInterrupt:
        LOGGER.info("signal runner stopped")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
