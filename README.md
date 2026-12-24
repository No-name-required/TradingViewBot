# Trend Rider — Pine Script strategy, FastAPI receiver & CCXT broker bridge

This repo covers the three phases we worked through:

1. **Strategy** — `TrendRider_Strategy.pine` (Pine Script v6) with state, ATR bracket exits and webhook JSON.
2. **Phase 1 — Validation & tuning** — TradingView backtests on BTCUSDT / ETHUSDT (Binance) 4H and 1H; `atrStop` and `rrRatio` refined; `maxLev` checked.
3. **Phase 2 — Receiver** — FastAPI `POST /webhook` endpoint that checks the shared secret first, validates, dedupes and dispatches.
4. **Phase 3 — Broker link** — CCXT adapter mapping `side` + `qty` to market orders; dry-run by default, sandbox/testnet next, live behind an explicit env flag.

> **Risk warning:** The tuned strategy has a small, promising edge on BTC/ETH 4H but only ~24–28 trades per symbol, and it is still negative on BTC 1H. Treat this as a paper/testnet system, not a proven money-maker.

---

## 1. The Pine strategy

`TrendRider_Strategy.pine` is a single Pine Script v6 strategy:

| Requirement | Where it lives |
|---|---|
| Clear buy / sell conditions | Section 3 — `longSignal`, `shortSignal` |
| Precise signal values (price, ticker, direction) | Section 5 — `f_payload()` |
| State management | Section 4 — `posState`, `entryPrice`, `stopPrice`, `targetPrice` |
| Stop-loss / take-profit | Sections 6–7 — ATR bracket via `strategy.exit` |
| Webhook formatting | Section 5 + `alert_message` on every order |

### Entry logic

**Long**
1. Fast EMA (21) crosses above slow EMA (55)
2. Price is above the 200 EMA (trend filter, toggleable)
3. RSI(14) is above 50

**Short** — mirrored, disabled by default (`allowShort = false`):
1. Fast EMA crosses below slow EMA
2. Price is below the 200 EMA
3. RSI(14) is below 50

Only one position at a time (`pyramiding = 0`). Signals are evaluated on confirmed
bars only (`barstate.isconfirmed`), and orders process on bar close
(`process_orders_on_close = true`).

### State management

`strategy.position_size` is the source of truth; `posState` mirrors it as
`1 / -1 / 0`. When a trade closes, the stored bracket is wiped on the next bar so
a stale stop cannot leak into the following trade. With `allowFlip` on, an
opposite signal reverses through `strategy.entry` (one position, no stacking);
with it off, an open trade only leaves through its stop or target.

### Stop-loss, take-profit and sizing

Current tuned defaults:

```
stop   = close - ATR(14) × 1.7          (long)
target = close + (close - stop) × 2.2
risk   = equity × 1.0%
qty    = min( risk / (close - stop),  equity × maxLev / close )
```

- A wider stop automatically produces a smaller position, so each trade risks
  ~1% of equity before slippage/fees.
- `maxLev` (3.0×) caps notional exposure when ATR is very small.
- Optional trailing: once price clears 1R, the stop ratchets behind `ATR × 1.5`
  and never moves backwards (`useTrail = false` by default).

### Webhook payload

Every fill carries this JSON in `alert_message`:

```json
{
  "key": "MY_SECRET_KEY",
  "event": "entry",
  "side": "long",
  "symbol": "BTCUSDT",
  "ticker": "BINANCE:BTCUSDT",
  "exchange": "BINANCE",
  "price": 64250.5,
  "qty": 0.0311,
  "stop_loss": 62890.0,
  "take_profit": 66971.5,
  "strategy": "TrendRider",
  "timeframe": "240",
  "time": "2026-12-18T14:00:00Z",
  "bar": 9182736
}
```

- `key` is the shared secret (`webhookKey` in the backend discussion; the JSON
  field emitted by Pine is `key`).
