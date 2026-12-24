"""Trading-mode safety-gate tests: env flags -> mode. No network, no real orders."""
from __future__ import annotations

import sys
import time
from typing import Any

import pytest
from fastapi.testclient import TestClient

import backend.config as config
from backend.app import create_app
from backend.broker import CCXTBroker, ConflictingModeError, UnsafeTradingModeError
from backend.config import Settings
from backend.models import WebhookPayload
from backend.news import NewsHub

SAFETY_FLAGS = (
    "TRENDRIDER_DRY_RUN",
    "TRENDRIDER_SANDBOX",
    "TRENDRIDER_ALLOW_LIVE",
    "TRENDRIDER_API_KEY",
    "TRENDRIDER_API_SECRET",
)


class RecordingExchange:
    """Mock CCXT exchange: records sandbox flag and orders, never calls the network."""

    def __init__(self, exchange_id: str) -> None:
        self.exchange_id = exchange_id
        self.sandbox_flags: list[bool] = []
        self.orders: list[dict[str, Any]] = []

    def set_sandbox_mode(self, flag: bool) -> None:
        self.sandbox_flags.append(flag)

    def load_markets(self) -> dict[str, Any]:
        return {}

    def amount_to_precision(self, symbol: str, amount: float) -> str:
        return f"{amount:.6f}"

    def create_order(
        self,
        symbol: str,
        order_type: str,
        side: str,
        amount: float,
        price: Any,
        params: dict[str, Any],
    ) -> dict[str, Any]:
        self.orders.append(
            {
                "symbol": symbol,
                "type": order_type,
                "side": side,
                "amount": amount,
                "params": dict(params),
            }
        )
        return {
            "id": "fake-order-1",
            "symbol": symbol,
            "side": side,
            "type": order_type,
            "status": "closed",
            "amount": amount,
        }


class TrapCCXT:
    """Any attempt to touch ccxt raises, proving no exchange object was built."""

    def __init__(self) -> None:
        self.touched = False

    def __getattr__(self, name: str) -> Any:
        self.touched = True
        raise AssertionError(f"ccxt.{name} was accessed")


class EquityExchange:
    """Mock CCXT exchange for the read-only equity loop."""

    def __init__(self) -> None:
        self.sandbox_flags: list[bool] = []
        self.balance_calls = 0

    def set_sandbox_mode(self, flag: bool) -> None:
        self.sandbox_flags.append(flag)

    def fetch_balance(self) -> dict[str, Any]:
        self.balance_calls += 1
        return {"free": {"USDT": 1000.0, "BTC": 0.0, "ETH": 0.0}}

    def fetch_ticker(self, symbol: str) -> dict[str, Any]:
        return {"last": 100.0}


class FakeCCXTModule:
    """Stand-in for the ccxt module used by app._equity_loop."""

    def __init__(self, exchange: EquityExchange) -> None:
        self.exchange = exchange
        self.binance_configs: list[dict[str, Any]] = []

    def binance(self, config: dict[str, Any]) -> EquityExchange:
        self.binance_configs.append(config)
        return self.exchange


class StubBroker:
    mode = "testnet"

    def execute(self, payload: Any) -> dict[str, Any]:
        raise AssertionError("broker.execute must not be called")


