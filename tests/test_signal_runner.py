"""Tests for the standalone TrendRider signal runner (no live network)."""
from __future__ import annotations

import json

import httpx
import pytest

from tools import signal_runner as sr


# ═══════════════════════════════════════════════════════════════════════════════
#  FIXTURES / HELPERS
# ═══════════════════════════════════════════════════════════════════════════════
def make_candles(
    closes: list[float],
    spread: float = 1.0,
    start_ts: int = 1_000_000,
) -> list[sr.Candle]:
    out = []
    for i, close in enumerate(closes):
        out.append(
            sr.Candle(
                timestamp=start_ts + i * sr.TIMEFRAME_MS,
                open=float(close),
                high=float(close) + spread,
                low=float(close) - spread,
                close=float(close),
            )
        )
    return out


def entry_candles() -> list[sr.Candle]:
    """200 flat bars at 100 then one bar at 101 -> EMA21 crosses above EMA55."""
    return make_candles([100.0] * 200 + [101.0], spread=1.0)


def entry_event() -> sr.SignalEvent:
    event = sr.evaluate(entry_candles(), None, sr.StrategyConfig(), "BTCUSDT")
    assert event is not None
    return event


def below_trend_cross_candles() -> list[sr.Candle]:
    """EMA21 crosses above EMA55 while close is still below EMA200."""
    closes = [100.0] * 200 + [80.0] * 10 + [80.0 + 0.5 * i for i in range(1, 31)]
    return make_candles(closes, spread=1.0)


# ═══════════════════════════════════════════════════════════════════════════════
#  INDICATORS — hand-computed fixtures
# ═══════════════════════════════════════════════════════════════════════════════
def test_ema_matches_pine_seed_and_recursion():
    # SMA(1,2,3)=2; alpha=2/(3+1)=0.5 -> 0.5*4+0.5*2=3; 0.5*5+0.5*3=4
    assert sr.ema([1, 2, 3, 4, 5], 3) == [None, None, 2.0, 3.0, 4.0]
    assert sr.ema([1, 2], 3) == [None, None]
    with pytest.raises(ValueError):
        sr.ema([1, 2, 3], 0)


def test_rsi_wilder_hand_computed():
    # closes [10,11,10,12,11,13], n=3:
    # gains  [-,1,0,2,0,2], losses [-,0,1,0,1,0]
    # bar 3: avg gain=1, avg loss=1/3 -> RSI=75
    # bar 4: avg gain=2/3, avg loss=5/9 -> RSI=100-100/2.2 = 600/11
    # bar 5: avg gain=10/9, avg loss=10/27 -> rs=3 -> RSI=75
    values = sr.rsi([10, 11, 10, 12, 11, 13], 3)
    assert values[:3] == [None, None, None]
    assert values[3] == pytest.approx(75.0)
    assert values[4] == pytest.approx(600.0 / 11.0)
    assert values[5] == pytest.approx(75.0)


def test_rsi_edge_cases_match_pine():
    assert sr.rsi([1, 2, 3, 4, 5], 3)[3] == 100.0  # no losses
    assert sr.rsi([5, 4, 3, 2, 1], 3)[3] == 0.0  # no gains
    assert sr.rsi([10, 10, 10, 10, 10], 3)[3] == 100.0  # Pine down == 0 ? 100
    assert sr.rsi([1, 2, 3], 3) == [None, None, None]


def test_atr_wilder_hand_computed():
    # TRs: 2, 2, 4, 3, 3
    # ATR(3): seed=(2+2+4)/3=8/3
    # next=(1/3)*3+(2/3)*(8/3)=25/9
    # next=(1/3)*3+(2/3)*(25/9)=77/27
    highs = [10, 11, 12, 13, 12]
    lows = [8, 9, 8, 10, 9]
    closes = [9, 10, 11, 12, 10]
    values = sr.atr(highs, lows, closes, 3)
    assert values[:2] == [None, None]
    assert values[2] == pytest.approx(8.0 / 3.0)
    assert values[3] == pytest.approx(25.0 / 9.0)
    assert values[4] == pytest.approx(77.0 / 27.0)
    assert sr.atr([10], [8], [9], 3) == [None]


# ═══════════════════════════════════════════════════════════════════════════════
#  SIGNAL ENGINE
# ═══════════════════════════════════════════════════════════════════════════════
def test_entry_on_ema_cross_with_expected_bracket_and_qty():
    candles = entry_candles()
    event = sr.evaluate(candles, None, sr.StrategyConfig(), "BTCUSDT")
    assert event is not None
    assert event.event == "entry"
    assert event.side == "long"
    assert event.symbol == "BTCUSDT"
    assert event.price == 101.0
    # ATR(14)=2.0 -> stop=101-3.4=97.6; target=101+3.4*2.2=108.48
    assert event.stop_loss == pytest.approx(97.6)
    assert event.take_profit == pytest.approx(108.48)
    # risk qty = 10000*1%/3.4 = 29.4118, cap = 30000/101 = 297.03
    assert event.qty == pytest.approx(100.0 / 3.4)
    assert event.bar == candles[-1].timestamp
    assert event.time == sr.iso_time(candles[-1].timestamp)
    assert event.reason == "cross"