- `event` is `entry` or `exit`.
- `side` is `long` or `short`.
- `qty` is the exact position size the strategy used — the backend does not resize it.
- `stop_loss` / `take_profit` are absolute prices, or `null` when not applicable.
- `ticker` / `symbol` are `syminfo.tickerid` / `syminfo.ticker` (e.g.
  `BINANCE:BTCUSDT` / `BTCUSDT` on Binance spot).

### Alert setup

1. Add the strategy to a chart and pick symbol/timeframe.
2. **Create Alert** → Condition: `Trend Rider — EMA/RSI + ATR Bracket`
3. Choose **Order fills and alert() function calls**.
4. Webhook URL: `https://<your-host>/webhook` (use HTTPS or a tunnel in front of localhost).
5. Message:

```
{{strategy.order.alert_message}}
```

---

## 2. Phase 1 — backtest results and tuning

All results below are from TradingView's Strategy Tester on Binance spot
`BTCUSDT` and `ETHUSDT`, initial capital 10,000 USD, commission 0.04%,
slippage 1 tick, long-only defaults. 4H history: **Jan 1, 2024 – Dec 18, 2026**;
1H history shown by TradingView: **Jan 1, 2026 – Dec 18, 2026** (much smaller
sample, and 1H trade counts did not fully match the offline scan — treat 1H as
indicative only).

### Tuned defaults: `atrStop = 1.7`, `rrRatio = 2.2`, `maxLev = 3.0`

| Symbol / TF | Net profit | Max DD | Trades | Win rate | Profit factor | CAGR | Avg win / loss | Avg hold |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| BTCUSDT 4H | **+17.59%** | −4.04% | 24 | 54.17% | 2.395 | +5.6% | +4.39% / −2.12% | 3D 1h |
| ETHUSDT 4H | **+2.59%** | −5.68% | 28 | 35.71% | 1.136 | +0.9% | +5.63% / −3.22% | 1D 18h |
| BTCUSDT 1H | **−1.45%** | −6.15% | 16 | 31.25% | 0.879 | −1.5% | +2.97% / −1.48% | 21h 15m |
| ETHUSDT 1H | **+14.75%** | −5.83% | 32 | 46.88% | 1.727 | +15.4% | +3.35% / −1.63% | 17h 24m |

### Original defaults for comparison: `atrStop = 2.0`, `rrRatio = 2.0`, `maxLev = 3.0`

| Symbol / TF | Net profit | Max DD | Trades | Win rate | Profit factor | CAGR |
|---|---:|---:|---:|---:|---:|---:|
| BTCUSDT 4H | +14.81% | −3.88% | 24 | 54.17% | 2.198 | +4.8% |
| ETHUSDT 4H | +0.92% | −5.42% | 28 | 35.71% | 1.049 | +0.3% |
| BTCUSDT 1H | −1.76% | −8.18% | 24 | 33.33% | 0.896 | −1.8% |
| ETHUSDT 1H | +14.84% | −7.02% | 35 | 48.57% | 1.687 | +15.5% |

### Other finalists checked in TradingView (4H)

| `atrStop` / `rrRatio` | BTC 4H net / PF / DD | ETH 4H net / PF / DD | Combined net |
|---|---|---|---:|
| 1.7 / 2.2 (adopted) | +17.59% / 2.395 / −4.04% | +2.59% / 1.136 / −5.68% | **+20.18%** |
| 1.7 / 2.3 | +19.09% / 2.504 / −4.04% | +0.25% / 1.013 / −5.92% | +19.34% |
| 1.8 / 2.1 | +16.16% / 2.294 / −4.0% | +1.71% / 1.090 / −5.58% | +17.87% |
| 2.0 / 1.9 | +13.35% / 2.087 / −3.88% | +2.86% / 1.163 / −5.42% | +16.21% |
| 2.0 / 2.0 (old) | +14.81% / 2.198 / −3.88% | +0.92% / 1.049 / −5.42% | +15.73% |

