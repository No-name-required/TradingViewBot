"""Shared runtime state: positions book, equity curve, audit event log."""
from __future__ import annotations

import itertools
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Optional

LEVELS = ("info", "entry", "exit", "override", "error")


@dataclass
class Position:
    symbol: str
    side: str
    qty: float
    entry: float
    stop: Optional[float]
    tp: Optional[float]
    opened_ts: float
    order_id: Optional[str] = None
    tf: str = ""

    def to_dict(self) -> dict:
        return {
            "symbol": self.symbol,
            "side": self.side,
            "qty": self.qty,
            "entry": self.entry,
            "stop_loss": self.stop,
            "take_profit": self.tp,
            "opened_ts": self.opened_ts,
            "order_id": self.order_id,
            "timeframe": self.tf,
        }


class PositionBook:
    def __init__(self, maxlen: int = 100) -> None:
        self._positions: dict[str, Position] = {}
        self._history: deque[dict] = deque(maxlen=maxlen)
        self._lock = threading.Lock()

    def open(self, *, symbol: str, side: str, qty: float, entry: float, stop: Any, tp: Any, order_id: Any = None, tf: str = "") -> Position:
        with self._lock:
            pos = Position(symbol=symbol, side=side, qty=float(qty), entry=float(entry),
                           stop=None if stop is None else float(stop),
                           tp=None if tp is None else float(tp),
                           opened_ts=time.time(), order_id=order_id, tf=tf)
            self._positions[symbol] = pos
            return pos

    def close(self, symbol: str, exit_price: float) -> Optional[dict]:
        with self._lock:
            pos = self._positions.pop(symbol, None)
            if pos is None:
                return None
            record = pos.to_dict()
            record["exit_price"] = float(exit_price)
            record["closed_ts"] = time.time()
            record["pnl"] = (float(exit_price) - pos.entry) * pos.qty if pos.side == "long" else (pos.entry - float(exit_price)) * pos.qty
            self._history.append(record)
            return record

    def list(self) -> list[dict]:
        with self._lock:
            return [p.to_dict() for p in self._positions.values()]

    def history(self, limit: int = 20) -> list[dict]:
        with self._lock:
            return list(self._history)[-limit:]


class EquityCurve:
    def __init__(self, maxlen: int = 288) -> None:
        self._points: deque[tuple[float, float]] = deque(maxlen=maxlen)
        self._lock = threading.Lock()

    def add(self, ts: float, equity: float) -> None:
        with self._lock:
            self._points.append((ts, float(equity)))

    def points(self, limit: int = 288) -> list[dict]:
        with self._lock:
            return [{"ts": ts, "equity": eq} for ts, eq in list(self._points)[-limit:]]


class EventLog:
    """Bounded, colour-coded audit log with polling/SSE fan-out."""

    def __init__(self, maxlen: int = 500) -> None:
        self._events: deque[dict] = deque(maxlen=maxlen)
        self._ids = itertools.count(1)
        self._lock = threading.Lock()

    def add(self, level: str, msg: str, **data: Any) -> dict:
        if level not in LEVELS:
            level = "info"
        event = {"id": next(self._ids), "ts": time.time(), "level": level, "msg": msg, **data}
        with self._lock:
            self._events.append(event)
        return event

    def since(self, last_id: int = 0, limit: int = 200) -> list[dict]:
        with self._lock:
            return [e for e in self._events if e["id"] > last_id][-limit:]

    def last_id(self) -> int:
        with self._lock:
            return self._events[-1]["id"] if self._events else 0

    def latest(self, limit: int = 100) -> list[dict]:
        with self._lock:
            return list(self._events)[-limit:]