def test_no_entry_without_fresh_cross():
    # Flat 200 bars: EMAs equal, no cross.
    assert sr.evaluate(make_candles([100.0] * 200), None, sr.StrategyConfig(), "BTCUSDT") is None
    # Cross happened on bar 201; bar 202 is no longer a crossover.
    candles = make_candles([100.0] * 200 + [101.0, 102.0])
    assert sr.evaluate(candles, None, sr.StrategyConfig(), "BTCUSDT") is None


def test_trend_filter_blocks_entry_and_can_be_disabled():
    candles = below_trend_cross_candles()
    closes = [c.close for c in candles]
    assert closes[-1] < sr.ema(closes, 200)[-1]
    assert sr.evaluate(candles, None, sr.StrategyConfig(), "BTCUSDT") is None
    event = sr.evaluate(
        candles, None, sr.StrategyConfig(use_trend=False), "BTCUSDT"
    )
    assert event is not None and event.event == "entry"


def test_use_trend_false_allows_entry_before_ema200_warmed_up():
    candles = make_candles([100.0] * 60 + [101.0], spread=1.0)
    assert sr.ema([c.close for c in candles], 200)[-1] is None
    assert sr.evaluate(candles, None, sr.StrategyConfig(use_trend=True), "BTCUSDT") is None
    event = sr.evaluate(candles, None, sr.StrategyConfig(use_trend=False), "BTCUSDT")
    assert event is not None and event.event == "entry"


def test_rsi_filter_blocks_when_threshold_not_met():
    candles = entry_candles()
    # RSI is 100 on this fixture; strict ">" means 100 does not pass 100.
    assert sr.evaluate(candles, None, sr.StrategyConfig(rsi_long_min=100.0), "BTCUSDT") is None
    event = sr.evaluate(candles, None, sr.StrategyConfig(rsi_long_min=99.0), "BTCUSDT")
    assert event is not None


def test_sizing_risk_cap_and_leverage_cap():
    # Risk-based sizing is smaller than the 3x notional cap on the standard fixture.
    event = entry_event()
    assert event.qty == pytest.approx((10_000.0 * 0.01) / (101.0 - 97.6))

    # Tiny ATR makes the 1% risk quantity huge; the 3x notional cap must bind.
    closes = [100.0] * 200 + [101.0]
    candles = [
        sr.Candle(
            timestamp=1_000_000 + i * sr.TIMEFRAME_MS,
            open=float(c),
            high=float(c) + 0.01,
            low=float(c) - 0.01,
            close=float(c),
        )
        for i, c in enumerate(closes)
    ]
    capped = sr.evaluate(candles, None, sr.StrategyConfig(), "BTCUSDT")
    assert capped is not None
    cap_qty = 10_000.0 * 3.0 / 101.0
    risk_qty = (10_000.0 * 0.01) / (101.0 - capped.stop_loss)
    assert risk_qty > cap_qty
    assert capped.qty == pytest.approx(cap_qty)

    # Equity is configurable (default 10,000).
    smaller = sr.evaluate(
        entry_candles(), None, sr.StrategyConfig(equity=5_000.0), "BTCUSDT"
    )
    assert smaller is not None
    assert smaller.qty == pytest.approx(event.qty / 2.0)


def _position_for(candles: list[sr.Candle], stop: float = 97.6, target: float = 108.48) -> sr.Position:
    last = candles[-1]
    return sr.Position(
        side="long",
        qty=0.5,
        entry_price=last.close,
        stop_loss=stop,
        take_profit=target,
        entry_bar=last.timestamp,
        entry_time=sr.iso_time(last.timestamp),
    )


def _next_bar(candles: list[sr.Candle], high: float, low: float, close: float, open_: float = 100.0) -> sr.Candle:
    ts = candles[-1].timestamp + sr.TIMEFRAME_MS
    return sr.Candle(ts, open_, high, low, close)


def test_exit_stop_hit_uses_low_and_keeps_bracket():
    candles = entry_candles()
    position = _position_for(candles)
    candles = candles + [_next_bar(candles, high=102.0, low=97.0, close=98.0)]
    event = sr.evaluate(candles, position, sr.StrategyConfig(), "BTCUSDT")
    assert event is not None
    assert event.event == "exit"
    assert event.side == "long"
    assert event.price == pytest.approx(97.6)
    assert event.qty == 0.5
    assert event.stop_loss == pytest.approx(97.6)
    assert event.take_profit == pytest.approx(108.48)
    assert event.reason == "stop"
    assert event.bar == candles[-1].timestamp