**Why `1.7 / 2.2` was adopted:** it had the best combined return on BTC + ETH 4H
and stayed positive on both symbols, while keeping drawdowns similar to the old
defaults. **Why not more aggressive:** `1.7 / 2.3` earns more on BTC but gives
back almost all of ETH's edge; a smaller ATR multiple generally increases
stop-outs on ETH (the offline grid in `research/tune_strategy.py` showed most
`atrStop ≥ 2.5` combinations turning negative on ETH 4H). This is a modest
improvement over a small sample, so do not assume it persists out-of-sample.

### `maxLev` check

`qty = min(qRisk, qCap)` where `qCap = equity × maxLev / close`.

- Average entry leverage used by the strategy across these datasets was only
  about **0.25×–1.0×**, so the **3.0× cap was never choking sizing** (0–2% of
  entries hit it at 3×; none on 4H).
- Raising `maxLev` from 3.0 to 5.0 in TradingView produced **identical** results
  on BTC 4H (+17.59%) and ETH 4H (+2.59%).
- Lowering it to 0.5× does cut returns (offline scan: BTC 4H drops from +14.8%
  to +14.1%, ETH 1H from +27.4% to +15.8%), so keeping 3.0× is a safe sanity cap,
  not a binding constraint.

### Offline scan tool

`research/tune_strategy.py` pulls Binance spot candles via CCXT (cached in
`research/data/`), replicates the long-side Pine rules and scans the parameter
grid. It matched TradingView's BTC 4H results closely and was used to find
finalists; **final decisions above were re-run in TradingView**. Run it with:

```powershell
python research\tune_strategy.py          # uses cached candles
python research\tune_strategy.py --fetch  # refresh candles from Binance
```

---

## 3. Phase 2 — FastAPI receiver

### Flow

```
TradingView alert
   │  POST /webhook (JSON alert_message)
   ▼
backend/app.py
   ├─ 1. parse JSON only; check `key` with hmac.compare_digest  → 401 on failure
   ├─ 2. validate remaining fields with Pydantic (event entry|exit) → 422 on failure
   └─ 3. backend/service.py
            ├─ idempotency reserve: ticker|event|bar
            ├─ duplicate → 200 {"status":"duplicate"} (no broker call)
            └─ broker.execute(payload) → dry-run / testnet / live
```

Key properties:

- **Shared secret is checked before anything else.** The endpoint reads the raw
  body, extracts only `key`, and rejects missing/wrong/non-string keys with
  `401` even if every other field is invalid. Only after the key passes does it
  run Pydantic validation.
- **Unknown event rejected.** `event` must be `"entry"` or `"exit"`; anything else
  returns `422` and never reaches the broker.
- **Idempotency** uses `ticker + event + bar` (e.g.
  `BINANCE:BTCUSDT|entry|123456`). Duplicate deliveries return `200` with
  `{"status":"duplicate"}` and do not call the broker. If the broker fails, the
  reservation is released so TradingView/retry can resend.
- **In-memory store**: TTL 24 h, max 10,000 keys. It resets on process restart
  and is not shared across multiple workers. For production/multi-worker use
  Redis or a SQLite/Postgres unique constraint.
- Rejected requests never log the payload or secret.

### Run locally (dry-run, no API keys needed)

```powershell
python -m pip install -r requirements.txt
$env:TRENDRIDER_WEBHOOK_KEY = "replace-with-a-long-random-secret"
python -m backend.app
# or: uvicorn backend.app:app --host 127.0.0.1 --port 8000
```

Other shell:

```bash
TRENDRIDER_WEBHOOK_KEY="replace-with-a-long-random-secret" python -m backend.app
```

Endpoints:

- `GET /health` → `{"status":"ok","mode":"dry_run","dry_run":true,"sandbox":true,"live_enabled":false}`
- `POST /webhook` → authenticated order event

Smoke test with PowerShell:

```powershell
$body = @{
  key="replace-with-a-long-random-secret"; event="entry"; side="long";
  symbol="BTCUSDT"; ticker="BINANCE:BTCUSDT"; exchange="BINANCE";
  price=45000.0; qty=0.0123; stop_loss=44235.0; take_profit=46683.0;
  strategy="TrendRider"; timeframe="240"; time="2026-12-18T12:00:00Z"; bar=123456
} | ConvertTo-Json
Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8000/webhook -ContentType "application/json" -Body $body
```

