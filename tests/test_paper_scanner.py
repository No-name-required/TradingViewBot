"""Tests for the TrendRider market scanner, paper execution, and pause endpoints."""
from __future__ import annotations

import time
from typing import Any

from fastapi.testclient import TestClient

from backend.app import create_app
from backend.config import Settings
from backend.scanner import MarketScanner, analyze_symbol, compute_bracket
from backend.state import EquityCurve, EventLog, PositionBook
from tools.signal_runner import Candle, StrategyConfig


def _make_candles(closes: list[float], spread: float = 1.0, start_ms: int = 1_700_000_000_000) -> list[Candle]:
    tf_ms = 4 * 60 * 60 * 1000
    out: list[Candle] = []
    for i, c in enumerate(closes):
        out.append(
            Candle(
                timestamp=start_ms + i * tf_ms,
                open=c - spread * 0.2,
                high=c + spread,
                low=c - spread,
                close=c,
                volume=100.0,
            )
        )
    return out


class FakeBroker:
    def __init__(self, mode: str = "testnet") -> None:
        self.mode = mode
        self.orders: list[Any] = []

    def execute(self, payload: Any) -> dict[str, Any]:
        self.orders.append(payload)
        return {
            "status": "submitted" if self.mode != "dry_run" else "dry_run",
            "mode": self.mode,
            "order": {
                "symbol": payload.symbol,
                "side": "buy" if payload.event == "entry" else "sell",
                "amount": payload.qty,
            },
            "exchange_order": {
                "id": f"fake-{len(self.orders)}",
                "average": payload.price,
                "filled": payload.qty,
                "status": "closed",
            },
        }


def _make_settings(**overrides: Any) -> Settings:
    defaults: dict[str, Any] = {
        "webhook_key": "test-secret",
        "dry_run": True,
        "sandbox": True,
        "allow_live": False,
        "news_rss": (),
        "lse_api_key": "",
        "lse_news_url": "",
        "news_gate": True,
    }
    defaults.update(overrides)
    return Settings(**defaults)


def _bullish_candles(n: int = 260) -> list[Candle]:
    closes = [100.0 + i * 0.5 for i in range(n)]
    return _make_candles(closes, spread=2.0)


def _bearish_candles(n: int = 260) -> list[Candle]:
    closes = [300.0 - i * 0.5 for i in range(n)]
    return _make_candles(closes, spread=2.0)


def test_compute_bracket_sizes_risk_and_caps_leverage() -> None:
    cfg = StrategyConfig(atr_stop=1.7, rr_ratio=2.2, risk_pct=1.0, max_lev=3.0)
    b = compute_bracket(price=50_000.0, atr_value=1_000.0, equity=10_000.0, config=cfg)
    assert b["stop_loss"] == 48_300.0
    assert b["take_profit"] == 53_740.0
    # 1% of 10k = $100 risk / $1700 stop distance ≈ 0.05882
    assert 0.058 <= b["qty"] <= 0.059
    assert b["notional"] < 30_000.0


def test_analyze_symbol_detects_bullish_and_bearish() -> None:
    bull = analyze_symbol("BTCUSDT", _bullish_candles(), timeframe="4h", equity=10_000.0)
    assert bull["status"] == "ok"
    assert bull["setup"] in ("SIGNAL", "BULLISH")
    assert bull["conditions"]["ema_bull"] is True
    assert bull["conditions"]["above_trend"] is True
    assert bull["conditions"]["rsi_ok"] is True
    assert bull["conditions"]["rsi_overbought"] is True
    assert bull["score"] >= 60
    assert bull["bracket"]["stop_loss"] < bull["price"] < bull["bracket"]["take_profit"]

    bear = analyze_symbol("ETHUSDT", _bearish_candles(), timeframe="4h", equity=10_000.0)
    assert bear["setup"] == "BEARISH"
    assert bear["conditions"]["ema_bull"] is False
    assert bear["score"] <= 20


def test_analyze_symbol_sentiment_veto_reduces_score() -> None:
    neutral = analyze_symbol("BTCUSDT", _bullish_candles(), sentiment_ctx={"sentiment": 0.0, "veto": False, "items": 2})
    vetoed = analyze_symbol("BTCUSDT", _bullish_candles(), sentiment_ctx={"sentiment": -0.6, "veto": True, "items": 3})
    assert vetoed["sentiment"]["veto"] is True
    assert vetoed["score"] < neutral["score"]