def test_exit_target_hit_uses_high():
    candles = entry_candles()
    position = _position_for(candles)
    candles = candles + [_next_bar(candles, high=109.0, low=100.0, close=108.0)]
    event = sr.evaluate(candles, position, sr.StrategyConfig(), "BTCUSDT")
    assert event is not None
    assert event.event == "exit"
    assert event.price == pytest.approx(108.48)
    assert event.reason == "target"


def test_exit_on_close_below_stop():
    candles = entry_candles()
    position = _position_for(candles)
    candles = candles + [_next_bar(candles, high=99.0, low=96.0, close=97.0)]
    event = sr.evaluate(candles, position, sr.StrategyConfig(), "BTCUSDT")
    assert event is not None
    assert event.event == "exit"
    assert event.reason == "stop"
    assert event.price == pytest.approx(97.6)


def test_exit_stop_wins_when_both_levels_hit_same_bar():
    candles = entry_candles()
    position = _position_for(candles)
    candles = candles + [_next_bar(candles, high=110.0, low=97.0, close=100.0)]
    event = sr.evaluate(candles, position, sr.StrategyConfig(), "BTCUSDT")
    assert event is not None
    assert event.reason == "stop"
    assert event.price == pytest.approx(97.6)


def test_no_exit_on_entry_bar():
    candles = entry_candles()
    position = _position_for(candles)
    next_bar = _next_bar(candles, high=110.0, low=90.0, close=100.0)
    position = sr.Position(
        side=position.side,
        qty=position.qty,
        entry_price=position.entry_price,
        stop_loss=position.stop_loss,
        take_profit=position.take_profit,
        entry_bar=next_bar.timestamp,
        entry_time=position.entry_time,
    )
    assert sr.evaluate(candles + [next_bar], position, sr.StrategyConfig(), "BTCUSDT") is None


def test_no_duplicate_entry_while_position_open():
    candles = entry_candles()
    # Position opened on the previous bar; last bar still shows a fresh cross setup
    # in isolation, but an open position suppresses entry signals.
    position = sr.Position(
        side="long",
        qty=0.5,
        entry_price=100.0,
        stop_loss=90.0,
        take_profit=120.0,
        entry_bar=candles[-2].timestamp,
        entry_time=sr.iso_time(candles[-2].timestamp),
    )
    assert sr.evaluate(candles, position, sr.StrategyConfig(), "BTCUSDT") is None


# ═══════════════════════════════════════════════════════════════════════════════
#  PAYLOAD / POSTER / URL SAFETY
# ═══════════════════════════════════════════════════════════════════════════════
def test_build_payload_matches_readme_shape():
    event = entry_event()
    payload = sr.build_payload(event, "test-key")
    assert list(payload.keys()) == [
        "key",
        "event",
        "side",
        "symbol",
        "ticker",
        "exchange",
        "price",
        "qty",
        "stop_loss",
        "take_profit",
        "strategy",
        "timeframe",
        "time",
        "bar",
    ]
    assert payload["key"] == "test-key"
    assert payload["event"] == "entry"
    assert payload["side"] == "long"
    assert payload["symbol"] == "BTCUSDT"
    assert payload["ticker"] == "BINANCE:BTCUSDT"
    assert payload["exchange"] == "BINANCE"
    assert payload["price"] == 101.0
    assert payload["qty"] == pytest.approx(100.0 / 3.4)
    assert payload["stop_loss"] == pytest.approx(97.6)
    assert payload["take_profit"] == pytest.approx(108.48)
    assert payload["strategy"] == "TrendRider"
    assert payload["timeframe"] == "240"
    assert payload["time"] == event.time
    assert payload["bar"] == event.bar
    assert isinstance(payload["bar"], int)


def test_redact_payload_masks_key():
    payload = sr.build_payload(entry_event(), "super-secret")
    redacted = sr.redact_payload(payload)
    assert redacted["key"] == "<redacted>"
    assert "super-secret" not in json.dumps(redacted)
    assert payload["key"] == "super-secret"  # original untouched


def test_target_url_default_and_validation():
    assert sr.resolve_target_url({}) == sr.DEFAULT_TARGET_URL
    assert (
        sr.resolve_target_url({"TRENDRIDER_TARGET_URL": " http://localhost:8000/webhook "})
        == "http://localhost:8000/webhook"
    )
    assert sr.validate_target_url("http://127.0.0.1:8000/webhook", {}) == "http://127.0.0.1:8000/webhook"
    assert sr.validate_target_url("http://localhost:8000/webhook", {}) == "http://localhost:8000/webhook"
    assert sr.validate_target_url("http://[::1]:8000/webhook", {}) == "http://[::1]:8000/webhook"

    with pytest.raises(sr.PosterError):
        sr.validate_target_url("https://example.com/webhook", {})
    with pytest.raises(sr.PosterError):
        sr.validate_target_url("https://example.com/webhook", {"TRENDRIDER_ALLOW_REMOTE": "1"})
    assert (
        sr.validate_target_url(
            "https://example.com/webhook", {"TRENDRIDER_ALLOW_REMOTE": "true"}
        )
        == "https://example.com/webhook"
    )
    with pytest.raises(sr.PosterError):
        sr.validate_target_url("", {})


