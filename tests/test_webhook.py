"""HTTP-level tests for the TrendRider webhook receiver (no network, no broker)."""
from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient

from backend.app import create_app
from backend.broker import BrokerError, UnsafeTradingModeError
from backend.config import Settings
from backend.news import NewsHub
from backend.service import IdempotencyStore


class FakeBroker:
    def __init__(self, fail_times: int = 0) -> None:
        self.mode = "dry_run"
        self.calls: list[Any] = []
        self.fail_times = fail_times

    def execute(self, payload: Any) -> dict[str, Any]:
        self.calls.append(payload)
        if self.fail_times > 0:
            self.fail_times -= 1
            raise BrokerError("simulated broker outage")
        return {"status": "dry_run", "mode": "dry_run", "order": {"symbol": "BTC/USDT", "side": "buy"}}


class VetoHub:
    """Minimal news hub stub: every ticker looks extremely bearish."""

    def context_for(self, *symbols: str, veto_threshold: float = -0.35) -> dict:
        return {"sentiment": -0.9, "veto": True, "ticker": "BTC", "items": 2}


def make_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "key": "test-secret",
        "event": "entry",
        "side": "long",
        "symbol": "BTCUSDT",
        "ticker": "BINANCE:BTCUSDT",
        "exchange": "BINANCE",
        "price": 45000.0,
        "qty": 0.0123,
        "stop_loss": 44000.0,
        "take_profit": 47000.0,
        "strategy": "TrendRider",
        "timeframe": "240",
        "time": "2026-12-18T12:00:00Z",
        "bar": 123456,
    }
    payload.update(overrides)
    return payload


def make_client(broker: FakeBroker | None = None, news_hub: Any = None) -> tuple[TestClient, FakeBroker]:
    broker = broker or FakeBroker()
    settings = Settings(webhook_key="test-secret", dry_run=True)
    app = create_app(settings=settings, broker=broker, news_hub=news_hub if news_hub is not None else NewsHub([]))
    return TestClient(app), broker


def test_health_reports_dry_run() -> None:
    client, _ = make_client()
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json()["status"] == "ok"
    assert resp.json()["mode"] == "dry_run"
    assert resp.json()["live_enabled"] is False


def test_app_refuses_unsafe_live_mode_at_startup() -> None:
    settings = Settings(
        webhook_key="test-secret",
        dry_run=False,
        sandbox=False,
        allow_live=False,
    )
    with pytest.raises(UnsafeTradingModeError):
        create_app(settings=settings, news_hub=NewsHub([]))


def test_valid_entry_is_accepted_and_dispatched() -> None:
    client, broker = make_client()
    resp = client.post("/webhook", json=make_payload())
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "accepted"
    assert body["idempotency_key"] == "BINANCE:BTCUSDT|entry|123456"
    assert body["broker"]["status"] == "dry_run"
    assert body["decision"]["action"] == "allow"
    assert len(broker.calls) == 1
    assert broker.calls[0].qty == 0.0123


def test_wrong_key_is_rejected_before_other_validation() -> None:
    client, broker = make_client()
    # Also invalid event/side/price/qty: must still be 401, proving key check is first.
    bad = {"key": "wrong", "event": "bogus", "side": "sideways", "qty": -1}
    resp = client.post("/webhook", json=bad)
    assert resp.status_code == 401
    assert resp.json()["detail"] == "invalid webhook key"
    assert broker.calls == []


def test_missing_key_is_rejected() -> None:
    client, broker = make_client()
    payload = make_payload()
    payload.pop("key")
    resp = client.post("/webhook", json=payload)
    assert resp.status_code == 401
    assert broker.calls == []


def test_non_string_key_is_rejected() -> None:
    client, broker = make_client()
    resp = client.post("/webhook", json=make_payload(key=12345))
    assert resp.status_code == 401
    assert broker.calls == []


def test_invalid_json_and_non_object_body() -> None:
    client, broker = make_client()
    resp = client.post("/webhook", content=b"{not json", headers={"content-type": "application/json"})
    assert resp.status_code == 400
    resp = client.post("/webhook", json=["not", "an", "object"])
    assert resp.status_code == 400
    assert broker.calls == []


def test_valid_key_unknown_event_is_rejected() -> None:
    client, broker = make_client()
    resp = client.post("/webhook", json=make_payload(event="cancel"))
    assert resp.status_code == 422
    body = resp.json()
    assert body["detail"] == "invalid payload"
    assert any("event" in e["loc"] for e in body["errors"])
    assert broker.calls == []


def test_valid_key_invalid_fields_are_rejected() -> None:
    client, broker = make_client()
    for patch in ({"side": "flat"}, {"qty": 0}, {"price": -5}, {"ticker": ""}):
        resp = client.post("/webhook", json=make_payload(**patch))
        assert resp.status_code == 422, patch
    assert broker.calls == []