def test_scanner_caches_and_sorts_results() -> None:
    calls = {"count": 0}

    def fake_fetch(symbol: str, tf: str, limit: int):
        calls["count"] += 1
        if symbol == "ETHUSDT":
            return _bullish_candles(), 230.0, 4.5, 1_000_000.0
        return _bearish_candles(), 170.0, -3.2, 500_000.0

    scanner = MarketScanner(symbols=("BTCUSDT", "ETHUSDT"), cache_ttl=60.0, fetcher=fake_fetch)
    res1 = scanner.scan("4h", equity=20_000.0)
    assert calls["count"] == 2
    assert res1["opportunities"][0]["symbol"] == "ETHUSDT"  # bullish ranked above bearish
    assert res1["summary"]["total"] == 2

    res2 = scanner.scan("4h", equity=20_000.0)
    assert calls["count"] == 2  # cache hit
    assert res2["scanned_at"] == res1["scanned_at"]

    scanner.scan("4h", equity=20_000.0, force=True)
    assert calls["count"] == 4


def test_paper_trade_and_close_flow_in_testnet() -> None:
    broker = FakeBroker(mode="testnet")
    book = PositionBook()
    curve = EquityCurve()
    curve.add(time.time(), 25_000.0)
    log = EventLog()

    def fake_fetch(symbol: str, tf: str, limit: int):
        return _bullish_candles(), 65_000.0, 2.1, 2_000_000.0

    scanner = MarketScanner(symbols=("BTCUSDT",), fetcher=fake_fetch)
    app = create_app(settings=_make_settings(), broker=broker, book=book, curve=curve, log=log, scanner=scanner)
    client = TestClient(app)

    # Execute paper entry
    resp = client.post(
        "/paper/trade",
        json={"symbol": "BTCUSDT", "side": "long", "price": 65000.0, "stop_loss": 63500.0, "take_profit": 68300.0, "risk_pct": 1.0},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "accepted"
    assert body["position"]["symbol"] == "BTCUSDT"
    assert len(broker.orders) == 1

    # Duplicate open position refused
    dup = client.post("/paper/trade", json={"symbol": "BTCUSDT", "price": 65100.0})
    assert dup.status_code == 409

    # /state shows open position and real risk metric
    st = client.get("/state").json()
    assert len(st["positions"]) == 1
    assert st["risk_used_pct"] > 0

    # Close paper position at higher price -> positive realized PnL
    close_resp = client.post("/paper/close", json={"symbol": "BTCUSDT", "price": 66000.0})
    assert close_resp.status_code == 200
    closed = close_resp.json()["closed"]
    assert closed["pnl"] > 0
    assert len(broker.orders) == 2

    st_after = client.get("/state").json()
    assert st_after["positions"] == []
    assert st_after["today_pnl"] > 0


def test_paper_endpoints_refused_in_live_mode() -> None:
    broker = FakeBroker(mode="live")
    app = create_app(settings=_make_settings(), broker=broker)
    client = TestClient(app)

    assert client.post("/paper/trade", json={"symbol": "BTCUSDT", "price": 65000.0}).status_code == 403
    assert client.post("/paper/close", json={"symbol": "BTCUSDT"}).status_code == 403
    assert broker.orders == []


def test_bot_pause_blocks_entry_webhooks_but_allows_exits() -> None:
    broker = FakeBroker(mode="testnet")
    app = create_app(settings=_make_settings(), broker=broker)
    client = TestClient(app)

    r_pause = client.post("/bot/pause", json={"paused": True})
    assert r_pause.status_code == 200
    assert r_pause.json()["paused"] is True
    assert client.get("/state").json()["paused"] is True

    base = {
        "key": "test-secret",
        "side": "long",
        "symbol": "BTCUSDT",
        "ticker": "BINANCE:BTCUSDT",
        "exchange": "BINANCE",
        "price": 65000.0,
        "qty": 0.01,
        "timeframe": "240",
        "time": "2026-12-20T12:00:00Z",
        "bar": 999,
    }
    entry_res = client.post("/webhook", json={**base, "event": "entry"})
    assert entry_res.status_code == 200
    assert entry_res.json()["status"] == "paused"
    assert len(broker.orders) == 0

    exit_res = client.post("/webhook", json={**base, "event": "exit"})
    assert exit_res.status_code == 200
    assert exit_res.json()["status"] == "accepted"
    assert len(broker.orders) == 1

    r_resume = client.post("/bot/pause", json={"paused": False})
    assert r_resume.json()["paused"] is False


def test_scanner_endpoint_returns_payload() -> None:
    def fake_fetch(symbol: str, tf: str, limit: int):
        return _bullish_candles(), 123.45, 1.5, 999_000.0

    scanner = MarketScanner(symbols=("SOLUSDT",), fetcher=fake_fetch)
    app = create_app(settings=_make_settings(), broker=FakeBroker(), scanner=scanner)
    client = TestClient(app)

    res = client.get("/scanner?timeframe=4h")
    assert res.status_code == 200
    data = res.json()
    assert data["timeframe"] == "4h"
    assert len(data["opportunities"]) == 1
    assert data["opportunities"][0]["symbol"] == "SOLUSDT"