def _test_env() -> dict[str, str]:
    return {
        "TRENDRIDER_WEBHOOK_KEY": "test-secret-key",
        "TRENDRIDER_TARGET_URL": "http://127.0.0.1:8000/webhook",
    }


def test_send_event_checks_health_then_posts_and_never_logs_key(caplog):
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok", "mode": "testnet"})
        if request.url.path == "/webhook":
            return httpx.Response(200, json={"status": "accepted"})
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        with caplog.at_level("INFO", logger=sr.LOGGER.name):
            status = sr.send_event(entry_event(), env=_test_env(), client=client)

    assert status == 200
    assert len(requests) == 2
    assert requests[0].method == "GET"
    assert str(requests[0].url) == "http://127.0.0.1:8000/health"
    assert requests[1].method == "POST"
    assert str(requests[1].url) == "http://127.0.0.1:8000/webhook"
    body = json.loads(requests[1].content)
    assert body["key"] == "test-secret-key"
    assert body["event"] == "entry"
    assert body["symbol"] == "BTCUSDT"
    assert body["ticker"] == "BINANCE:BTCUSDT"
    assert "status=200" in caplog.text
    assert "test-secret-key" not in caplog.text


def test_send_event_refuses_when_mode_is_not_testnet():
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/health":
            return httpx.Response(
                200, json={"status": "ok", "mode": "dry_run", "live_enabled": False}
            )
        raise AssertionError("webhook must not be called when mode is not testnet")

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(sr.PosterError, match="not 'testnet'"):
            sr.send_event(entry_event(), env=_test_env(), client=client)
    assert [r.url.path for r in requests] == ["/health"]


def test_send_event_refuses_missing_key_without_network():
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no request should be made without a key")

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(sr.PosterError, match="TRENDRIDER_WEBHOOK_KEY"):
            sr.send_event(
                entry_event(),
                env={"TRENDRIDER_TARGET_URL": "http://127.0.0.1:8000/webhook"},
                client=client,
            )


def test_send_event_refuses_remote_url_without_explicit_opt_in():
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("remote request must be refused")

    env = {
        "TRENDRIDER_WEBHOOK_KEY": "test-secret-key",
        "TRENDRIDER_TARGET_URL": "https://example.com/webhook",
    }
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(sr.PosterError, match="TRENDRIDER_ALLOW_REMOTE=true"):
            sr.send_event(entry_event(), env=env, client=client)


def test_send_event_allows_remote_with_explicit_opt_in():
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/health":
            return httpx.Response(200, json={"mode": "testnet"})
        return httpx.Response(200, json={"status": "accepted"})

    env = {
        "TRENDRIDER_WEBHOOK_KEY": "test-secret-key",
        "TRENDRIDER_TARGET_URL": "https://example.com/webhook",
        "TRENDRIDER_ALLOW_REMOTE": "true",
    }
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        assert sr.send_event(entry_event(), env=env, client=client) == 200
    assert [str(r.url) for r in requests] == [
        "https://example.com/health",
        "https://example.com/webhook",
    ]


def test_send_event_refuses_empty_target_url():
    env = {
        "TRENDRIDER_WEBHOOK_KEY": "test-secret-key",
        "TRENDRIDER_TARGET_URL": "",
    }
    with pytest.raises(sr.PosterError, match="empty"):
        sr.send_event(entry_event(), env=env)


def test_send_event_refuses_unreachable_health():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(sr.PosterError, match="health check failed"):
            sr.send_event(entry_event(), env=_test_env(), client=client)


def test_send_event_propagates_http_failure_status(caplog):
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/health":
            return httpx.Response(200, json={"mode": "testnet"})
        return httpx.Response(401, json={"detail": "invalid webhook key"})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        with caplog.at_level("INFO", logger=sr.LOGGER.name):
            with pytest.raises(sr.PosterError, match="HTTP 401"):
                sr.send_event(entry_event(), env=_test_env(), client=client)
    assert [r.url.path for r in requests] == ["/health", "/webhook"]
    assert "webhook POST status=401" in caplog.text


def test_send_event_creates_client_with_timeout(monkeypatch):
    created = []

    class FakeClient:
        def __init__(self, timeout=None):
            self.timeout = timeout
            self.closed = False
            created.append(self)

        def get(self, url, timeout=None):
            assert timeout == sr.HTTP_TIMEOUT
            return httpx.Response(200, json={"mode": "testnet"})

        def post(self, url, json=None, timeout=None):
            assert timeout == sr.HTTP_TIMEOUT
            return httpx.Response(200, json={"status": "accepted"})

        def close(self):
            self.closed = True

    monkeypatch.setattr(sr.httpx, "Client", FakeClient)
    assert sr.send_event(entry_event(), env=_test_env()) == 200
    assert len(created) == 1
    assert created[0].timeout == sr.HTTP_TIMEOUT
    assert created[0].closed is True


