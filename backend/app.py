"""FastAPI app: webhook receiver + news/sentiment layer + dashboard API.

Endpoints
  GET  /health          mode + feature flags
  GET  /heartbeat       LSE + Binance liveness (cached 10s)
  GET  /news            rolling news snapshot (items, gauge, per-ticker, sources)
  POST /news/refresh    force a collector refresh
  GET  /state           positions book, equity curve, signal state, override
  GET  /events          audit log (polling, ?since=id)
  GET  /events/stream   audit log over SSE
  POST /decision/preview  dry-run the decision agent for the UI
  GET  /scanner         market scanner for TrendRider paper setups
  POST /paper/trade     execute a paper entry (dry_run/testnet only)
  POST /paper/close     close an open paper position (dry_run/testnet only)
  GET  /bot/status      bot pause state
  POST /bot/pause       pause or resume entry execution (exits always run)
  POST /webhook         TradingView fill webhook (key-checked first)
  /                    built React dashboard (frontend/dist) when present
"""
from __future__ import annotations

import asyncio
import datetime as dt
import hmac
import json
import logging
import os
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import ValidationError

from .broker import BrokerError, CCXTBroker, reject_conflicting_mode
from .config import Settings
from .decision import DecisionAgent
from .models import WebhookPayload
from .news import NewsHub
from .scanner import DEFAULT_EQUITY, TIMEFRAME_MAP, MarketScanner
from .service import WebhookService
from .state import EquityCurve, EventLog, PositionBook

LOGGER = logging.getLogger("trendrider.app")
_DIST = Path(__file__).resolve().parent.parent / "frontend" / "dist"


def _json_error(status_code: int, detail: str, **extra: Any) -> JSONResponse:
    return JSONResponse(status_code=status_code, content={"status": "rejected", "detail": detail, **extra})


