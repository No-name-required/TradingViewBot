"""Webhook de-duplication and broker dispatch."""
from __future__ import annotations

import logging
import threading
import time
from typing import Any, Callable

from .broker import BrokerError, CCXTBroker
from .config import Settings
from .models import WebhookPayload

LOGGER = logging.getLogger("trendrider.service")


def make_idempotency_key(payload: WebhookPayload) -> str:
    """Dedupe key requested by the engine checklist: ticker + event + bar."""
    return f"{payload.ticker}|{payload.event}|{payload.bar}"


class IdempotencyStore:
    """Small in-memory TTL store with atomic reserve/release.

    Good enough for one webhook worker. For multiple workers/replicas use a
    shared store (Redis or SQLite/Postgres unique constraint) instead.
    """

    def __init__(
        self,
        ttl_seconds: int = 86_400,
        max_entries: int = 10_000,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.ttl_seconds = max(1, int(ttl_seconds))
        self.max_entries = max(1, int(max_entries))
        self._clock = clock
        self._entries: dict[str, float] = {}  # key -> expiry unix time
        self._lock = threading.Lock()

    def _prune(self, now: float) -> None:
        expired = [k for k, exp in self._entries.items() if exp <= now]
        for k in expired:
            self._entries.pop(k, None)
        while len(self._entries) >= self.max_entries:
            # dict preserves insertion order; drop the oldest reservation
            self._entries.pop(next(iter(self._entries)), None)

    def reserve(self, key: str) -> bool:
        now = self._clock()
        with self._lock:
            self._prune(now)
            if key in self._entries:
                return False
            self._entries[key] = now + self.ttl_seconds
            return True

    def release(self, key: str) -> None:
        with self._lock:
            self._entries.pop(key, None)

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)


class WebhookService:
    def __init__(
        self,
        settings: Settings,
        broker: CCXTBroker | Any,
        store: IdempotencyStore | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self.settings = settings
        self.broker = broker
        self.store = store or IdempotencyStore(
            ttl_seconds=settings.idempotency_ttl_seconds,
            max_entries=settings.idempotency_max_entries,
        )
        self.log = logger or LOGGER

    def handle(self, payload: WebhookPayload) -> dict[str, Any]:
        key = make_idempotency_key(payload)
        if not self.store.reserve(key):
            self.log.info("Duplicate webhook ignored: %s", key)
            return {"status": "duplicate", "idempotency_key": key}

        try:
            broker_result = self.broker.execute(payload)
        except BrokerError:
            # Allow TradingView / a retry to deliver the same event again.
            self.store.release(key)
            raise
        except Exception:
            self.store.release(key)
            raise

        self.log.info(
            "Webhook processed: %s event=%s side=%s qty=%s status=%s",
            payload.ticker,
            payload.event,
            payload.side,
            payload.qty,
            broker_result.get("status") if isinstance(broker_result, dict) else "unknown",
        )
        return {"status": "accepted", "idempotency_key": key, "broker": broker_result}