Dry-run response:

```json
{
  "status": "accepted",
  "idempotency_key": "BINANCE:BTCUSDT|entry|123456",
  "broker": {
    "status": "dry_run",
    "mode": "dry_run",
    "order": {
      "mode": "dry_run",
      "exchange": "binance",
      "symbol": "BTC/USDT",
      "market_type": "spot",
      "type": "market",
      "side": "buy",
      "amount": 0.0123,
      "reduce_only": false,
      "event": "entry",
      "webhook_side": "long",
      "params": {"type": "market"}
    }
  }
}
```

HTTP status summary:

| Situation | Status |
|---|---|
| Accepted / duplicate | `200` |
| Empty body / invalid JSON / non-object | `400` |
| Missing, non-string or wrong `key` | `401` (checked first) |
| Valid key, invalid fields or unknown `event` | `422` |
| Entry short on a spot symbol | `502` (refused before any order) |
| Broker/exchange error | `502` (idempotency key released for retry) |

---

## 4. Phase 3 — CCXT broker link

`backend/broker.py` has two layers:

1. **Pure mapping** — `build_order_plan(payload)` does not touch the network.
2. **Execution** — `CCXTBroker.execute(payload)` either returns the dry-run plan
   or submits a CCXT market order.

### Ticker mapping

| Pine `ticker` / `symbol` | CCXT exchange id | CCXT symbol | Market type |
|---|---|---|---|
| `BINANCE:BTCUSDT` / `BTCUSDT` | `binance` | `BTC/USDT` | spot |
| `BINANCE:ETHUSDT` / `ETHUSDT` | `binance` | `ETH/USDT` | spot |
| `BINANCE:BTCUSDT.P` / `BTCUSDT.P` | `binanceusdm` | `BTC/USDT:USDT` | future (perp) |

### Event + side → order side

| `event` | `side` | Broker order | Closing? |
|---|---|---|---|
| `entry` | `long` | **BUY** market `qty` | No |
| `entry` | `short` | **SELL** market `qty` | No |
| `exit` | `long` | **SELL** market `qty` | Yes |
| `exit` | `short` | **BUY** market `qty` | Yes |

- `qty` is passed through as the order amount (rounded to exchange precision in
  non-dry-run mode). The backend does not re-size.
- For **futures/perp** symbols (`...USDT.P`), exits add `reduceOnly: true` to
  CCXT order params. Binance **spot** rejects `reduceOnly`, so spot exits are
  plain market sells of the exact `qty` (which closes the spot long).
- Binance spot **cannot open short positions**. `build_order_plan()` refuses
  `entry + short` on a spot symbol with `UnsupportedSymbolError` (HTTP `502`)
  before any exchange call. Use a futures/perp symbol such as
  `BINANCE:BTCUSDT.P` for shorts, or extend/verify the adapter for a margin
  venue first.
- `stop_loss` / `take_profit` are validated and logged but **not submitted as
  broker bracket orders** — exits arrive as separate `exit` webhooks after
  TradingView fills. If your PC/alert/broker connection can drop, add native
  protective orders before considering real money.

### Safety modes

| Mode | Env flags | Behaviour |
|---|---|---|
| **dry-run (default)** | `TRENDRIDER_DRY_RUN=true` | No exchange object, no API keys, no network. Returns the order plan only. |
| **testnet** | `TRENDRIDER_DRY_RUN=false`, `TRENDRIDER_SANDBOX=true` (default), plus API keys | CCXT `set_sandbox_mode(True)`. Binance Spot Testnet keys for `binance`. |
| **live** | `TRENDRIDER_DRY_RUN=false`, `TRENDRIDER_SANDBOX=false`, `TRENDRIDER_ALLOW_LIVE=true`, plus real API keys | Real-money CCXT orders. Refused unless all three flags are explicit. |

If `DRY_RUN=false` and `SANDBOX=false` but `ALLOW_LIVE` is not `true`, the app
refuses to start with `UnsafeTradingModeError` instead of silently trading live.