# ═══════════════════════════════════════════════════════════════════════════════
#  CANDLES / STATE / RUN MODES
# ═══════════════════════════════════════════════════════════════════════════════
def test_closed_candles_drop_the_open_bar():
    rows = [
        [0, 1, 2, 0.5, 1.5, 10],
        [sr.TIMEFRAME_MS, 1.5, 2.5, 1.0, 2.0, 20],
        [2 * sr.TIMEFRAME_MS, 2.0, 3.0, 1.5, 2.5, 30],
    ]
    # Third bar opens at 2*4h and closes at 3*4h; at 2*4h+1s it is still open.
    candles = sr.closed_candles_from_ohlcv(rows, now_ms=2 * sr.TIMEFRAME_MS + 1000)
    assert [c.timestamp for c in candles] == [0, sr.TIMEFRAME_MS]
    assert candles[1].close == 2.0
    # Exactly at the close boundary it counts as closed.
    candles = sr.closed_candles_from_ohlcv(rows, now_ms=3 * sr.TIMEFRAME_MS)
    assert len(candles) == 3


def test_fetch_closed_candles_uses_ccxt_public_ohlcv():
    class FakeExchange:
        def __init__(self):
            self.calls = []

        def fetch_ohlcv(self, symbol, timeframe, limit=None):
            self.calls.append((symbol, timeframe, limit))
            return [
                [0, 1, 2, 0.5, 1.5, 10],
                [sr.TIMEFRAME_MS, 1.5, 2.5, 1.0, 2.0, 20],
                [2 * sr.TIMEFRAME_MS, 2.0, 3.0, 1.5, 2.5, 30],
            ]

    fake = FakeExchange()
    candles = sr.fetch_closed_candles(
        "ETHUSDT",
        limit=100,
        now_ms=2 * sr.TIMEFRAME_MS + 1000,
        exchange=fake,
    )
    assert fake.calls == [("ETH/USDT", "4h", 100)]
    assert len(candles) == 2
    assert sr.to_ccxt_symbol("BTCUSDT") == "BTC/USDT"


