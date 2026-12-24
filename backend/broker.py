"""CCXT broker adapter and pure order-plan mapping.

The webhook payload already carries the exact position size (``qty``) chosen by
the Pine strategy. This module maps ``event`` + ``side`` + ``qty`` to a CCXT
market order and keeps dry-run as the default path.

Safety:
  * ``mode == "dry_run"`` never even constructs an exchange object.
  * ``mode == "testnet"`` calls ``exchange.set_sandbox_mode(True)``.
  * ``mode == "live"`` is only possible when dry_run=False, sandbox=False and
    allow_live=True. Otherwise construction raises UnsafeTradingModeError.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Callable, Optional

from .config import Settings
from .models import WebhookPayload

LOGGER = logging.getLogger("trendrider.broker")

# Ordered longest-first so USDT wins over USD, etc.
KNOWN_QUOTES = ("USDT", "USDC", "FDUSD", "BUSD", "TUSD", "USD", "BTC", "ETH", "EUR", "TRY")

# (event, side) -> (order side to send, is this a closing/reduce-only order?)
ORDER_SIDE_MAP: dict[tuple[str, str], tuple[str, bool]] = {
    ("entry", "long"): ("buy", False),
    ("entry", "short"): ("sell", False),
    ("exit", "long"): ("sell", True),
    ("exit", "short"): ("buy", True),
}


class BrokerError(RuntimeError):
    """Broker/exchange failure that should be surfaced as HTTP 502."""


class UnsafeTradingModeError(BrokerError):
    """Raised when live trading is requested without the explicit opt-in."""


class ConflictingModeError(UnsafeTradingModeError):
    """Raised when TRENDRIDER_SANDBOX=true and TRENDRIDER_ALLOW_LIVE=true together."""


def reject_conflicting_mode(settings: Settings) -> None:
    """Refuse contradictory flags: sandbox mode and live opt-in cannot both be on."""
    if settings.sandbox and settings.allow_live:
        raise ConflictingModeError(
            "Conflicting trading mode: TRENDRIDER_SANDBOX=true and TRENDRIDER_ALLOW_LIVE=true. "
            "Set TRENDRIDER_SANDBOX=false for live trading, or TRENDRIDER_ALLOW_LIVE=false for testnet."
        )


class UnsupportedSymbolError(BrokerError):
    """Raised when the TradingView ticker cannot be mapped to a CCXT symbol."""


@dataclass(frozen=True)
class OrderPlan:
    exchange_id: str
    symbol: str
    market_type: str  # "spot" or "future"
    order_side: str  # "buy" or "sell"
    amount: float
    event: str
    webhook_side: str
    reduce_only: bool

    def params(self) -> dict[str, Any]:
        # Binance spot rejects reduceOnly; futures/perp accepts it. Spot exits
        # are still closing orders because they sell the exact long quantity.
        params: dict[str, Any] = {"type": "market"}
        if self.market_type == "future" and self.reduce_only:
            params["reduceOnly"] = True
        return params

    def to_dict(self, *, mode: str) -> dict[str, Any]:
        return {
            "mode": mode,
            "exchange": self.exchange_id,
            "symbol": self.symbol,
            "market_type": self.market_type,
            "type": "market",
            "side": self.order_side,
            "amount": self.amount,
            "reduce_only": self.reduce_only,
            "event": self.event,
            "webhook_side": self.webhook_side,
            "params": self.params(),
        }


def parse_market(ticker: str, exchange: str, symbol: str) -> tuple[str, str, str]:
    """Map TradingView identifiers to ``(ccxt_exchange_id, ccxt_symbol, market_type)``.

    Examples:
      * ``BINANCE:BTCUSDT``   -> ``("binance", "BTC/USDT", "spot")``
      * ``BINANCE:ETHUSDT``   -> ``("binance", "ETH/USDT", "spot")``
      * ``BINANCE:BTCUSDT.P`` -> ``("binanceusdm", "BTC/USDT:USDT", "future")``
    """
    prefix_raw, sep, ticker_body = ticker.partition(":")
    prefix = (prefix_raw if sep else exchange or "BINANCE").strip().upper()
    body = (ticker_body or symbol or "").strip().upper()
    if not body:
        raise UnsupportedSymbolError("empty ticker/symbol")

    is_perp = body.endswith(".P") or symbol.strip().upper().endswith(".P")
    if body.endswith(".P"):
        body = body[:-2]
    symbol_body = symbol.strip().upper()
    if symbol_body.endswith(".P"):
        symbol_body = symbol_body[:-2]
    raw = symbol_body or body

    quote = next((q for q in KNOWN_QUOTES if raw.endswith(q) and len(raw) > len(q)), None)
    if quote is None:
        raise UnsupportedSymbolError(f"cannot determine quote currency for symbol {symbol!r}")
    base = raw[: -len(quote)]
    if not base:
        raise UnsupportedSymbolError(f"cannot determine base currency for symbol {symbol!r}")

    ccxt_symbol = f"{base}/{quote}"
    if prefix == "BINANCE":
        if is_perp:
            return "binanceusdm", f"{ccxt_symbol}:{quote}", "future"
        return "binance", ccxt_symbol, "spot"

    exchange_id = prefix.lower()
    if is_perp:
        return exchange_id, f"{ccxt_symbol}:{quote}", "future"
    return exchange_id, ccxt_symbol, "spot"


def build_order_plan(payload: WebhookPayload) -> OrderPlan:
    """Pure mapping from a validated webhook to a market-order plan."""
    try:
        order_side, reduce_only = ORDER_SIDE_MAP[(payload.event, payload.side)]
    except KeyError as exc:  # Pydantic already guards this; keep pure helper safe.
        raise BrokerError(f"unsupported event/side combination: {payload.event}/{payload.side}") from exc

    exchange_id, ccxt_symbol, market_type = parse_market(payload.ticker, payload.exchange, payload.symbol)
    if payload.event == "entry" and payload.side == "short" and market_type == "spot":
        raise UnsupportedSymbolError(
            f"spot symbol {ccxt_symbol} cannot open short positions; "
            "use a futures/perp symbol (e.g. BINANCE:BTCUSDT.P) or a margin venue"
        )
    return OrderPlan(
        exchange_id=exchange_id,
        symbol=ccxt_symbol,
        market_type=market_type,
        order_side=order_side,
        amount=float(payload.qty),
        event=payload.event,
        webhook_side=payload.side,
        reduce_only=reduce_only,
    )


def _safe_exchange_order(order: Any) -> dict[str, Any]:
    """Keep only non-sensitive, JSON-serialisable fields from a CCXT order."""
    if not isinstance(order, dict):
        return {"raw": str(order)}
    fields = (
        "id",
        "clientOrderId",
        "symbol",
        "side",
        "type",
        "status",
        "amount",
        "filled",
        "remaining",
        "average",
        "price",
        "cost",
        "timestamp",
        "datetime",
        "fee",
    )
    return {k: order[k] for k in fields if k in order}


class CCXTBroker:
    """Execute TrendRider webhooks through CCXT (dry-run by default)."""

    def __init__(
        self,
        settings: Settings,
        exchange_factory: Optional[Callable[[str], Any]] = None,
        logger: Optional[logging.Logger] = None,
    ) -> None:
        self.settings = settings
        self._exchange_factory = exchange_factory
        self._exchanges: dict[str, Any] = {}
        self.log = logger or LOGGER
        self.mode = self._resolve_mode(settings)

    @staticmethod
    def _resolve_mode(settings: Settings) -> str:
        reject_conflicting_mode(settings)
        if settings.dry_run:
            return "dry_run"
        if settings.sandbox:
            return "testnet"
        if settings.allow_live:
            return "live"
        raise UnsafeTradingModeError(
            "Refusing to place orders: dry_run is false and sandbox is false, "
            "but TRENDRIDER_ALLOW_LIVE is not true."
        )

    def plan_for(self, payload: WebhookPayload) -> OrderPlan:
        return build_order_plan(payload)

    def _get_exchange(self, exchange_id: str) -> Any:
        if exchange_id in self._exchanges:
            return self._exchanges[exchange_id]

        if not self.settings.api_key or not self.settings.api_secret:
            raise BrokerError("missing TRENDRIDER_API_KEY / TRENDRIDER_API_SECRET for non-dry-run mode")

        if self._exchange_factory is not None:
            exchange = self._exchange_factory(exchange_id)
        else:
            import ccxt  # imported lazily so dry-run/tests do not require network

            if exchange_id not in ccxt.exchanges:
                raise BrokerError(f"CCXT exchange id not supported: {exchange_id}")
            exchange_cls = getattr(ccxt, exchange_id)
            config: dict[str, Any] = {
                "apiKey": self.settings.api_key,
                "secret": self.settings.api_secret,
                "enableRateLimit": True,
            }
            if self.settings.api_password:
                config["password"] = self.settings.api_password
            exchange = exchange_cls(config)

        if hasattr(exchange, "set_sandbox_mode"):
            exchange.set_sandbox_mode(self.mode == "testnet")

        self._exchanges[exchange_id] = exchange
        return exchange

    def execute(self, payload: WebhookPayload) -> dict[str, Any]:
        plan = self.plan_for(payload)
        summary = plan.to_dict(mode=self.mode)

        if self.mode == "dry_run":
            self.log.info(
                "DRY-RUN %s %s amount=%s event=%s side=%s reduce_only=%s",
                plan.order_side.upper(),
                plan.symbol,
                plan.amount,
                plan.event,
                plan.webhook_side,
                plan.reduce_only,
            )
            return {"status": "dry_run", "mode": self.mode, "order": summary}

        exchange = self._get_exchange(plan.exchange_id)
        try:
            if hasattr(exchange, "load_markets"):
                exchange.load_markets()
            amount = plan.amount
            if hasattr(exchange, "amount_to_precision"):
                amount = float(exchange.amount_to_precision(plan.symbol, amount))
            if amount <= 0:
                raise BrokerError(
                    f"qty {plan.amount} for {plan.symbol} rounds to zero at exchange precision"
                )
            params = plan.params()
            self.log.info(
                "%s %s %s amount=%s params=%s event=%s side=%s",
                self.mode.upper(),
                plan.order_side.upper(),
                plan.symbol,
                amount,
                params,
                plan.event,
                plan.webhook_side,
            )
            order = exchange.create_order(plan.symbol, "market", plan.order_side, amount, None, params)
        except BrokerError:
            raise
        except Exception as exc:  # ccxt exceptions and anything from a test double
            raise BrokerError(f"exchange order failed: {type(exc).__name__}: {exc}") from exc

        summary["amount"] = amount
        self.log.info("Order submitted: id=%s status=%s", order.get("id") if isinstance(order, dict) else None, order.get("status") if isinstance(order, dict) else None)
        return {
            "status": "submitted",
            "mode": self.mode,
            "order": summary,
            "exchange_order": _safe_exchange_order(order),
        }