The three safety flags are parsed fail-closed: only the explicit lowercase values
above (surrounding whitespace ignored) are honoured. Blank, missing, uppercase or
otherwise unrecognised values fall back to the safe default (`DRY_RUN` and
`SANDBOX` stay on; `ALLOW_LIVE` stays off), so `ALLOW_LIVE=1`/`yes`/`on` and
`DRY_RUN=`/`0`/`no`/`FALSE` never enable live trading.

Contradictory flags are refused at startup: `TRENDRIDER_SANDBOX=true` together
with `TRENDRIDER_ALLOW_LIVE=true` raises `ConflictingModeError` (a subclass of
`UnsafeTradingModeError`), even in dry-run.

The read-only equity polling loop follows the broker's resolved mode, not the
raw flags: it calls `set_sandbox_mode(False)` only when the broker's mode is
`live`, and `set_sandbox_mode(True)` in every other non-dry-run mode. In dry-run
the loop is not started and never constructs an exchange object.

Environment variables are documented in `.env.example`. Never commit real keys.

### Testnet quick start

```powershell
$env:TRENDRIDER_WEBHOOK_KEY = "your-secret"
$env:TRENDRIDER_DRY_RUN = "false"
$env:TRENDRIDER_SANDBOX = "true"
$env:TRENDRIDER_API_KEY = "binance-spot-testnet-key"
$env:TRENDRIDER_API_SECRET = "binance-spot-testnet-secret"
python -m backend.app
# GET /health should report "mode": "testnet"
```

Confirm `/health` reports `testnet` before sending any webhook. API keys need
spot trading enabled; use a testnet key, not a mainnet key.

### Standalone signal runner (paper testing)

`tools/signal_runner.py` replaces TradingView alerts for paper testing: it reads
Binance spot `BTCUSDT` and `ETHUSDT` 4H candles with ccxt, applies the long-side
Pine rules (EMA21/EMA55 cross, EMA200 filter, RSI14 > 50, ATR14 × 1.7 stop,
risk × 2.2 target, 1% risk, 3× leverage cap) and POSTs the README §1 payload to
the existing `/webhook` receiver. It never calls an exchange order endpoint.

```powershell
# Evaluate the last closed 4H bar and print the event only (no POST)
python tools/signal_runner.py --once

# Evaluate and POST if there is an event
$env:TRENDRIDER_WEBHOOK_KEY = "your-secret"
$env:TRENDRIDER_TARGET_URL = "http://127.0.0.1:8000/webhook"  # default if unset
python tools/signal_runner.py --once --send

# Default loop: poll every 5 minutes, evaluate new closed bars, POST on events
python tools/signal_runner.py
```

- The runner checks `GET /health` before every POST and refuses to send unless
  the server reports `"mode": "testnet"`.
- Non-localhost targets are refused unless `TRENDRIDER_ALLOW_REMOTE=true` is set
  explicitly. The shared secret is read from `TRENDRIDER_WEBHOOK_KEY` at send
  time and is never printed or logged.
- Position state and the last processed bar are stored in `tools/state.json`
  (override with `--state PATH`), so restarts do not double-enter.
- The runner fetches 2000 4H bars (paginated 1000 at a time with `since`) so
  EMA200 matches TradingView/Pine; `--once` also prints close, EMA21/55/200,
  RSI14 and ATR14 for the last two closed bars as a sanity check.

---

## 5. Tests

```powershell
python -m pytest -q
```

Current suite: **139 passed**. Tests use FastAPI `TestClient` + a fake broker and
a mock CCXT exchange; **no test places a real order or makes an exchange call**.
They cover:

- key checked before other validation (401), unknown event (422), invalid JSON (400);
- duplicate detection, retry after broker failure, TTL/release behaviour;
- the trading-mode safety gate: unset defaults to dry-run with no exchange
  object, `DRY_RUN=true` wins over any other flags, `DRY_RUN=false` +
  `SANDBOX=true` is testnet with `set_sandbox_mode(True)`, startup refusal
  without an explicit `ALLOW_LIVE=true`, live only for the exact triple,
  blank/non-exact values failing closed, and `SANDBOX=true` +
  `ALLOW_LIVE=true` refusing to start;