def test_bearish_news_blocks_entry_but_exit_still_runs() -> None:
    client, broker = make_client(news_hub=VetoHub())
    entry = client.post("/webhook", json=make_payload(event="entry"))
    assert entry.status_code == 200
    body = entry.json()
    assert body["status"] == "blocked_by_sentiment"
    assert body["decision"]["veto"] is True
    assert broker.calls == []
    exit_resp = client.post("/webhook", json=make_payload(event="exit", bar=999))
    assert exit_resp.status_code == 200
    assert exit_resp.json()["status"] == "accepted"
    assert len(broker.calls) == 1


def test_duplicate_webhook_is_deduplicated() -> None:
    client, broker = make_client()
    payload = make_payload()
    first = client.post("/webhook", json=payload)
    second = client.post("/webhook", json=payload)
    assert first.status_code == 200 and first.json()["status"] == "accepted"
    assert second.status_code == 200 and second.json()["status"] == "duplicate"
    assert len(broker.calls) == 1


def test_same_bar_but_different_event_is_not_duplicate() -> None:
    client, broker = make_client()
    first = client.post("/webhook", json=make_payload(event="entry"))
    second = client.post("/webhook", json=make_payload(event="exit"))
    assert first.json()["status"] == "accepted"
    assert second.json()["status"] == "accepted"
    assert len(broker.calls) == 2


def test_broker_failure_returns_502_and_allows_retry() -> None:
    broker = FakeBroker(fail_times=1)
    client, broker = make_client(broker)
    payload = make_payload()
    first = client.post("/webhook", json=payload)
    assert first.status_code == 502
    assert first.json()["status"] == "broker_error"
    retry = client.post("/webhook", json=payload)
    assert retry.status_code == 200
    assert retry.json()["status"] == "accepted"
    assert len(broker.calls) == 2


def test_state_and_audit_log_after_entry() -> None:
    client, _ = make_client()
    client.post("/webhook", json=make_payload())
    state = client.get("/state").json()
    assert state["positions"] and state["positions"][0]["symbol"] == "BTCUSDT"
    assert state["positions"][0]["entry"] == 45000.0
    assert state["signal_state"] == "IN POSITION"
    levels = [e["level"] for e in client.get("/events").json()["events"]]
    assert "info" in levels and "entry" in levels


def test_decision_preview_endpoint() -> None:
    client, _ = make_client()
    resp = client.post("/decision/preview", json={"event": "entry", "side": "long", "symbol": "BTCUSDT", "sentiment": -0.8})
    assert resp.json()["decision"]["action"] == "block"
    resp = client.post("/decision/preview", json={"event": "entry", "side": "long", "symbol": "BTCUSDT", "sentiment": 0.5})
    assert resp.json()["decision"]["confirmed"] is True


def test_idempotency_store_ttl_and_release() -> None:
    now = [1000.0]
    store = IdempotencyStore(ttl_seconds=10, max_entries=2, clock=lambda: now[0])
    assert store.reserve("a") is True
    assert store.reserve("a") is False
    store.release("a")
    assert store.reserve("a") is True
    now[0] += 11
    assert store.reserve("a") is True  # expired entry was pruned
    assert store.reserve("b") is True
    assert store.reserve("c") is True  # max_entries=2 evicts oldest


def test_empty_configured_webhook_key_still_returns_401() -> None:
    broker = FakeBroker()
    settings = Settings(webhook_key="", dry_run=True)
    app = create_app(settings=settings, broker=broker, news_hub=NewsHub([]))
    client = TestClient(app)
    resp = client.post("/webhook", json=make_payload(key=""))
    assert resp.status_code == 401
    assert broker.calls == []


def test_heartbeat_uses_broker_mode_for_binance_sandbox(monkeypatch: pytest.MonkeyPatch) -> None:
    import sys

    sandbox_flags: list[bool] = []

    class _FakeResp:
        status_code = 200

    class _FakeRequests:
        @staticmethod
        def get(url, timeout=None, headers=None):
            return _FakeResp()

    class _FakeExchange:
        def set_sandbox_mode(self, flag: bool) -> None:
            sandbox_flags.append(flag)

        def fetch_time(self) -> int:
            return 123

    class _FakeCCXT:
        @staticmethod
        def binance(cfg):
            return _FakeExchange()

    monkeypatch.setitem(sys.modules, "requests", _FakeRequests)
    monkeypatch.setitem(sys.modules, "ccxt", _FakeCCXT)

    # Dry-run broker with sandbox=False must still probe sandbox (not live).
    settings = Settings(webhook_key="test-secret", dry_run=True, sandbox=False, allow_live=False)
    app = create_app(settings=settings, broker=FakeBroker(), news_hub=NewsHub([]))
    resp = TestClient(app).get("/heartbeat")
    assert resp.status_code == 200
    assert resp.json()["binance"]["ok"] is True
    assert sandbox_flags == [True]