def create_app(
    settings: Settings | None = None,
    broker: Any | None = None,
    service: WebhookService | None = None,
    news_hub: NewsHub | None = None,
    agent: DecisionAgent | None = None,
    book: PositionBook | None = None,
    curve: EquityCurve | None = None,
    log: EventLog | None = None,
    scanner: MarketScanner | None = None,
) -> FastAPI:
    settings = settings or Settings.from_env()
    reject_conflicting_mode(settings)
    logging.basicConfig(
        level=getattr(logging, settings.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )

    if service is None:
        broker = broker or CCXTBroker(settings)
        service = WebhookService(settings, broker)
    elif broker is None:
        broker = service.broker
    news_hub = news_hub if news_hub is not None else NewsHub.from_env(settings)
    agent = agent or DecisionAgent(settings.sentiment_veto, settings.sentiment_confirm, settings.news_gate)
    book = book if book is not None else PositionBook()
    curve = curve if curve is not None else EquityCurve()
    log = log if log is not None else EventLog()
    scanner = scanner if scanner is not None else MarketScanner()

    _heartbeat_cache: dict[str, Any] = {"ts": 0.0, "payload": None}
    _runtime: dict[str, Any] = {"paused": False}

    def _current_equity() -> float:
        pts = curve.points(limit=1)
        if pts and pts[-1]["equity"] > 0:
            return float(pts[-1]["equity"])
        return DEFAULT_EQUITY

    def _daily_risk_metrics(equity: float) -> tuple[float, float, float]:
        now = dt.datetime.now()
        start_of_day = now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        today_pnl = sum(
            float(t.get("pnl") or 0.0)
            for t in book.history(limit=100)
            if float(t.get("closed_ts") or 0.0) >= start_of_day
        )
        open_risk = 0.0
        for p in book.list():
            entry = float(p.get("entry") or 0.0)
            stop = p.get("stop_loss")
            qty = float(p.get("qty") or 0.0)
            if stop is not None and entry > 0 and qty > 0:
                open_risk += abs(entry - float(stop)) * qty
            else:
                open_risk += entry * qty * 0.01  # assume 1% risk when no SL set
        realized_loss = max(0.0, -today_pnl)
        daily_limit_pct = 2.0
        limit_usd = max(1.0, equity * (daily_limit_pct / 100.0))
        risk_used_pct = min(100.0, round(((open_risk + realized_loss) / limit_usd) * 100.0, 1))
        return round(today_pnl, 2), round(open_risk, 2), risk_used_pct

    # ── background tasks ────────────────────────────────────────────────────
    async def _news_loop() -> None:
        while True:
            try:
                result = await run_in_threadpool(news_hub.refresh)
                LOGGER.info("news refresh: %s", result)
                log.add("info", f"news refresh: +{result.get('added', 0)} items ({result.get('total', 0)} cached)")
            except Exception as exc:  # never kill the loop
                LOGGER.warning("news refresh failed: %s", exc)
            await asyncio.sleep(max(30, settings.news_refresh_seconds))

    async def _equity_loop() -> None:
        if settings.dry_run or not settings.api_key:
            return  # no account to mark-to-market
        try:
            import ccxt

            ex = ccxt.binance(
                {"apiKey": settings.api_key, "secret": settings.api_secret, "enableRateLimit": True}
            )
            ex.set_sandbox_mode(getattr(broker, "mode", None) != "live")
        except Exception as exc:
            log.add("error", f"equity loop disabled: {exc}")
            return
        while True:
            try:
                bal, btc_px, eth_px = await run_in_threadpool(_fetch_equity_parts, ex)
                curve.add(time.time(), bal + btc_px + eth_px)
            except Exception as exc:
                LOGGER.debug("equity poll failed: %s", exc)
            await asyncio.sleep(max(5, settings.equity_poll_seconds))

    def _fetch_equity_parts(ex: Any) -> tuple[float, float, float]:
        balance = ex.fetch_balance()
        free = balance.get("free", {})
        usdt = float(free.get("USDT") or 0.0)
        btc = float(free.get("BTC") or 0.0) * float(ex.fetch_ticker("BTC/USDT")["last"])
        eth = float(free.get("ETH") or 0.0) * float(ex.fetch_ticker("ETH/USDT")["last"])
        return usdt, btc, eth

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        tasks = []
        if news_hub.collectors:
            tasks.append(asyncio.create_task(_news_loop()))
        if not settings.dry_run and settings.api_key:
            tasks.append(asyncio.create_task(_equity_loop()))
        log.add("info", f"engine started in {getattr(broker, 'mode', 'custom')} mode")
        yield
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    app = FastAPI(title="TrendRider Signal Engine", version="2.1.0", lifespan=lifespan)
    app.state.settings = settings
    app.state.broker = broker
    app.state.service = service
    app.state.news_hub = news_hub
    app.state.agent = agent
    app.state.book = book
    app.state.curve = curve
    app.state.log = log
    app.state.scanner = scanner

    # ── routes ──────────────────────────────────────────────────────────────
    @app.get("/health")
    async def health() -> dict[str, Any]:
        mode = getattr(broker, "mode", "custom")
        return {
            "status": "ok",
            "mode": mode,
            "dry_run": settings.dry_run,
            "sandbox": settings.sandbox,
            "live_enabled": mode == "live",
            "news_gate": settings.news_gate,
            "news_sources": [type(c).__name__ for c in news_hub.collectors],
        }

    @app.get("/heartbeat")
    async def heartbeat() -> dict[str, Any]:
        now = time.time()
        if _heartbeat_cache["payload"] and now - _heartbeat_cache["ts"] < 10:
            return _heartbeat_cache["payload"]
        lse, binance = await asyncio.gather(
            run_in_threadpool(_probe_lse, settings),
            run_in_threadpool(_probe_binance, settings),
        )
        payload = {"lse": lse, "binance": binance}
        _heartbeat_cache.update(ts=now, payload=payload)
        return payload

    def _probe_lse(cfg: Settings) -> dict[str, Any]:
        url = cfg.lse_news_url or "https://londonstrategicedge.com/"
        t0 = time.time()
        try:
            import requests

            resp = requests.get(url, timeout=6, headers={"User-Agent": "TrendRider-Heartbeat/1.0"})
            ok = resp.status_code < 500
            note = "reachable" if resp.status_code != 401 else "reachable (news API needs key)"
            return {"ok": ok, "ms": round((time.time() - t0) * 1000), "note": note, "status": resp.status_code}
        except Exception as exc:
            return {"ok": False, "ms": round((time.time() - t0) * 1000), "note": f"{type(exc).__name__}", "status": None}

    def _probe_binance(cfg: Settings) -> dict[str, Any]:
        t0 = time.time()
        try:
            import ccxt

            ex = ccxt.binance({"enableRateLimit": True})
            ex.set_sandbox_mode(getattr(broker, "mode", None) != "live")
            ex.fetch_time()
            return {"ok": True, "ms": round((time.time() - t0) * 1000), "note": "ping ok", "status": 200}
        except Exception as exc:
            return {"ok": False, "ms": round((time.time() - t0) * 1000), "note": f"{type(exc).__name__}", "status": None}

    @app.get("/news")
    async def news(limit: int = 100) -> dict[str, Any]:
        return news_hub.snapshot(limit=limit)

    @app.post("/news/refresh")
    async def news_refresh() -> dict[str, Any]:
        result = await run_in_threadpool(news_hub.refresh)
        log.add("info", f"manual news refresh: +{result.get('added', 0)} items")
        return result

    @app.get("/state")
    async def state() -> dict[str, Any]:
        positions = book.list()
        paused = bool(_runtime["paused"])
        signal_state = "PAUSED" if paused else "SCANNING"
        if positions:
            signal_state = "IN POSITION"
        elif not paused:
            recent = [e for e in log.latest(50) if e["level"] == "entry" and time.time() - e["ts"] < 900]
            if recent:
                signal_state = "WAITING ON ENTRY"
        equity = _current_equity()
        today_pnl, open_risk, risk_used_pct = _daily_risk_metrics(equity)
        sig_events = [e for e in log.latest(100) if e["level"] in ("entry", "exit", "override")]
        last_signal_ts = sig_events[-1]["ts"] if sig_events else None
        snap = news_hub.snapshot(limit=1)
        return {
            "positions": positions,
            "history": book.history(),
            "equity": curve.points(),
            "signal_state": signal_state,
            "paused": paused,
            "today_pnl": today_pnl,
            "open_risk_usd": open_risk,
            "risk_used_pct": risk_used_pct,
            "daily_limit_pct": 2.0,
            "last_signal_ts": last_signal_ts,
            "gauge": snap["gauge"],
            "override": snap["override"],
            "mode": getattr(broker, "mode", "custom"),
        }

    @app.get("/bot/status")
    async def bot_status() -> dict[str, Any]:
        return {"paused": bool(_runtime["paused"]), "mode": getattr(broker, "mode", "custom")}

    @app.post("/bot/pause")
    async def bot_pause(request: Request) -> JSONResponse:
        try:
            body = await request.json() if (await request.body()) else {}
        except Exception:
            body = {}
        if isinstance(body, dict) and "paused" in body:
            _runtime["paused"] = bool(body["paused"])
        else:
            _runtime["paused"] = not _runtime["paused"]
        status_word = "paused" if _runtime["paused"] else "resumed"
        log.add("override" if _runtime["paused"] else "info", f"bot {status_word} from dashboard")
        return JSONResponse(content={"paused": bool(_runtime["paused"]), "status": status_word})

    @app.get("/scanner")
    async def scan_markets(timeframe: str = "4h", refresh: bool = False) -> dict[str, Any]:
        tf = timeframe.lower().strip()
        if tf not in TIMEFRAME_MAP:
            tf = "4h"
        equity = _current_equity()
        return await run_in_threadpool(
            scanner.scan,
            tf,
            equity,
            refresh,
            news_hub,
            agent.veto,
        )

    @app.post("/paper/trade")
    async def paper_trade(request: Request) -> JSONResponse:
        mode = getattr(broker, "mode", "custom")
        if mode == "live":
            return _json_error(403, "paper trade endpoint is disabled in live mode")

        try:
            data = await request.json()
        except Exception:
            return _json_error(400, "invalid JSON")
        if not isinstance(data, dict):
            return _json_error(400, "JSON body must be an object")

        symbol = str(data.get("symbol") or "").strip().upper().replace("/", "")
        if not symbol:
            return _json_error(422, "symbol is required")
        side = str(data.get("side") or "long").strip().lower()
        if side not in ("long", "short"):
            return _json_error(422, "side must be 'long' or 'short'")
        tf = str(data.get("timeframe") or "4h").strip().lower()
        if tf not in TIMEFRAME_MAP:
            tf = "4h"
        pine_tf = TIMEFRAME_MAP[tf][1]

        # Prevent accidental double entry on the same symbol
        if any(p["symbol"] == symbol for p in book.list()):
            return _json_error(409, f"open paper position already exists for {symbol}")

        # Resolve price
        raw_price = data.get("price")
        if raw_price is not None:
            try:
                price = float(raw_price)
            except (TypeError, ValueError):
                return _json_error(422, "price must be a number")
        else:
            price = await run_in_threadpool(scanner.price_for, symbol, tf) or 0.0
        if price <= 0:
            return _json_error(502, f"could not fetch live price for {symbol}")

        # Optional stop/tp
        stop_loss = float(data["stop_loss"]) if data.get("stop_loss") not in (None, "") else None
        take_profit = float(data["take_profit"]) if data.get("take_profit") not in (None, "") else None
        if stop_loss is not None and stop_loss <= 0:
            return _json_error(422, "stop_loss must be positive")
        if take_profit is not None and take_profit <= 0:
            return _json_error(422, "take_profit must be positive")

        # Resolve qty (explicit or risk-sized)
        equity = _current_equity()
        raw_qty = data.get("qty")
        if raw_qty not in (None, ""):
            try:
                qty = float(raw_qty)
            except (TypeError, ValueError):
                return _json_error(422, "qty must be a number")
        else:
            risk_pct = float(data.get("risk_pct") or 1.0)
            risk_pct = max(0.05, min(5.0, risk_pct))
            risk_usd = equity * (risk_pct / 100.0)
            stop_dist = abs(price - stop_loss) if stop_loss else (price * 0.02)
            stop_dist = max(stop_dist, price * 0.002)
            qty = min(risk_usd / stop_dist, (equity * 3.0) / price)
            qty = round(qty, 5 if price >= 1000 else (3 if price >= 10 else 2))
        if qty <= 0:
            return _json_error(422, "qty must be positive")

        bypass_news = bool(data.get("bypass_news_gate", False))
        ticker = f"BINANCE:{symbol}"
        now_iso = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        bar_id = int(time.time() * 1000)

        payload = WebhookPayload(
            key=settings.webhook_key,
            event="entry",
            side=side,
            symbol=symbol,
            ticker=ticker,
            exchange="BINANCE",
            price=price,
            qty=qty,
            stop_loss=stop_loss,
            take_profit=take_profit,
            strategy="TrendRider-Paper",
            timeframe=pine_tf,
            time=now_iso,
            bar=bar_id,
        )

        ctx = news_hub.context_for(symbol, ticker, veto_threshold=agent.veto)
        decision = agent.decide("entry", side, symbol, ctx)
        if decision.action == "block" and not bypass_news:
            log.add(
                "override",
                f"PAPER BLOCKED {ticker} entry: {'; '.join(decision.reasons)}",
                ticker=ticker,
                decision=decision.to_dict(),
            )
            return JSONResponse(
                status_code=200,
                content={"status": "blocked_by_sentiment", "decision": decision.to_dict(), "detail": decision.reasons},
            )

        try:
            result = await run_in_threadpool(service.handle, payload)
        except BrokerError as exc:
            log.add("error", f"paper order error for {ticker}: {exc}")
            return JSONResponse(status_code=502, content={"status": "broker_error", "detail": str(exc)})
        except Exception:
            LOGGER.exception("Unexpected error executing paper trade for %s", ticker)
            return JSONResponse(status_code=500, content={"status": "error", "detail": "internal error"})

        order = (result.get("broker") or {}).get("exchange_order") or {}
        fill_px = float(order.get("average") or payload.price)
        filled_qty = float(order.get("filled") or order.get("amount") or payload.qty)
        pos = book.open(
            symbol=payload.symbol,
            side=payload.side,
            qty=filled_qty,
            entry=fill_px,
            stop=payload.stop_loss,
            tp=payload.take_profit,
            order_id=order.get("id") or f"paper-{bar_id}",
            tf=pine_tf,
        )
        log.add(
            "entry",
            f"PAPER ENTRY {side.upper()} {symbol} qty={filled_qty} @ {fill_px} (order {pos.order_id})",
            ticker=ticker,
            qty=filled_qty,
            price=fill_px,
            decision=decision.to_dict(),
        )
        return JSONResponse(
            content={
                **result,
                "position": pos.to_dict(),
                "decision": decision.to_dict(),
            }
        )

    @app.post("/paper/close")
    async def paper_close(request: Request) -> JSONResponse:
        mode = getattr(broker, "mode", "custom")
        if mode == "live":
            return _json_error(403, "paper close endpoint is disabled in live mode")

        try:
            data = await request.json()
        except Exception:
            return _json_error(400, "invalid JSON")
        if not isinstance(data, dict):
            return _json_error(400, "JSON body must be an object")

        symbol = str(data.get("symbol") or "").strip().upper().replace("/", "")
        if not symbol:
            return _json_error(422, "symbol is required")
        open_pos = next((p for p in book.list() if p["symbol"] == symbol), None)
        if open_pos is None:
            return _json_error(404, f"no open paper position for {symbol}")

        raw_price = data.get("price")
        if raw_price is not None:
            price = float(raw_price)
        else:
            price = await run_in_threadpool(scanner.price_for, symbol, "4h") or float(open_pos["entry"])
        if price <= 0:
            price = float(open_pos["entry"])

        ticker = f"BINANCE:{symbol}"
        now_iso = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        bar_id = int(time.time() * 1000)

        payload = WebhookPayload(
            key=settings.webhook_key,
            event="exit",
            side=open_pos["side"],
            symbol=symbol,
            ticker=ticker,
            exchange="BINANCE",
            price=price,
            qty=float(open_pos["qty"]),
            stop_loss=open_pos.get("stop_loss"),
            take_profit=open_pos.get("take_profit"),
            strategy="TrendRider-Paper",
            timeframe=str(open_pos.get("timeframe") or "240"),
            time=now_iso,
            bar=bar_id,
        )

        try:
            result = await run_in_threadpool(service.handle, payload)
        except BrokerError as exc:
            log.add("error", f"paper close error for {ticker}: {exc}")
            return JSONResponse(status_code=502, content={"status": "broker_error", "detail": str(exc)})

        order = (result.get("broker") or {}).get("exchange_order") or {}
        fill_px = float(order.get("average") or payload.price)
        record = book.close(symbol, fill_px)
        pnl_val = float(record["pnl"]) if record else 0.0
        log.add(
            "exit",
            f"PAPER EXIT {symbol} qty={open_pos['qty']} @ {fill_px} pnl={pnl_val:+.2f} (order {order.get('id') or f'paper-{bar_id}'})",
            ticker=ticker,
            qty=open_pos["qty"],
            price=fill_px,
        )
        return JSONResponse(content={**result, "closed": record})

    @app.get("/events")
    async def events(since: int = 0, limit: int = 200) -> dict[str, Any]:
        return {"events": log.since(since, limit)}

    @app.get("/events/stream")
    async def events_stream(request: Request) -> StreamingResponse:
        async def gen():
            last = log.last_id()
            while True:
                if await request.is_disconnected():
                    break
                for event in log.since(last, 200):
                    yield f"data: {json.dumps(event)}\n\n"
                    last = event["id"]
                await asyncio.sleep(1.0)

        return StreamingResponse(gen(), media_type="text/event-stream")

    @app.post("/decision/preview")
    async def decision_preview(request: Request) -> JSONResponse:
        data = await request.json()
        symbol = str(data.get("symbol") or "")
        ctx = news_hub.context_for(symbol, veto_threshold=agent.veto)
        if data.get("sentiment") is not None:
            # explicit sentiment wins - lets the UI rehearse decisions offline
            score = float(data["sentiment"])
            ctx = {"sentiment": score, "veto": score <= agent.veto, "ticker": symbol or None, "items": 0}
        decision = agent.decide(str(data.get("event") or "entry"), str(data.get("side") or "long"), symbol, ctx)
        return JSONResponse(content={"decision": decision.to_dict(), "context": ctx})

    @app.post("/webhook", response_model=None)
    async def webhook(request: Request) -> Any:
        raw = await request.body()
        if not raw:
            return _json_error(400, "empty body")
        try:
            data = json.loads(raw)
        except (json.JSONDecodeError, UnicodeDecodeError):
            return _json_error(400, "invalid JSON")
        if not isinstance(data, dict):
            return _json_error(400, "JSON body must be an object")

        # 1) shared secret first, before any other field is touched
        supplied_key = data.get("key")
        if (
            not settings.webhook_key
            or not isinstance(supplied_key, str)
            or not hmac.compare_digest(supplied_key, settings.webhook_key)
        ):
            LOGGER.warning("Webhook rejected: invalid key (client=%s)", request.client.host if request.client else "unknown")
            return _json_error(401, "invalid webhook key")

        # 2) validate the rest
        try:
            payload = WebhookPayload.model_validate(data)
        except ValidationError as exc:
            errors = [{"loc": list(e["loc"]), "msg": e["msg"], "type": e["type"]} for e in exc.errors()]
            return _json_error(422, "invalid payload", errors=errors)

        # 3) pause gate (entries only; exits always execute for safety)
        if _runtime["paused"] and payload.event == "entry":
            log.add(
                "override",
                f"PAUSED {payload.ticker} entry skipped (bot paused from dashboard)",
                ticker=payload.ticker,
            )
            return JSONResponse(
                status_code=200,
                content={"status": "paused", "detail": ["bot is paused; entry skipped"]},
            )

        # 4) sentiment vet/override before anything reaches the broker
        ctx = news_hub.context_for(payload.symbol, payload.ticker, veto_threshold=agent.veto)
        decision = agent.decide(payload.event, payload.side, payload.symbol, ctx)
        log.add(
            "info",
            f"webhook received: {payload.ticker} {payload.event} {payload.side} qty={payload.qty} tf={payload.timeframe}",
            ticker=payload.ticker, event=payload.event, side=payload.side, qty=payload.qty,
        )
        if decision.action == "block":
            log.add("override", f"BLOCKED {payload.ticker} {payload.event}: {'; '.join(decision.reasons)}",
                    ticker=payload.ticker, decision=decision.to_dict())
            return JSONResponse(
                status_code=200,
                content={"status": "blocked_by_sentiment", "decision": decision.to_dict(), "detail": decision.reasons},
            )

        try:
            result = service.handle(payload)
        except BrokerError as exc:
            log.add("error", f"broker error for {payload.ticker}: {exc}")
            return JSONResponse(status_code=502, content={"status": "broker_error", "detail": str(exc)})
        except Exception:
            log.add("error", f"unexpected error processing webhook for {payload.ticker}")
            LOGGER.exception("Unexpected error while processing webhook")
            return JSONResponse(status_code=500, content={"status": "error", "detail": "internal error"})

        if result.get("status") == "accepted":
            order = (result.get("broker") or {}).get("exchange_order") or {}
            fill_px = float(order.get("average") or payload.price)
            if payload.event == "entry":
                book.open(
                    symbol=payload.symbol, side=payload.side, qty=payload.qty, entry=fill_px,
                    stop=payload.stop_loss, tp=payload.take_profit, order_id=order.get("id"), tf=payload.timeframe,
                )
                log.add(
                    "entry",
                    f"ENTRY {payload.side.upper()} {payload.symbol} qty={payload.qty} @ {fill_px} (order {order.get('id')})"
                    + (f" | {decision.reasons[0]}" if decision.reasons else ""),
                    ticker=payload.ticker, qty=payload.qty, price=fill_px, decision=decision.to_dict(),
                )
            else:
                record = book.close(payload.symbol, fill_px)
                pnl = f" pnl={record['pnl']:+.2f}" if record else ""
                log.add("exit", f"EXIT {payload.symbol} qty={payload.qty} @ {fill_px}{pnl} (order {order.get('id')})",
                        ticker=payload.ticker, qty=payload.qty, price=fill_px)
        else:
            log.add("info", f"duplicate webhook ignored: {result.get('idempotency_key')}")

        return {**result, "decision": decision.to_dict()}

    if _DIST.is_dir():
        app.mount("/", StaticFiles(directory=str(_DIST), html=True), name="dashboard")

    return app


app = create_app()


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        app,
        host=os.getenv("TRENDRIDER_HOST", "127.0.0.1"),
        port=int(os.getenv("PORT", "8000")),
    )