- equity polling: no exchange in dry-run, sandboxed reads in testnet (never
  `set_sandbox_mode(False)`), live reads only when broker mode is `live`;
- all four `event`/`side` mappings, spot vs perp symbol parsing, spot-short
  entry refusal, futures `reduceOnly`, dry-run never constructing an exchange,
  testnet sandbox flag, broker- and app-level live-mode refusal without the
  explicit flag, and mock live execution;
- news parsing (RSS / LSE JSON shapes), hub gauge + per-ticker aggregation and
  per-source error status;
- heuristic and LLM summarizers (mocked HTTP, code-fence stripping, fallback);
- decision-agent rules (exit-always, gate off, veto block, confirm, neutral);
- webhook × decision integration (blocked entry vs executed exit), `/state`,
  `/events` and `/decision/preview`;
- standalone signal runner: hand-computed EMA/RSI/ATR fixtures, cross/filter/
  sizing/exit rules, payload shape, target URL + health-mode guards, redaction,
  closed-bar filtering, 1000-bar pagination to 2000 bars, `--once` indicator
  snapshot output, state persistence, and error handling (a failed POST leaves
  `state.json` byte-for-byte unchanged; the loop keeps running and does not
  double-enter after a failed send or fetch error).

---

## 6. Inputs worth tuning

| Input | Default | Effect |
|---|---|---|
| Fast / Slow EMA | 21 / 55 | Trade frequency |
| Trend EMA | 200 | Regime filter |
| RSI thresholds | 50 / 50 | Momentum confirmation |
| Stop = ATR × | **1.7** | Wider = fewer stop-outs, smaller size |
| Target = risk × | **2.2** | Reward-to-risk ratio |
| Risk per trade | 1.0% | Position sizing |
| Max notional leverage | 3.0× | Sanity cap (not binding in current tests) |
| Shared secret | `MY_SECRET_KEY` | Must match `TRENDRIDER_WEBHOOK_KEY`; change it |

Backtest before going live, and remember that a strategy that looks good on one
symbol/timeframe is not automatically portable to another.

---

## 7. Signal-engine dashboard & news layer (v2)

The backend grew a news/sentiment pipeline and the repo now ships a React +
Tailwind dashboard that visualises the whole engine.

### Architecture

```
London Strategic Edge API ─┐
RSS feeds (auxiliary)     ─┤→ NewsHub (refresh loop, cache)
                           │     └→ Summarizer (LLM or heuristic) → (sentiment, tickers)
                           │            ↓
TradingView webhook ───────┼→ DecisionAgent ──allow──→ WebhookService → CCXT broker
   (key checked first)     │        └──block──→ audit "override" event, no order
                           │
                           └→ PositionBook / EquityCurve / EventLog → /state /events
                                                                        ↓
                                              React dashboard (frontend/dist, served at /)
```

### News collectors

- **London Strategic Edge (primary):** `https://api.londonstrategicedge.com/news`.
  The API answers **401 without a key** — set `TRENDRIDER_LSE_API_KEY` (free plan
  key from londonstrategicedge.com). Until then the dashboard header shows
  `LSE reachable (news API needs key)` and the feed's source chip reads
  `LSE:unauthorized`.
- **RSS (auxiliary):** `TRENDRIDER_NEWS_RSS` (comma-separated). Items are
  labelled with their source domain in the UI, never misattributed to LSE.
- Refresh cadence: `TRENDRIDER_NEWS_REFRESH` (default 300 s), or force with
  `POST /news/refresh`.

### Summarization

`backend/llm.py` converts each headline into `(sentiment_score: float −1..1,
ticker_list: list, summary: str)`:

- **LLM path:** OpenAI-compatible chat completions
  (`TRENDRIDER_LLM_BASE_URL` / `_API_KEY` / `_MODEL` — works with OpenAI,
  OpenRouter, Ollama, proxies). Strict-JSON output, code fences tolerated.
