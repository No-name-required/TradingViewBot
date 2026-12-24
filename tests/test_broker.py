"""Broker-mapping tests. All exchange calls use mocks; no real orders are placed."""
from __future__ import annotations

from typing import Any

import pytest

from backend.broker import (
    BrokerError,
    CCXTBroker,
    UnsafeTradingModeError,
    UnsupportedSymbolError,
    build_order_plan,
    parse_market,
)
from backend.config import Settings
from backend.models import WebhookPayload


def make_payload(**overrides: Any) -> WebhookPayload:
    data: dict[str, Any] = {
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
    data.update(overrides)
    return WebhookPayload.model_validate(data)


class FakeExchange:
    def __init__(self, exchange_id: str) -> None:
        self.exchange_id = exchange_id
        self.sandbox_flags: list[bool] = []
        self.loaded = False
        self.orders: list[dict[str, Any]] = []
        self.fail: Exception | None = None

    def set_sandbox_mode(self, flag: bool) -> None:
        self.sandbox_flags.append(flag)

    def load_markets(self) -> dict[str, Any]:
        self.loaded = True
        return {}

    def amount_to_precision(self, symbol: str, amount: float) -> str:
        return f"{amount:.6f}"

    def create_order(self, symbol: str, order_type: str, side: str, amount: float, price: Any, params: dict[str, Any]) -> dict[str, Any]:
        if self.fail is not None:
            raise self.fail
        record = {
            "symbol": symbol,
            "type": order_type,
            "side": side,
            "amount": amount,
            "price": price,
            "params": dict(params),
        }
        self.orders.append(record)
        return {
            "id": "fake-order-1",
            "clientOrderId": "cid-1",
            "symbol": symbol,
            "side": side,
            "type": order_type,
            "status": "closed",
            "amount": amount,
            "filled": amount,
            "average": 45000.0,
            "info": {"secret": "should-not-be-returned"},
        }


@pytest.mark.parametrize(
    ("ticker", "exchange", "symbol", "expected"),
    [
        ("BINANCE:BTCUSDT", "BINANCE", "BTCUSDT", ("binance", "BTC/USDT", "spot")),
        ("BINANCE:ETHUSDT", "BINANCE", "ETHUSDT", ("binance", "ETH/USDT", "spot")),
        ("BINANCE:BTCUSDT.P", "BINANCE", "BTCUSDT.P", ("binanceusdm", "BTC/USDT:USDT", "future")),
        ("BYBIT:ETHUSDC", "BYBIT", "ETHUSDC", ("bybit", "ETH/USDC", "spot")),
    ],
)
def test_parse_market(ticker: str, exchange: str, symbol: str, expected: tuple[str, str, str]) -> None:
    assert parse_market(ticker, exchange, symbol) == expected


def test_parse_market_rejects_unknown_quote() -> None:
    with pytest.raises(BrokerError):
        parse_market("BINANCE:WEIRD", "BINANCE", "WEIRD")


@pytest.mark.parametrize(
    ("event", "side", "ticker", "symbol", "market_type", "expected_side", "expected_reduce"),
    [
        ("entry", "long", "BINANCE:BTCUSDT", "BTCUSDT", "spot", "buy", False),
        ("entry", "short", "BINANCE:BTCUSDT.P", "BTCUSDT.P", "future", "sell", False),
        ("exit", "long", "BINANCE:BTCUSDT", "BTCUSDT", "spot", "sell", True),
        ("exit", "short", "BINANCE:BTCUSDT", "BTCUSDT", "spot", "buy", True),
    ],
)
def test_order_side_mapping(
    event: str,
    side: str,
    ticker: str,
    symbol: str,
    market_type: str,
    expected_side: str,
    expected_reduce: bool,
) -> None:
    plan = build_order_plan(make_payload(event=event, side=side, ticker=ticker, symbol=symbol))
    assert plan.market_type == market_type
    assert plan.order_side == expected_side
    assert plan.reduce_only is expected_reduce
    assert plan.amount == 0.0123
    # Spot never sends reduceOnly; a short entry on a perp is not closing either.
    assert plan.params() == {"type": "market"}


def test_spot_short_entry_is_refused() -> None:
    with pytest.raises(UnsupportedSymbolError, match="spot symbol BTC/USDT cannot open short"):
        build_order_plan(make_payload(event="entry", side="short"))


def test_futures_exit_adds_reduce_only() -> None:
    plan = build_order_plan(
        make_payload(event="exit", side="long", ticker="BINANCE:BTCUSDT.P", symbol="BTCUSDT.P")
    )
    assert (plan.exchange_id, plan.symbol, plan.market_type) == ("binanceusdm", "BTC/USDT:USDT", "future")
    assert plan.order_side == "sell"
    assert plan.params() == {"type": "market", "reduceOnly": True}
    assert plan.to_dict(mode="dry_run")["reduce_only"] is True


def test_dry_run_is_default_and_never_constructs_exchange() -> None:
    calls: list[str] = []
    broker = CCXTBroker(
        Settings(webhook_key="k"),  # dry_run=True default, no API keys
        exchange_factory=lambda ex_id: calls.append(ex_id),  # should never run
    )
    assert broker.mode == "dry_run"
    result = broker.execute(make_payload(event="exit", side="long"))
    assert calls == []
    assert result["status"] == "dry_run"
    assert result["mode"] == "dry_run"
    assert result["order"]["side"] == "sell"
    assert result["order"]["reduce_only"] is True
    assert result["order"]["amount"] == 0.0123


def test_testnet_uses_sandbox_mode_and_places_spot_order() -> None:
    fake = FakeExchange("binance")
    broker = CCXTBroker(
        Settings(
            webhook_key="k",
            dry_run=False,
            sandbox=True,
            allow_live=False,
            api_key="test-key",
            api_secret="test-secret",
        ),
        exchange_factory=lambda ex_id: fake,
    )
    assert broker.mode == "testnet"
    result = broker.execute(make_payload(event="entry", side="long"))
    assert fake.sandbox_flags == [True]
    assert fake.loaded is True
    assert fake.orders == [
        {
            "symbol": "BTC/USDT",
            "type": "market",
            "side": "buy",
            "amount": 0.0123,
            "price": None,
            "params": {"type": "market"},
        }
    ]
    assert result["status"] == "submitted"
    assert result["mode"] == "testnet"
    assert result["exchange_order"]["id"] == "fake-order-1"
    assert "info" not in result["exchange_order"]  # raw exchange payload (and secrets) not echoed


def test_testnet_futures_exit_sends_reduce_only() -> None:
    fake = FakeExchange("binanceusdm")
    broker = CCXTBroker(
        Settings(webhook_key="k", dry_run=False, sandbox=True, api_key="k", api_secret="s"),
        exchange_factory=lambda ex_id: fake,
    )
    broker.execute(make_payload(event="exit", side="long", ticker="BINANCE:BTCUSDT.P", symbol="BTCUSDT.P"))
    assert fake.orders[0]["symbol"] == "BTC/USDT:USDT"
    assert fake.orders[0]["side"] == "sell"
    assert fake.orders[0]["params"] == {"type": "market", "reduceOnly": True}


def test_live_without_explicit_flag_is_refused() -> None:
    with pytest.raises(UnsafeTradingModeError):
        CCXTBroker(
            Settings(webhook_key="k", dry_run=False, sandbox=False, allow_live=False, api_key="k", api_secret="s"),
            exchange_factory=lambda ex_id: FakeExchange(ex_id),
        )


def test_live_with_explicit_flag_uses_mock_exchange() -> None:
    fake = FakeExchange("binance")
    broker = CCXTBroker(
        Settings(webhook_key="k", dry_run=False, sandbox=False, allow_live=True, api_key="k", api_secret="s"),
        exchange_factory=lambda ex_id: fake,
    )
    assert broker.mode == "live"
    broker.execute(make_payload())
    assert fake.sandbox_flags == [False]
    assert fake.orders[0]["side"] == "buy"


def test_testnet_missing_credentials_raises_broker_error() -> None:
    broker = CCXTBroker(Settings(webhook_key="k", dry_run=False, sandbox=True), exchange_factory=lambda ex_id: FakeExchange(ex_id))
    with pytest.raises(BrokerError, match="missing TRENDRIDER_API_KEY"):
        broker.execute(make_payload())


def test_exchange_exception_is_wrapped_and_does_not_leak_raw_order() -> None:
    fake = FakeExchange("binance")
    fake.fail = RuntimeError("boom")
    broker = CCXTBroker(
        Settings(webhook_key="k", dry_run=False, sandbox=True, api_key="k", api_secret="s"),
        exchange_factory=lambda ex_id: fake,
    )
    with pytest.raises(BrokerError, match="exchange order failed: RuntimeError: boom"):
        broker.execute(make_payload())