def wait_until(predicate: Any, timeout: float = 3.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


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


@pytest.fixture(autouse=True)
def isolated_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Read flags only from the test's monkeypatched environment, never from .env."""
    monkeypatch.setattr(config, "_load_dotenv", lambda path=None: None)
    for name in SAFETY_FLAGS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TRENDRIDER_WEBHOOK_KEY", "test-secret")


def test_no_env_vars_defaults_to_dry_run_and_never_builds_exchange(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = Settings.from_env()
    assert settings.dry_run is True
    assert settings.sandbox is True
    assert settings.allow_live is False

    trap = TrapCCXT()
    monkeypatch.setitem(sys.modules, "ccxt", trap)
    app = create_app(settings=settings, news_hub=NewsHub([]))
    assert isinstance(app.state.broker, CCXTBroker)
    assert app.state.broker.mode == "dry_run"

    with TestClient(app) as client:
        health = client.get("/health").json()
        assert health["mode"] == "dry_run"
        assert health["dry_run"] is True
        assert health["sandbox"] is True
        assert health["live_enabled"] is False
        resp = client.post("/webhook", json=make_payload())
        assert resp.status_code == 200
        assert resp.json()["broker"]["status"] == "dry_run"
    assert trap.touched is False


@pytest.mark.parametrize(
    "extra_env",
    [
        {},
        {"TRENDRIDER_SANDBOX": "false"},
        {"TRENDRIDER_SANDBOX": "false", "TRENDRIDER_ALLOW_LIVE": "true"},
        {"TRENDRIDER_SANDBOX": "false", "TRENDRIDER_ALLOW_LIVE": "false"},
    ],
)
def test_dry_run_true_wins_over_any_other_flags(
    monkeypatch: pytest.MonkeyPatch, extra_env: dict[str, str]
) -> None:
    monkeypatch.setenv("TRENDRIDER_DRY_RUN", "true")
    for name, value in extra_env.items():
        monkeypatch.setenv(name, value)

    settings = Settings.from_env()
    assert settings.dry_run is True

    trap = TrapCCXT()
    monkeypatch.setitem(sys.modules, "ccxt", trap)
    app = create_app(settings=settings, news_hub=NewsHub([]))
    assert app.state.broker.mode == "dry_run"

    with TestClient(app) as client:
        health = client.get("/health").json()
        assert health["mode"] == "dry_run"
        assert health["live_enabled"] is False
        resp = client.post("/webhook", json=make_payload())
        assert resp.status_code == 200
        assert resp.json()["broker"]["status"] == "dry_run"
    assert trap.touched is False


@pytest.mark.parametrize("allow_live", [None, "false"])
def test_dry_run_false_with_sandbox_true_is_testnet_and_enables_sandbox_mode(
    monkeypatch: pytest.MonkeyPatch, allow_live: str | None
) -> None:
    monkeypatch.setenv("TRENDRIDER_DRY_RUN", "false")
    monkeypatch.setenv("TRENDRIDER_SANDBOX", "true")
    if allow_live is not None:
        monkeypatch.setenv("TRENDRIDER_ALLOW_LIVE", allow_live)
    monkeypatch.setenv("TRENDRIDER_API_KEY", "test-key")
    monkeypatch.setenv("TRENDRIDER_API_SECRET", "test-secret")

    settings = Settings.from_env()
    assert settings.dry_run is False
    assert settings.sandbox is True

    trap = TrapCCXT()
    monkeypatch.setitem(sys.modules, "ccxt", trap)
    fake = RecordingExchange("binance")
    broker = CCXTBroker(settings, exchange_factory=lambda exchange_id: fake)
    assert broker.mode == "testnet"

    app = create_app(settings=settings, broker=broker, news_hub=NewsHub([]))
    client = TestClient(app)
    health = client.get("/health").json()
    assert health["mode"] == "testnet"
    assert health["dry_run"] is False
    assert health["sandbox"] is True
    assert health["live_enabled"] is False

    resp = client.post("/webhook", json=make_payload())
    assert resp.status_code == 200
    assert resp.json()["broker"]["status"] == "submitted"
    assert fake.sandbox_flags == [True]
    assert len(fake.orders) == 1
    assert trap.touched is False


@pytest.mark.parametrize("allow_live", [None, "false", "0", "no", "FALSE", ""])
def test_dry_run_false_sandbox_false_without_allow_live_true_refuses_startup(
    monkeypatch: pytest.MonkeyPatch, allow_live: str | None
) -> None:
    monkeypatch.setenv("TRENDRIDER_DRY_RUN", "false")
    monkeypatch.setenv("TRENDRIDER_SANDBOX", "false")
    if allow_live is not None:
        monkeypatch.setenv("TRENDRIDER_ALLOW_LIVE", allow_live)
    monkeypatch.setenv("TRENDRIDER_API_KEY", "test-key")
    monkeypatch.setenv("TRENDRIDER_API_SECRET", "test-secret")

    settings = Settings.from_env()
    assert settings.dry_run is False
    assert settings.sandbox is False
    assert settings.allow_live is False

    trap = TrapCCXT()
    monkeypatch.setitem(sys.modules, "ccxt", trap)
    with pytest.raises(UnsafeTradingModeError):
        create_app(settings=settings, news_hub=NewsHub([]))
    assert trap.touched is False


def test_only_all_three_explicit_flags_allow_live(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TRENDRIDER_DRY_RUN", "false")
    monkeypatch.setenv("TRENDRIDER_SANDBOX", "false")
    monkeypatch.setenv("TRENDRIDER_ALLOW_LIVE", "true")
    monkeypatch.setenv("TRENDRIDER_API_KEY", "test-key")
    monkeypatch.setenv("TRENDRIDER_API_SECRET", "test-secret")

    settings = Settings.from_env()
    assert settings.dry_run is False
    assert settings.sandbox is False
    assert settings.allow_live is True

    trap = TrapCCXT()
    monkeypatch.setitem(sys.modules, "ccxt", trap)
    app = create_app(settings=settings, news_hub=NewsHub([]))
    assert app.state.broker.mode == "live"
    client = TestClient(app)
    health = client.get("/health").json()
    assert health["mode"] == "live"
    assert health["dry_run"] is False
    assert health["sandbox"] is False
    assert health["live_enabled"] is True
    assert trap.touched is False  # building the app/broker must not build an exchange

    fake = RecordingExchange("binance")
    broker = CCXTBroker(settings, exchange_factory=lambda exchange_id: fake)
    result = broker.execute(WebhookPayload.model_validate(make_payload()))
    assert result["status"] == "submitted"
    assert result["mode"] == "live"
    assert fake.sandbox_flags == [False]
    assert len(fake.orders) == 1
    assert trap.touched is False


@pytest.mark.parametrize("value", ["1", "yes", "on", "TRUE", "True", "truthy", " true-ish "])
def test_non_exact_true_allow_live_values_do_not_enable_live(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("TRENDRIDER_DRY_RUN", "false")
    monkeypatch.setenv("TRENDRIDER_SANDBOX", "false")
    monkeypatch.setenv("TRENDRIDER_ALLOW_LIVE", value)

    settings = Settings.from_env()
    assert settings.allow_live is False
    with pytest.raises(UnsafeTradingModeError):
        CCXTBroker(settings)


@pytest.mark.parametrize("value", ["0", "no", "", "off", "flase", "maybe", "FALSE"])
def test_non_exact_false_dry_run_values_do_not_disable_dry_run(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("TRENDRIDER_DRY_RUN", value)
    monkeypatch.setenv("TRENDRIDER_SANDBOX", "false")
    monkeypatch.setenv("TRENDRIDER_ALLOW_LIVE", "true")

    settings = Settings.from_env()
    assert settings.dry_run is True
    assert CCXTBroker._resolve_mode(settings) == "dry_run"


@pytest.mark.parametrize("value", ["0", "no", "", "off", "flase", "maybe", "FALSE"])
def test_non_exact_false_sandbox_values_keep_sandbox_on(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("TRENDRIDER_DRY_RUN", "false")
    monkeypatch.setenv("TRENDRIDER_SANDBOX", value)
    monkeypatch.setenv("TRENDRIDER_ALLOW_LIVE", "false")

    settings = Settings.from_env()
    assert settings.sandbox is True
    assert CCXTBroker._resolve_mode(settings) == "testnet"


@pytest.mark.parametrize("dry_run", ["true", "false"])
def test_sandbox_true_with_allow_live_true_refuses_startup(
    monkeypatch: pytest.MonkeyPatch, dry_run: str
) -> None:
    monkeypatch.setenv("TRENDRIDER_DRY_RUN", dry_run)
    monkeypatch.setenv("TRENDRIDER_SANDBOX", "true")
    monkeypatch.setenv("TRENDRIDER_ALLOW_LIVE", "true")

    settings = Settings.from_env()
    trap = TrapCCXT()
    monkeypatch.setitem(sys.modules, "ccxt", trap)
    with pytest.raises(ConflictingModeError):
        create_app(settings=settings, news_hub=NewsHub([]))
    with pytest.raises(ConflictingModeError):
        create_app(settings=settings, broker=StubBroker(), news_hub=NewsHub([]))
    with pytest.raises(UnsafeTradingModeError):
        CCXTBroker(settings)
    assert trap.touched is False


def test_testnet_equity_loop_never_disables_sandbox(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TRENDRIDER_DRY_RUN", "false")
    monkeypatch.setenv("TRENDRIDER_SANDBOX", "true")
    monkeypatch.setenv("TRENDRIDER_ALLOW_LIVE", "false")
    monkeypatch.setenv("TRENDRIDER_API_KEY", "test-key")
    monkeypatch.setenv("TRENDRIDER_API_SECRET", "test-secret")

    settings = Settings.from_env()
    fake = EquityExchange()
    module = FakeCCXTModule(fake)
    monkeypatch.setitem(sys.modules, "ccxt", module)
    broker = CCXTBroker(settings, exchange_factory=lambda exchange_id: RecordingExchange(exchange_id))
    assert broker.mode == "testnet"

    app = create_app(settings=settings, broker=broker, news_hub=NewsHub([]))
    with TestClient(app) as client:
        assert client.get("/health").json()["mode"] == "testnet"
        assert wait_until(lambda: fake.balance_calls >= 1), "equity loop did not poll"
    assert fake.sandbox_flags == [True]
    assert False not in fake.sandbox_flags


def test_dry_run_equity_loop_never_constructs_exchange(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TRENDRIDER_DRY_RUN", "true")
    monkeypatch.setenv("TRENDRIDER_API_KEY", "test-key")
    monkeypatch.setenv("TRENDRIDER_API_SECRET", "test-secret")

    settings = Settings.from_env()
    trap = TrapCCXT()
    monkeypatch.setitem(sys.modules, "ccxt", trap)
    app = create_app(settings=settings, news_hub=NewsHub([]))
    with TestClient(app) as client:
        assert client.get("/health").json()["mode"] == "dry_run"
        time.sleep(0.05)
        assert client.post("/webhook", json=make_payload()).status_code == 200
    assert trap.touched is False


def test_live_equity_loop_uses_live_read_endpoints(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TRENDRIDER_DRY_RUN", "false")
    monkeypatch.setenv("TRENDRIDER_SANDBOX", "false")
    monkeypatch.setenv("TRENDRIDER_ALLOW_LIVE", "true")
    monkeypatch.setenv("TRENDRIDER_API_KEY", "test-key")
    monkeypatch.setenv("TRENDRIDER_API_SECRET", "test-secret")

    settings = Settings.from_env()
    fake = EquityExchange()
    module = FakeCCXTModule(fake)
    monkeypatch.setitem(sys.modules, "ccxt", module)
    broker = CCXTBroker(settings, exchange_factory=lambda exchange_id: RecordingExchange(exchange_id))
    assert broker.mode == "live"

    app = create_app(settings=settings, broker=broker, news_hub=NewsHub([]))
    with TestClient(app) as client:
        assert client.get("/health").json()["live_enabled"] is True
        assert wait_until(lambda: fake.balance_calls >= 1), "equity loop did not poll"
    assert fake.sandbox_flags == [False]
    assert len(module.binance_configs) == 1


def test_blank_and_non_finite_sentiment_env_vars(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TRENDRIDER_SENTIMENT_VETO", "   ")
    monkeypatch.setenv("TRENDRIDER_SENTIMENT_CONFIRM", "")
    settings = Settings.from_env()
    assert settings.sentiment_veto == -0.35
    assert settings.sentiment_confirm == 0.30

    monkeypatch.setenv("TRENDRIDER_SENTIMENT_VETO", "nan")
    with pytest.raises(ValueError, match="must be finite"):
        Settings.from_env()