- **Heuristic fallback:** lexicon scorer + `$TICKER` / crypto-name extraction.
  Used when no key is set or the LLM fails; items are labelled
  `engine: "heuristic"` in `/news` so you always know who scored what.

### Decision agent (vet / override)

| Situation | Action |
|---|---|
| `event != "entry"` (exits) | **always execute** — risk management outranks sentiment |
| gate disabled (`TRENDRIDER_NEWS_GATE=false`) | pass through |
| no sentiment data for the ticker | pass (chart signal stands) |
| sentiment ≤ `TRENDRIDER_SENTIMENT_VETO` (−0.35) | **BLOCK** — `blocked_by_sentiment`, amber `override` audit event, no broker call, idempotency key *not* reserved (retriable) |
| sentiment ≥ `TRENDRIDER_SENTIMENT_CONFIRM` (+0.30) | allow, logged as *confirmed* |
| in between | allow, neutral note |

Sentiment is looked up per ticker first (base symbol, e.g. `BTC` from
`BTCUSDT`), falling back to the global gauge. `POST /decision/preview`
rehearses any decision offline with an explicit `sentiment`.

### Dashboard (frontend/)

React 18 + Vite, flat minimal dark theme (cards `#202020` with a faint 1px
border and 12px radius, green gains / red losses, one blue accent for the
risk bar and chart crosshair). Layout, top to bottom:

- **Status bar:** status dot + `Bot scanning` (amber `Bot paused`, red
  `Bot offline`), muted `Testnet · last signal 14m ago` (mode and last signal
  are live), LSE/Binance latency from `/heartbeat`, and an outlined
  `Pause bot` button (UI-only toggle for now).
- **Stat row (4 cards):** Equity, Today's P&L, Open positions and a 2×2
  Watchlist (AAPL/BTC/ETH/SOL). Equity, P&L and position count come from
  `/state`; with no data they fall back to `$10,000`, `+$0.00`, `0`.
- **Main row (2/3 + 1/3):** `BTC / USD` chart — the official **TradingView
  Advanced Chart** embed widget (`BINANCE:BTCUSDT`, `4h`, dark theme, UTC,
  drawing tools and indicators enabled); requires network access to
  `s3.tradingview.com` / `tradingview.com` and links out to TradingView if the
  widget cannot load. On the right, `Risk used today` (thin blue bar,
  `12% of 2% daily limit`) stacked above `Recent signals` (signal left,
  `filled` / `no fill` / `skipped` right).
- **Headlines (full width):** latest 8 items from `/news`, newest first, each
  with a white headline and muted `Source · age`; scrolls past five. Falls
  back to placeholder headlines when no feed has data.

The watchlist, risk bar and recent signals are placeholder data for now; the
chart is the real TradingView widget and everything else binds to the live API
when reachable. Stacks to one column below 1024px (stat cards below 640px).

Run it:

```powershell
cd frontend
npm install
npm run build          # emits frontend/dist, served by FastAPI at http://127.0.0.1:8000/
# development with hot reload:
npm run dev            # vite on :5173, proxies API calls to :8000
```

The backend serves `frontend/dist` automatically when it exists, so a single
process on port 8000 gives you API + dashboard.

### New endpoints

| Endpoint | Purpose |
|---|---|
| `GET /heartbeat` | LSE + Binance liveness (cached 10 s) |
| `GET /news` / `POST /news/refresh` | rolling snapshot / forced refresh |
| `GET /state` | positions, trade history, equity curve, signal state, override |
| `GET /events?since=` / `GET /events/stream` | audit log (poll or SSE) |
| `POST /decision/preview` | offline decision rehearsal |

All settings are documented in `.env.example` (`TRENDRIDER_LSE_API_KEY`,
`TRENDRIDER_NEWS_RSS`, `TRENDRIDER_LLM_*`, `TRENDRIDER_SENTIMENT_*`,
`TRENDRIDER_NEWS_GATE`, `TRENDRIDER_EQUITY_POLL`).