def test_fetch_closed_candles_paginates_to_requested_history():
    class PagedExchange:
        def __init__(self):
            self.calls = []
            self.rows = [
                [i * sr.TIMEFRAME_MS, 1.0, 2.0, 0.5, 1.5, 10]
                for i in range(2500)
            ]

        def fetch_ohlcv(self, symbol, timeframe, since=None, limit=None):
            self.calls.append((symbol, timeframe, since, limit))
            if since is None:
                start = max(0, len(self.rows) - limit)
            else:
                start = max(0, int(since) // sr.TIMEFRAME_MS)
            end = min(len(self.rows), start + limit)
            return self.rows[start:end]

    fake = PagedExchange()
    now_ms = 2500 * sr.TIMEFRAME_MS + 1000
    candles = sr.fetch_closed_candles(
        "BTCUSDT",
        limit=2000,
        now_ms=now_ms,
        exchange=fake,
    )
    assert sr.DEFAULT_LIMIT == 2000
    assert fake.calls == [
        ("BTC/USDT", "4h", None, 1000),
        ("BTC/USDT", "4h", 500 * sr.TIMEFRAME_MS, 1000),
    ]
    assert len(candles) == 2000
    assert candles[0].timestamp == 500 * sr.TIMEFRAME_MS
    assert candles[-1].timestamp == 2499 * sr.TIMEFRAME_MS
    # Ordered, deduplicated history.
    assert [c.timestamp for c in candles] == sorted(c.timestamp for c in candles)


def test_state_roundtrip_and_restart_does_not_double_enter(tmp_path):
    candles = entry_candles()
    state = sr.new_state()
    sym_state = sr.ensure_symbol_state(state, "BTCUSDT")
    sent: list[sr.SignalEvent] = []
    events = sr.process_symbol_bars(
        "BTCUSDT", candles, sym_state, sr.StrategyConfig(), lambda e: (sent.append(e), True)[1]
    )
    assert [e.event for e in events] == ["entry"]
    assert sym_state["last_bar"] == candles[-1].timestamp
    assert sym_state["position"]["qty"] == pytest.approx(events[0].qty)

    path = tmp_path / "state.json"
    sr.save_state(state, path)
    raw = path.read_text(encoding="utf-8")
    assert "key" not in raw
    loaded = sr.load_state(path)
    sym_loaded = sr.ensure_symbol_state(loaded, "BTCUSDT")
    sent_again: list[sr.SignalEvent] = []
    events_again = sr.process_symbol_bars(
        "BTCUSDT",
        candles,
        sym_loaded,
        sr.StrategyConfig(),
        lambda e: (sent_again.append(e), True)[1],
    )
    assert events_again == []
    assert sent_again == []
    assert sym_loaded["position"] is not None
    assert sym_loaded["last_bar"] == candles[-1].timestamp


def test_process_symbol_bars_exit_clears_position(tmp_path):
    candles = entry_candles()
    entry = sr.evaluate(candles, None, sr.StrategyConfig(), "BTCUSDT")
    assert entry is not None
    position = sr.Position(
        side="long",
        qty=entry.qty,
        entry_price=entry.price,
        stop_loss=entry.stop_loss,
        take_profit=entry.take_profit,
        entry_bar=entry.bar,
        entry_time=entry.time,
    )
    state = sr.new_state()
    sym_state = sr.ensure_symbol_state(state, "BTCUSDT")
    sym_state["last_bar"] = entry.bar
    sym_state["position"] = sr.position_to_dict(position)

    exit_bar = _next_bar(candles, high=102.0, low=97.0, close=98.0)
    sent: list[sr.SignalEvent] = []
    events = sr.process_symbol_bars(
        "BTCUSDT",
        candles + [exit_bar],
        sym_state,
        sr.StrategyConfig(),
        lambda e: (sent.append(e), True)[1],
    )
    assert [e.event for e in events] == ["exit"]
    assert events[0].reason == "stop"
    assert sym_state["position"] is None
    assert sym_state["last_bar"] == exit_bar.timestamp


def test_failed_send_keeps_state_for_retry():
    candles = entry_candles()
    state = sr.new_state()
    sym_state = sr.ensure_symbol_state(state, "BTCUSDT")
    events = sr.process_symbol_bars(
        "BTCUSDT", candles, sym_state, sr.StrategyConfig(), lambda e: False
    )
    assert events == []
    assert sym_state["last_bar"] is None
    assert sym_state["position"] is None


def test_select_bars_to_process_first_run_latest_and_then_new_bars():
    candles = make_candles([100.0] * 10)
    assert sr.select_bars_to_process(candles, None) == [candles[-1]]
    assert sr.select_bars_to_process(candles, candles[-1].timestamp) == []
    newer = sr.select_bars_to_process(candles, candles[-3].timestamp)
    assert newer == candles[-2:]
    # If the state is older than the fetched window, only the latest bar is used.
    older_than_window = sr.select_bars_to_process(candles, candles[0].timestamp - 1)
    assert older_than_window == [candles[-1]]


def test_run_once_without_send_prints_redacted_event_and_writes_nothing(
    tmp_path, capsys
):
    candles = entry_candles()
    state = sr.new_state()
    state_path = tmp_path / "state.json"

    def fail_sender(event):
        raise AssertionError("must not POST without --send")

    events = sr.run_once(
        ["BTCUSDT"],
        sr.StrategyConfig(),
        state,
        state_path,
        send=False,
        fetch_fn=lambda symbol: candles,
        sender=fail_sender,
        env={"TRENDRIDER_WEBHOOK_KEY": "super-secret-test"},
    )
    assert len(events) == 1
    out = capsys.readouterr().out
    assert "entry signal" in out
    assert "<redacted>" in out
    assert "super-secret-test" not in out
    assert not state_path.exists()


def test_run_once_with_send_posts_and_persists_state(tmp_path):
    candles = entry_candles()
    state = sr.new_state()
    state_path = tmp_path / "state.json"
    sent: list[sr.SignalEvent] = []

    def fake_sender(event):
        sent.append(event)
        return 200

    events = sr.run_once(
        ["BTCUSDT"],
        sr.StrategyConfig(),
        state,
        state_path,
        send=True,
        fetch_fn=lambda symbol: candles,
        sender=fake_sender,
        env={"TRENDRIDER_WEBHOOK_KEY": "super-secret-test"},
    )
    assert len(events) == 1
    assert len(sent) == 1
    assert state_path.exists()
    loaded = sr.load_state(state_path)
    assert loaded["symbols"]["BTCUSDT"]["position"]["entry_bar"] == candles[-1].timestamp


def test_run_cycle_polls_only_new_bars_and_saves_state(tmp_path):
    candles = entry_candles()
    state = sr.new_state()
    state_path = tmp_path / "state.json"
    sent: list[sr.SignalEvent] = []

    def fake_sender(event):
        sent.append(event)
        return 200

    first = sr.run_cycle(
        ["BTCUSDT"],
        sr.StrategyConfig(),
        state,
        state_path,
        fetch_fn=lambda symbol: candles,
        sender=fake_sender,
    )
    second = sr.run_cycle(
        ["BTCUSDT"],
        sr.StrategyConfig(),
        state,
        state_path,
        fetch_fn=lambda symbol: candles,
        sender=fake_sender,
    )
    assert [e.event for e in first] == ["entry"]
    assert second == []
    assert len(sent) == 1
    assert state_path.exists()


# ═══════════════════════════════════════════════════════════════════════════════
#  ERROR HANDLING / STATE SAFETY
# ═══════════════════════════════════════════════════════════════════════════════
def _state_at_previous_bar(candles, symbol="BTCUSDT"):
    state = sr.new_state()
    sym_state = sr.ensure_symbol_state(state, symbol)
    sym_state["last_bar"] = candles[-2].timestamp
    return state


def test_failed_post_leaves_state_file_byte_for_byte_unchanged(tmp_path, caplog):
    candles = entry_candles()
    state_path = tmp_path / "state.json"
    sr.save_state(_state_at_previous_bar(candles), state_path)
    before = state_path.read_bytes()

    attempts: list[sr.SignalEvent] = []

    def failing_sender(event):
        attempts.append(event)
        raise sr.PosterError("webhook POST returned HTTP 500")

    with caplog.at_level("ERROR", logger=sr.LOGGER.name):
        events = sr.run_cycle(
            ["BTCUSDT"],
            sr.StrategyConfig(),
            sr.load_state(state_path),
            state_path,
            fetch_fn=lambda symbol: candles,
            sender=failing_sender,
        )

    assert events == []
    assert len(attempts) == 1
    assert state_path.read_bytes() == before
    assert "not sent entry BTCUSDT" in caplog.text
    loaded = sr.load_state(state_path)
    assert loaded["symbols"]["BTCUSDT"]["last_bar"] == candles[-2].timestamp
    assert loaded["symbols"]["BTCUSDT"]["position"] is None


def test_failed_post_does_not_create_state_file(tmp_path):
    candles = entry_candles()
    state_path = tmp_path / "state.json"
    state = sr.new_state()

    def failing_sender(event):
        raise sr.PosterError("webhook POST returned HTTP 502")

    events = sr.run_cycle(
        ["BTCUSDT"],
        sr.StrategyConfig(),
        state,
        state_path,
        fetch_fn=lambda symbol: candles,
        sender=failing_sender,
    )

    assert events == []
    assert not state_path.exists()
    assert state["symbols"] == {}


def test_loop_retries_failed_post_without_crash_or_double_entry(tmp_path):
    candles = entry_candles()
    state_path = tmp_path / "state.json"
    state = _state_at_previous_bar(candles)
    sr.save_state(state, state_path)
    before = state_path.read_bytes()

    sent: list[sr.SignalEvent] = []
    fail_first = {"fail": True}

    def sender(event):
        if fail_first["fail"]:
            fail_first["fail"] = False
            raise sr.PosterError("webhook POST returned HTTP 500")
        sent.append(event)
        return 200

    # Cycle 1: POST fails -> no crash, state file untouched, nothing recorded.
    first = sr.run_cycle(
        ["BTCUSDT"],
        sr.StrategyConfig(),
        state,
        state_path,
        fetch_fn=lambda symbol: candles,
        sender=sender,
    )
    assert first == []
    assert state_path.read_bytes() == before

    # Cycle 2: same bar is retried and succeeds once.
    second = sr.run_cycle(
        ["BTCUSDT"],
        sr.StrategyConfig(),
        state,
        state_path,
        fetch_fn=lambda symbol: candles,
        sender=sender,
    )
    assert [e.event for e in second] == ["entry"]
    assert len(sent) == 1

    # Cycle 3: position is persisted -> no duplicate entry.
    third = sr.run_cycle(
        ["BTCUSDT"],
        sr.StrategyConfig(),
        state,
        state_path,
        fetch_fn=lambda symbol: candles,
        sender=sender,
    )
    assert third == []
    assert len(sent) == 1
    loaded = sr.load_state(state_path)
    assert loaded["symbols"]["BTCUSDT"]["last_bar"] == candles[-1].timestamp
    assert (
        loaded["symbols"]["BTCUSDT"]["position"]["entry_bar"]
        == candles[-1].timestamp
    )


def test_loop_survives_unexpected_sender_exception_and_recovers(tmp_path):
    candles = entry_candles()
    state_path = tmp_path / "state.json"
    state = _state_at_previous_bar(candles)
    sr.save_state(state, state_path)
    before = state_path.read_bytes()

    calls: list[sr.SignalEvent] = []

    def sender(event):
        calls.append(event)
        if len(calls) == 1:
            raise RuntimeError("unexpected transport failure")
        return 200

    first = sr.run_cycle(
        ["BTCUSDT"],
        sr.StrategyConfig(),
        state,
        state_path,
        fetch_fn=lambda symbol: candles,
        sender=sender,
    )
    assert first == []
    assert state_path.read_bytes() == before

    second = sr.run_cycle(
        ["BTCUSDT"],
        sr.StrategyConfig(),
        state,
        state_path,
        fetch_fn=lambda symbol: candles,
        sender=sender,
    )
    assert [e.event for e in second] == ["entry"]
    assert len(calls) == 2

    third = sr.run_cycle(
        ["BTCUSDT"],
        sr.StrategyConfig(),
        state,
        state_path,
        fetch_fn=lambda symbol: candles,
        sender=sender,
    )
    assert third == []
    assert len(calls) == 2


def test_loop_survives_fetch_error_and_processes_other_symbols(tmp_path):
    candles = entry_candles()
    state_path = tmp_path / "state.json"
    state = sr.new_state()
    sent: list[sr.SignalEvent] = []

    def fetch(symbol):
        if symbol == "BTCUSDT":
            raise ConnectionError("network down")
        return candles

    def sender(event):
        sent.append(event)
        return 200

    events = sr.run_cycle(
        ["BTCUSDT", "ETHUSDT"],
        sr.StrategyConfig(),
        state,
        state_path,
        fetch_fn=fetch,
        sender=sender,
    )

    assert [e.symbol for e in events] == ["ETHUSDT"]
    assert len(sent) == 1
    assert "BTCUSDT" not in state["symbols"]
    assert "ETHUSDT" in state["symbols"]
    assert state_path.exists()


def test_run_once_failed_send_leaves_state_file_unchanged(tmp_path):
    candles = entry_candles()
    state_path = tmp_path / "state.json"
    state = sr.new_state()
    state["symbols"]["ETHUSDT"] = {"last_bar": 123, "position": None}
    sr.save_state(state, state_path)
    before = state_path.read_bytes()

    def failing_sender(event):
        raise sr.PosterError("webhook POST returned HTTP 401")

    events = sr.run_once(
        ["BTCUSDT"],
        sr.StrategyConfig(),
        sr.load_state(state_path),
        state_path,
        send=True,
        fetch_fn=lambda symbol: candles,
        sender=failing_sender,
    )

    assert [e.event for e in events] == ["entry"]
    assert state_path.read_bytes() == before
    assert "BTCUSDT" not in sr.load_state(state_path)["symbols"]


def test_main_loop_survives_cycle_error(monkeypatch, tmp_path):
    cycles: list[int] = []

    def failing_cycle(*args, **kwargs):
        cycles.append(1)
        raise RuntimeError("boom")

    def fake_sleep(seconds):
        if len(cycles) >= 2:
            raise KeyboardInterrupt

    monkeypatch.setattr(sr, "run_cycle", failing_cycle)
    monkeypatch.setattr(sr.time, "sleep", fake_sleep)

    rc = sr.main(["--state", str(tmp_path / "state.json"), "--poll-seconds", "1"])

    assert rc == 0
    assert len(cycles) == 2


# ═══════════════════════════════════════════════════════════════════════════════
#  INDICATOR DIAGNOSTICS (--once)
# ═══════════════════════════════════════════════════════════════════════════════
def test_indicator_snapshot_returns_last_two_bars():
    candles = entry_candles()
    rows = sr.indicator_snapshot(candles, sr.StrategyConfig(), count=2)
    assert len(rows) == 2
    assert [r["bar"] for r in rows] == [candles[-2].timestamp, candles[-1].timestamp]

    closes = [c.close for c in candles]
    highs = [c.high for c in candles]
    lows = [c.low for c in candles]
    expected = {
        "ema21": sr.ema(closes, 21)[-1],
        "ema55": sr.ema(closes, 55)[-1],
        "ema200": sr.ema(closes, 200)[-1],
        "rsi14": sr.rsi(closes, 14)[-1],
        "atr14": sr.atr(highs, lows, closes, 14)[-1],
    }
    last = rows[-1]
    for key, value in expected.items():
        assert last[key] == pytest.approx(value)
    assert last["close"] == 101.0
    assert last["time"] == sr.iso_time(candles[-1].timestamp)
    assert last["atr14"] == pytest.approx(2.0)
    assert last["rsi14"] == pytest.approx(100.0)


def test_run_once_prints_indicator_snapshot_for_last_two_closed_bars(tmp_path, capsys):
    candles = entry_candles()
    events = sr.run_once(
        ["BTCUSDT"],
        sr.StrategyConfig(),
        sr.new_state(),
        tmp_path / "state.json",
        send=False,
        fetch_fn=lambda symbol: candles,
        sender=lambda event: 200,
        env={"TRENDRIDER_WEBHOOK_KEY": "super-secret-test"},
    )
    assert len(events) == 1
    out = capsys.readouterr().out
    assert "last 2 closed bar indicators" in out
    assert out.count("ema21=") == 2
    assert out.count("ema55=") == 2
    assert out.count("ema200=") == 2
    assert out.count("rsi14=") == 2
    assert out.count("atr14=") == 2
    assert sr.iso_time(candles[-2].timestamp) in out
    assert sr.iso_time(candles[-1].timestamp) in out
    assert "super-secret-test" not in out
