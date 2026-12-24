import { useCallback, useEffect, useMemo, useState } from "react";
import TradingViewChart from "./TradingViewChart.jsx";

/* ── helpers ────────────────────────────────────────────────── */

function usePoll(url, ms) {
  const [data, setData] = useState(null);
  const [error, setError] = useState(null);
  const [tickCount, setTickCount] = useState(0);

  const reload = useCallback(() => setTickCount((n) => n + 1), []);

  useEffect(() => {
    let alive = true;
    const tick = async () => {
      try {
        const res = await fetch(url, { cache: "no-store" });
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const json = await res.json();
        if (alive) {
          setData(json);
          setError(null);
        }
      } catch (err) {
        if (alive) setError(String(err));
      }
    };
    tick();
    const id = setInterval(tick, ms);
    return () => {
      alive = false;
      clearInterval(id);
    };
  }, [url, ms, tickCount]);

  return { data, error, reload };
}

function formatAge(tsSeconds) {
  if (!tsSeconds) return "—";
  const seconds = Math.max(0, Math.floor(Date.now() / 1000 - tsSeconds));
  if (seconds < 45) return "just now";
  if (seconds < 3600) return `${Math.max(1, Math.floor(seconds / 60))}m ago`;
  if (seconds < 86400) return `${Math.floor(seconds / 3600)}h ago`;
  return `${Math.floor(seconds / 86400)}d ago`;
}

function publishedTs(value) {
  if (!value) return null;
  const ms = Date.parse(value);
  return Number.isNaN(ms) ? null : ms / 1000;
}

function fmtPrice(value) {
  if (value == null || Number.isNaN(Number(value))) return "—";
  const num = Number(value);
  const decimals = num >= 1000 ? 2 : num >= 10 ? 3 : num >= 1 ? 4 : 5;
  return `$${num.toLocaleString("en-US", {
    minimumFractionDigits: decimals,
    maximumFractionDigits: decimals,
  })}`;
}

function fmtMoney(value, signed = false) {
  if (value == null || Number.isNaN(Number(value))) return "—";
  const num = Number(value);
  const abs = Math.abs(num).toLocaleString("en-US", {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  });
  if (signed) return `${num < 0 ? "-" : "+"}$${abs}`;
  return `$${abs}`;
}

function fmtPct(value) {
  if (value == null || Number.isNaN(Number(value))) return "—";
  const num = Number(value);
  return `${num > 0 ? "+" : ""}${num.toFixed(2)}%`;
}

const SOURCE_LABELS = {
  "feeds.bbci.co.uk": "BBC",
  "www.bbc.co.uk": "BBC",
  "www.cnbc.com": "CNBC",
  "cnbc.com": "CNBC",
  "www.coindesk.com": "CoinDesk",
  "coindesk.com": "CoinDesk",
  "cointelegraph.com": "CoinTelegraph",
  "feeds.reuters.com": "Reuters",
  "www.reuters.com": "Reuters",
};

function prettySource(source) {
  if (!source) return "News";
  return SOURCE_LABELS[source] || source.replace(/^www\./, "");
}

const MODE_LABELS = {
  testnet: "Testnet",
  dry_run: "Dry Run",
  live: "Live",
  custom: "Custom",
};

const SETUP_BADGE = {
  SIGNAL: "badge-signal",
  BULLISH: "badge-bullish",
  WATCH: "badge-watch",
  BEARISH: "badge-bearish",
  ERROR: "badge-neutral",
};

/* ── mini sparkline ─────────────────────────────────────────── */

function EquitySparkline({ points }) {
  if (!points || points.length < 2) {
    return <div className="kpi-sub">Waiting for equity curve samples…</div>;
  }
  const values = points.map((p) => Number(p.equity)).filter((n) => Number.isFinite(n));
  if (values.length < 2) return null;
  const min = Math.min(...values);
  const max = Math.max(...values);
  const span = Math.max(max - min, max * 0.0005, 1);
  const w = 240;
  const h = 28;
  const coords = values.map((v, i) => {
    const x = (i / (values.length - 1)) * w;
    const y = h - 3 - ((v - min) / span) * (h - 6);
    return `${x.toFixed(1)},${y.toFixed(1)}`;
  });
  const rising = values[values.length - 1] >= values[0];
  const color = rising ? "#10b981" : "#f43f5e";
  const area = `0,${h} ${coords.join(" ")} ${w},${h}`;

  return (
    <svg className="sparkline" viewBox={`0 0 ${w} ${h}`} preserveAspectRatio="none" aria-hidden="true">
      <defs>
        <linearGradient id="eqGrad" x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stopColor={color} stopOpacity="0.28" />
          <stop offset="100%" stopColor={color} stopOpacity="0" />
        </linearGradient>
      </defs>
      <polygon points={area} fill="url(#eqGrad)" />
      <polyline points={coords.join(" ")} fill="none" stroke={color} strokeWidth="1.75" strokeLinejoin="round" />
    </svg>
  );
}

/* ── top command bar ────────────────────────────────────────── */

function TopBar({
  mode,
  paused,
  error,
  lastSignalTs,
  heartbeat,
  scanning,
  onScan,
  onTogglePause,
}) {
  const modeLabel = MODE_LABELS[mode] || "Testnet";
  const statusText = error ? "Offline" : paused ? "Paused" : "Scanning";
  const dotClass = error ? "dot error" : paused ? "dot paused" : "dot";
  const lse = heartbeat?.lse;
  const binance = heartbeat?.binance;

  return (
    <header className="card topbar">
      <div className="brand-group">
        <div className="brand">
          <span className="brand-mark" aria-hidden="true">TR</span>
          <span className="brand-name">TrendRider</span>
          <span className={`mode-pill ${mode || "testnet"}`}>
            {mode === "live" ? "Live" : `Paper · ${modeLabel}`}
          </span>
        </div>

        <span className="status-divider" aria-hidden="true" />

        <div className="status-indicator" aria-live="polite">
          <span className={dotClass} aria-hidden="true" />
          <span className="status-title">{statusText}</span>
          <span className="status-sub">
            · last signal {lastSignalTs ? formatAge(lastSignalTs) : "none yet"}
          </span>
        </div>
      </div>

      <div className="topbar-right">
        <span className="lat-pill" title={binance?.note || "Binance API"}>
          <span className={`lat-dot ${binance ? (binance.ok ? "" : "down") : "warn"}`} />
          Binance {binance?.ms != null ? `${binance.ms}ms` : "—"}
        </span>
        <span className="lat-pill" title={lse?.note || "LSE News API"}>
          <span className={`lat-dot ${lse ? (lse.status === 401 ? "warn" : lse.ok ? "" : "down") : "warn"}`} />
          LSE {lse?.ms != null ? `${lse.ms}ms` : "—"}
        </span>
        <button type="button" className="btn" onClick={onScan} disabled={scanning}>
          {scanning ? "Scanning…" : "↻ Scan"}
        </button>
        <button
          type="button"
          className={`btn btn-pause ${paused ? "active" : ""}`}
          onClick={onTogglePause}
          aria-pressed={paused}
        >
          {paused ? "▶ Resume" : "⏸ Pause"}
        </button>
      </div>
    </header>
  );
}

/* ── kpi row ────────────────────────────────────────────────── */

function KpiRow({ equity, equityPoints, todayPnl, tradesToday, positions, openRisk, riskUsedPct, gauge, sourceCount }) {
  const gaugeVal = Number.isFinite(Number(gauge)) ? Number(gauge) : 0;
  const gaugePct = Math.max(0, Math.min(100, (gaugeVal + 100) / 2));
  const gaugeLabel = gaugeVal >= 15 ? "Bullish" : gaugeVal <= -15 ? "Bearish" : "Neutral";
  const gaugeClass = gaugeVal >= 15 ? "pos" : gaugeVal <= -15 ? "neg" : "muted";
  const notional = positions.reduce((sum, p) => sum + (p.qty || 0) * (p.entry || 0), 0);

  return (
    <section className="kpi-grid" aria-label="Account overview">
      <div className="card kpi">
        <div className="kpi-top">
          <span className="kpi-label">Portfolio Equity</span>
          <span className="card-meta">Virtual</span>
        </div>
        <div className="kpi-value">
          ${equity.toLocaleString("en-US", { maximumFractionDigits: 2 })}
        </div>
        <EquitySparkline points={equityPoints} />
      </div>

      <div className="card kpi">
        <div className="kpi-top">
          <span className="kpi-label">Today&apos;s P&amp;L</span>
          <span className="card-meta">{tradesToday} closed</span>
        </div>
        <div className={`kpi-value ${todayPnl < 0 ? "neg" : todayPnl > 0 ? "pos" : ""}`}>
          {fmtMoney(todayPnl, true)}
        </div>
        <div className="kpi-sub">
          Daily risk used: <strong className="mono">{riskUsedPct.toFixed(1)}%</strong> of 2% cap
        </div>
      </div>

      <div className="card kpi">
        <div className="kpi-top">
          <span className="kpi-label">Open Positions</span>
          <span className="card-meta mono">{fmtMoney(notional)} exp</span>
        </div>
        <div className="kpi-value">{positions.length}</div>
        <div className="kpi-sub">
          Open risk: <strong className="mono">{fmtMoney(openRisk)}</strong>
        </div>
      </div>

      <div className="card kpi">
        <div className="kpi-top">
          <span className="kpi-label">News Sentiment</span>
          <span className={`badge ${gaugeVal >= 15 ? "badge-bullish" : gaugeVal <= -15 ? "badge-bearish" : "badge-neutral"}`}>
            {gaugeLabel}
          </span>
        </div>
        <div className={`kpi-value ${gaugeClass}`}>
          {gaugeVal > 0 ? "+" : ""}{gaugeVal.toFixed(1)}
        </div>
        <div>
          <div className="sentiment-track" aria-label={`Sentiment gauge ${gaugeVal.toFixed(1)}`}>
            <div className="sentiment-thumb" style={{ left: `${gaugePct}%` }} />
          </div>
          <div className="kpi-sub">{sourceCount} active feed{sourceCount === 1 ? "" : "s"}</div>
        </div>
      </div>
    </section>
  );
}

/* ── live ticker strip ──────────────────────────────────────── */

function TickerStrip({ opportunities, selectedSymbol, onSelect }) {
  if (!opportunities || opportunities.length === 0) return null;
  return (
    <section className="ticker-strip" aria-label="Watchlist">
      {opportunities.slice(0, 6).map((op) => {
        const chg = op.change_24h;
        const active = selectedSymbol === op.ticker;
        return (
          <button
            key={op.symbol}
            type="button"
            className={`ticker-chip ${active ? "active" : ""}`}
            onClick={() => onSelect(op.ticker)}
          >
            <div className="ticker-chip-top">
              <span className="ticker-sym">{op.base || op.symbol}</span>
              <span className={`setup-dot ${op.setup}`} title={op.setup} />
            </div>
            <span className="ticker-price">{fmtPrice(op.price)}</span>
            <span className={`ticker-chg ${chg == null ? "muted" : chg < 0 ? "neg" : "pos"}`}>
              {fmtPct(chg)} 24h
            </span>
          </button>
        );
      })}
    </section>
  );
}

/* ── side rail cards ────────────────────────────────────────── */

function RiskCard({ riskUsedPct, openRisk, equity, dailyLimitPct = 2.0 }) {
  const limitUsd = equity * (dailyLimitPct / 100);
  const clamped = Math.max(0, Math.min(100, riskUsedPct));
  return (
    <section className="card">
      <div className="card-head">
        <h2 className="card-title">Daily Risk Budget</h2>
        <span className="card-meta mono">{clamped.toFixed(1)}%</span>
      </div>
      <div className="card-body">
        <div
          className="risk-bar"
          role="progressbar"
          aria-valuenow={clamped}
          aria-valuemin={0}
          aria-valuemax={100}
        >
          <div
            className={`risk-fill ${clamped >= 70 ? "high" : ""}`}
            style={{ width: `${Math.max(clamped, clamped > 0 ? 3 : 0)}%` }}
          />
        </div>
        <div className="risk-stats">
          <span>Open risk: <strong className="mono">{fmtMoney(openRisk)}</strong></span>
          <span>Limit ({dailyLimitPct}%): <strong className="mono">{fmtMoney(limitUsd)}</strong></span>
        </div>
      </div>
    </section>
  );
}

function PositionsCard({ positions, pricesBySymbol, onClose, closingSymbol }) {
  return (
    <section className="card">
      <div className="card-head">
        <h2 className="card-title">Open Paper Positions</h2>
        <span className="card-meta">{positions.length} active</span>
      </div>
      <div className="card-body">
        {positions.length === 0 ? (
          <div className="empty-state">
            No open positions. Pick a setup from the scanner below to place a paper trade.
          </div>
        ) : (
          positions.map((pos) => {
            const live = pricesBySymbol[pos.symbol] ?? pos.entry;
            const upnl =
              pos.side === "long"
                ? (live - pos.entry) * pos.qty
                : (pos.entry - live) * pos.qty;
            return (
              <div className="position-item" key={pos.symbol}>
                <div className="pos-head">
                  <div className="card-title-row">
                    <span className="badge badge-signal">{pos.side}</span>
                    <strong className="mono">{pos.symbol}</strong>
                  </div>
                  <div className="card-title-row">
                    <span className={`mono ${upnl < 0 ? "neg" : "pos"}`} style={{ fontSize: 12.5, fontWeight: 600 }}>
                      {fmtMoney(upnl, true)}
                    </span>
                    <button
                      type="button"
                      className="btn btn-danger btn-sm"
                      onClick={() => onClose(pos.symbol)}
                      disabled={closingSymbol === pos.symbol}
                    >
                      {closingSymbol === pos.symbol ? "…" : "Close"}
                    </button>
                  </div>
                </div>
                <div className="pos-meta-grid mono">
                  <div>
                    <span className="pos-meta-label">Entry</span>
                    {fmtPrice(pos.entry)}
                  </div>
                  <div>
                    <span className="pos-meta-label">Stop</span>
                    <span className="neg">{pos.stop_loss ? fmtPrice(pos.stop_loss) : "—"}</span>
                  </div>
                  <div>
                    <span className="pos-meta-label">Target</span>
                    <span className="pos">{pos.take_profit ? fmtPrice(pos.take_profit) : "—"}</span>
                  </div>
                </div>
              </div>
            );
          })
        )}
      </div>
    </section>
  );
}

function ActivityCard({ events }) {
  const interesting = useMemo(() => {
    const list = (events ?? []).filter((e) => e.level !== "info" || !String(e.msg).startsWith("news refresh"));
    return list.slice(-14).reverse();
  }, [events]);

  return (
    <section className="card activity-card">
      <div className="card-head">
        <h2 className="card-title">Engine Activity</h2>
        <span className="card-meta">{interesting.length} events</span>
      </div>
      <div className="card-body">
        {interesting.length === 0 ? (
          <div className="empty-state">No signal or order events recorded yet.</div>
        ) : (
          <div className="activity-list">
            {interesting.map((ev) => (
              <div className="activity-row" key={ev.id}>
                <div style={{ display: "flex", gap: 8, alignItems: "flex-start", minWidth: 0 }}>
                  <span className={`badge badge-${ev.level || "info"}`}>{ev.level || "info"}</span>
                  <span className="activity-msg">{ev.msg}</span>
                </div>
                <span className="activity-time">{formatAge(ev.ts)}</span>
              </div>
            ))}
          </div>
        )}
      </div>
    </section>
  );
}

/* ── paper trade scanner ────────────────────────────────────── */

function ScannerCard({
  scanner,
  timeframe,
  onTimeframe,
  scanning,
  onRefresh,
  onSelectChart,
  onTrade,
  openSymbols,
  isLiveMode,
}) {
  const ops = scanner?.opportunities ?? [];
  const summary = scanner?.summary;

  return (
    <section className="card">
      <div className="card-head">
        <div className="card-title-row">
          <h2 className="card-title">Paper Trade Scanner</h2>
          {summary && (
            <>
              <span className="badge badge-signal">{summary.signals} signal{summary.signals === 1 ? "" : "s"}</span>
              <span className="badge badge-bullish">{summary.bullish} bullish</span>
              <span className="badge badge-watch">{summary.watch} watch</span>
            </>
          )}
        </div>
        <div className="card-title-row">
          {scanner?.scanned_at && (
            <span className="card-meta">Updated {formatAge(scanner.scanned_at)}</span>
          )}
          <div className="segmented" role="group" aria-label="Scanner timeframe">
            {["4h", "1h", "1d"].map((tf) => (
              <button
                key={tf}
                type="button"
                className={`seg-btn ${timeframe === tf ? "active" : ""}`}
                onClick={() => onTimeframe(tf)}
              >
                {tf.toUpperCase()}
              </button>
            ))}
          </div>
          <button type="button" className="btn btn-sm" onClick={onRefresh} disabled={scanning}>
            {scanning ? "Scanning…" : "Refresh"}
          </button>
        </div>
      </div>

      <div className="card-body" style={{ paddingTop: 10 }}>
        {ops.length === 0 ? (
          <div className="empty-state">
            {scanning ? "Scanning live Binance markets…" : "No market scan data available yet. Click Refresh."}
          </div>
        ) : (
          <div className="scanner-table-wrap">
            <table className="scanner-table">
              <thead>
                <tr>
                  <th>Asset</th>
                  <th>Price / 24h</th>
                  <th>Setup Score</th>
                  <th>TrendRider Checks</th>
                  <th>News</th>
                  <th>Suggested Bracket (1% risk)</th>
                  <th style={{ textAlign: "right" }}>Paper Action</th>
                </tr>
              </thead>
              <tbody>
                {ops.map((op) => {
                  const hasPos = openSymbols.has(op.symbol);
                  const cond = op.conditions || {};
                  const ind = op.indicators || {};
                  const br = op.bracket || {};
                  const sent = op.sentiment || {};
                  return (
                    <tr key={op.symbol}>
                      <td>
                        <button
                          type="button"
                          className="asset-btn"
                          onClick={() => onSelectChart(op.ticker)}
                          title={`Load ${op.symbol} on chart`}
                        >
                          <span className="asset-sym">{op.base || op.symbol}</span>
                          <span className="asset-pair mono">{op.symbol} · {op.timeframe}</span>
                        </button>
                      </td>

                      <td className="mono">
                        <div>{fmtPrice(op.price)}</div>
                        <div className={op.change_24h < 0 ? "neg" : "pos"} style={{ fontSize: 11 }}>
                          {fmtPct(op.change_24h)}
                        </div>
                      </td>

                      <td>
                        <div className="score-cell">
                          <div className="score-top">
                            <span className={`badge ${SETUP_BADGE[op.setup] || "badge-neutral"}`}>
                              {op.setup}
                            </span>
                            <span className="mono" style={{ fontSize: 12, fontWeight: 600 }}>
                              {op.score}
                            </span>
                          </div>
                          <div className="score-bar">
                            <div
                              className={`score-fill ${op.setup}`}
                              style={{ width: `${op.score || 0}%` }}
                            />
                          </div>
                        </div>
                      </td>

                      <td>
                        <div className="check-list">
                          <span className={`check-chip ${cond.ema_bull ? "ok" : ""}`}>
                            {cond.ema_cross_up ? "EMA CROSS ▲" : cond.ema_bull ? "EMA 21>55" : "EMA 21<55"}
                          </span>
                          <span className={`check-chip ${cond.above_trend ? "ok" : ""}`}>
                            {cond.above_trend ? "> EMA200" : "< EMA200"}
                          </span>
                          <span
                            className={`check-chip ${
                              cond.rsi_overbought ? "warn" : cond.rsi_ok ? "ok" : ""
                            }`}
                          >
                            RSI {ind.rsi14 ?? "—"}
                          </span>
                        </div>
                      </td>

                      <td>
                        {sent.score == null ? (
                          <span className="badge badge-neutral">Neutral</span>
                        ) : sent.veto ? (
                          <span className="badge badge-override">Veto {sent.score.toFixed(2)}</span>
                        ) : sent.score >= 0.3 ? (
                          <span className="badge badge-bullish">+{sent.score.toFixed(2)}</span>
                        ) : (
                          <span className="badge badge-neutral">
                            {sent.score > 0 ? "+" : ""}{sent.score.toFixed(2)}
                          </span>
                        )}
                      </td>

                      <td>
                        {br.qty > 0 ? (
                          <div className="bracket-text">
                            <span>
                              <span className="muted">SL </span>
                              <span className="neg">{fmtPrice(br.stop_loss)}</span>
                              <span className="muted"> · TP </span>
                              <span className="pos">{fmtPrice(br.take_profit)}</span>
                            </span>
                            <span className="muted" style={{ fontSize: 10.5 }}>
                              Qty {br.qty} · {fmtMoney(br.notional)} · Risk {fmtMoney(br.risk_amount)}
                            </span>
                          </div>
                        ) : (
                          <span className="muted">—</span>
                        )}
                      </td>

                      <td style={{ textAlign: "right" }}>
                        {hasPos ? (
                          <span className="badge badge-signal">Open</span>
                        ) : (
                          <button
                            type="button"
                            className="btn btn-trade btn-sm"
                            disabled={op.status !== "ok" || isLiveMode}
                            title={
                              isLiveMode
                                ? "Paper execution disabled in live mode"
                                : op.summary || "Open paper trade ticket"
                            }
                            onClick={() => onTrade(op)}
                          >
                            Paper Buy
                          </button>
                        )}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </div>
    </section>
  );
}

/* ── paper trade modal ──────────────────────────────────────── */

function PaperTradeModal({ opportunity, equity, mode, onClose, onExecute }) {
  const [riskPct, setRiskPct] = useState(1.0);
  const [stopLoss, setStopLoss] = useState(String(opportunity.bracket?.stop_loss || ""));
  const [takeProfit, setTakeProfit] = useState(String(opportunity.bracket?.take_profit || ""));
  const [bypassNews, setBypassNews] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [errMsg, setErrMsg] = useState("");

  const price = Number(opportunity.price || 0);
  const sl = Number(stopLoss || 0);
  const tp = Number(takeProfit || 0);
  const stopDist = sl > 0 && sl < price ? price - sl : price * 0.02;
  const rewardDist = tp > price ? tp - price : 0;
  const rr = stopDist > 0 && rewardDist > 0 ? rewardDist / stopDist : 0;
  const riskUsd = equity * (riskPct / 100);
  const rawQty = stopDist > 0 ? Math.min(riskUsd / stopDist, (equity * 3) / Math.max(price, 1e-9)) : 0;
  const qtyDecimals = price >= 1000 ? 5 : price >= 10 ? 3 : 2;
  const qty = Number(rawQty.toFixed(qtyDecimals));
  const notional = qty * price;
  const vetoed = Boolean(opportunity.sentiment?.veto);

  const handleSubmit = async (e) => {
    e.preventDefault();
    setErrMsg("");
    if (qty <= 0) {
      setErrMsg("Calculated quantity must be greater than zero.");
      return;
    }
    setSubmitting(true);
    try {
      await onExecute({
        symbol: opportunity.symbol,
        side: "long",
        timeframe: opportunity.timeframe,
        price,
        qty,
        risk_pct: riskPct,
        stop_loss: sl > 0 ? sl : null,
        take_profit: tp > 0 ? tp : null,
        bypass_news_gate: bypassNews,
      });
    } catch (err) {
      setErrMsg(err.message || String(err));
      setSubmitting(false);
    }
  };

  return (
    <div className="modal-backdrop" role="dialog" aria-modal="true" aria-labelledby="trade-modal-title">
      <form className="modal" onSubmit={handleSubmit}>
        <div className="modal-head">
          <div>
            <h3 id="trade-modal-title" style={{ margin: 0, fontSize: 16 }}>
              Paper Buy · {opportunity.symbol}
            </h3>
            <span className="card-meta mono">
              Live price {fmtPrice(price)} · {opportunity.timeframe.toUpperCase()} · Score {opportunity.score}
            </span>
          </div>
          <button type="button" className="btn btn-sm" onClick={onClose}>✕</button>
        </div>

        <div className="modal-body">
          <div className="paper-banner">
            <span>Executing via <strong>{MODE_LABELS[mode] || mode}</strong> — virtual funds only</span>
            <span className={`badge ${SETUP_BADGE[opportunity.setup] || "badge-neutral"}`}>{opportunity.setup}</span>
          </div>

          {vetoed && (
            <div className="veto-banner">
              <strong>Sentiment veto active</strong> ({opportunity.sentiment?.score?.toFixed(2)}).
              Check the box below only if you intentionally want to override the news gate.
            </div>
          )}

          <div className="field">
            <label>Risk per trade (% of equity)</label>
            <div className="risk-presets">
              {[0.25, 0.5, 1.0, 2.0].map((val) => (
                <button
                  key={val}
                  type="button"
                  className={`btn btn-sm ${riskPct === val ? "btn-primary" : ""}`}
                  style={{ flex: 1 }}
                  onClick={() => setRiskPct(val)}
                >
                  {val}%
                </button>
              ))}
            </div>
          </div>

          <div className="form-grid">
            <div className="field">
              <label htmlFor="sl-input">Stop Loss ($)</label>
              <input
                id="sl-input"
                type="number"
                step="any"
                className="input"
                value={stopLoss}
                onChange={(e) => setStopLoss(e.target.value)}
              />
            </div>
            <div className="field">
              <label htmlFor="tp-input">Take Profit ($)</label>
              <input
                id="tp-input"
                type="number"
                step="any"
                className="input"
                value={takeProfit}
                onChange={(e) => setTakeProfit(e.target.value)}
              />
            </div>
          </div>

          <div className="summary-box mono">
            <div className="summary-item">
              <span>Position Size</span>
              <strong>{qty} {opportunity.base}</strong>
            </div>
            <div className="summary-item">
              <span>Notional Value</span>
              <strong>{fmtMoney(notional)}</strong>
            </div>
            <div className="summary-item">
              <span>Max Risk ({riskPct}%)</span>
              <strong className="neg">{fmtMoney(riskUsd)}</strong>
            </div>
            <div className="summary-item">
              <span>Reward : Risk</span>
              <strong className="pos">{rr > 0 ? `${rr.toFixed(2)}R` : "—"}</strong>
            </div>
          </div>

          {vetoed && (
            <label className="checkbox-row">
              <input
                type="checkbox"
                checked={bypassNews}
                onChange={(e) => setBypassNews(e.target.checked)}
              />
              Override news sentiment veto for this paper trade
            </label>
          )}

          {errMsg && <div className="veto-banner" style={{ borderColor: "rgba(244,63,94,0.5)", color: "#fda4af", background: "rgba(244,63,94,0.12)" }}>{errMsg}</div>}
        </div>

        <div className="modal-foot">
          <button type="button" className="btn" onClick={onClose} disabled={submitting}>
            Cancel
          </button>
          <button type="submit" className="btn btn-primary" disabled={submitting || (vetoed && !bypassNews)}>
            {submitting ? "Executing…" : `Execute Paper Buy (${fmtMoney(notional)})`}
          </button>
        </div>
      </form>
    </div>
  );
}

/* ── headlines card ─────────────────────────────────────────── */

function HeadlinesCard({ items }) {
  const [filter, setFilter] = useState("ALL");

  const processed = useMemo(() => {
    return (items ?? [])
      .map((item, idx) => {
        const ts = publishedTs(item.published);
        return {
          id: item.url || `news-${idx}`,
          title: item.title,
          source: prettySource(item.source),
          ts,
          age: formatAge(ts),
          url: item.url,
          sentiment: Number(item.sentiment ?? 0),
          tickers: Array.isArray(item.tickers) ? item.tickers : [],
        };
      })
      .sort((a, b) => (b.ts ?? 0) - (a.ts ?? 0));
  }, [items]);

  const filtered = useMemo(() => {
    const list =
      filter === "ALL"
        ? processed
        : processed.filter((it) => it.tickers.includes(filter));
    return list.slice(0, 8);
  }, [processed, filter]);

  return (
    <section className="card">
      <div className="card-head">
        <div className="card-title-row">
          <h2 className="card-title">Market Headlines &amp; Sentiment</h2>
          <span className="card-meta">{filtered.length} shown</span>
        </div>
        <div className="filter-pills">
          {["ALL", "BTC", "ETH", "SOL", "XRP"].map((sym) => (
            <button
              key={sym}
              type="button"
              className={`pill-btn ${filter === sym ? "active" : ""}`}
              onClick={() => setFilter(sym)}
            >
              {sym}
            </button>
          ))}
        </div>
      </div>
      <div className="card-body">
        {filtered.length === 0 ? (
          <div className="empty-state">No headlines matching {filter}.</div>
        ) : (
          <div className="headline-grid">
            {filtered.map((item) => (
              <article className="headline" key={item.id}>
                {item.url ? (
                  <a className="headline-title" href={item.url} target="_blank" rel="noreferrer">
                    {item.title}
                  </a>
                ) : (
                  <span className="headline-title">{item.title}</span>
                )}
                <div className="headline-foot">
                  <span className="headline-meta">
                    {item.source} · {item.age}
                  </span>
                  <div style={{ display: "flex", gap: 5, alignItems: "center" }}>
                    {item.tickers.slice(0, 3).map((t) => (
                      <span className="check-chip" key={t}>{t}</span>
                    ))}
                    <span
                      className={`badge ${
                        item.sentiment >= 0.15
                          ? "badge-bullish"
                          : item.sentiment <= -0.15
                          ? "badge-bearish"
                          : "badge-neutral"
                      }`}
                    >
                      {item.sentiment > 0 ? "+" : ""}{item.sentiment.toFixed(2)}
                    </span>
                  </div>
                </div>
              </article>
            ))}
          </div>
        )}
      </div>
    </section>
  );
}

/* ── app root ───────────────────────────────────────────────── */

export default function App() {
  const [selectedSymbol, setSelectedSymbol] = useState("BINANCE:BTCUSDT");
  const [timeframe, setTimeframe] = useState("4h");
  const [tradeTarget, setTradeTarget] = useState(null);
  const [closingSymbol, setClosingSymbol] = useState(null);
  const [manualScanning, setManualScanning] = useState(false);
  const [toasts, setToasts] = useState([]);

  const health = usePoll("/health", 15000);
  const heartbeat = usePoll("/heartbeat", 10000);
  const news = usePoll("/news", 30000);
  const state = usePoll("/state", 5000);
  const events = usePoll("/events?limit=60", 5000);
  const scanner = usePoll(`/scanner?timeframe=${timeframe}`, 60000);

  const pushToast = useCallback((msg, kind = "ok") => {
    const id = `${Date.now()}-${Math.random()}`;
    setToasts((prev) => [...prev.slice(-3), { id, msg, kind }]);
    setTimeout(() => {
      setToasts((prev) => prev.filter((t) => t.id !== id));
    }, 4500);
  }, []);

  const binanceDown = heartbeat.data?.binance?.ok === false;
  const error = Boolean(health.error || heartbeat.error || binanceDown);
  const mode = health.data?.mode || state.data?.mode || "testnet";
  const paused = Boolean(state.data?.paused);

  const equityPoints = state.data?.equity ?? [];
  const equity = equityPoints.length ? Number(equityPoints[equityPoints.length - 1].equity) : 10000;
  const positions = state.data?.positions ?? [];
  const openSymbols = useMemo(() => new Set(positions.map((p) => p.symbol)), [positions]);
  const todayPnl = Number(state.data?.today_pnl ?? 0);
  const openRisk = Number(state.data?.open_risk_usd ?? 0);
  const riskUsedPct = Number(state.data?.risk_used_pct ?? 0);

  const startOfDay = new Date();
  startOfDay.setHours(0, 0, 0, 0);
  const tradesToday = (state.data?.history ?? []).filter(
    (t) => Number(t.closed_ts || 0) * 1000 >= startOfDay.getTime()
  ).length;

  const pricesBySymbol = useMemo(() => {
    const map = {};
    for (const op of scanner.data?.opportunities ?? []) {
      if (op.symbol && op.price) map[op.symbol] = Number(op.price);
    }
    return map;
  }, [scanner.data]);

  const sourceStatuses = news.data?.sources_status ?? {};
  const activeSourceCount = Object.values(sourceStatuses).filter((v) => v === "ok").length;

  const handleTogglePause = async () => {
    try {
      const res = await fetch("/bot/pause", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ paused: !paused }),
      });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const json = await res.json();
      pushToast(json.paused ? "Bot paused — entries held, exits active." : "Bot resumed scanning.", json.paused ? "warn" : "ok");
      state.reload();
      events.reload();
    } catch (err) {
      pushToast(`Failed to toggle pause: ${err.message}`, "err");
    }
  };

  const handleForceScan = async () => {
    setManualScanning(true);
    try {
      const res = await fetch(`/scanner?timeframe=${timeframe}&refresh=true`, { cache: "no-store" });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const json = await res.json();
      scanner.reload();
      pushToast(
        `Scanned ${json.summary?.total ?? 0} pairs (${json.summary?.signals ?? 0} signal, ${json.summary?.bullish ?? 0} bullish).`,
        "ok"
      );
    } catch (err) {
      pushToast(`Scan failed: ${err.message}`, "err");
    } finally {
      setManualScanning(false);
    }
  };

  const handleExecutePaper = async (body) => {
    const res = await fetch("/paper/trade", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    const json = await res.json();
    if (!res.ok) {
      throw new Error(json.detail || `Order rejected (HTTP ${res.status})`);
    }
    if (json.status === "blocked_by_sentiment") {
      throw new Error((json.detail || []).join(" · ") || "Blocked by sentiment gate.");
    }
    setTradeTarget(null);
    pushToast(
      `Paper BUY executed: ${json.position?.qty} ${json.position?.symbol} @ ${fmtPrice(json.position?.entry)}`,
      "ok"
    );
    state.reload();
    events.reload();
  };

  const handleClosePosition = async (symbol) => {
    setClosingSymbol(symbol);
    try {
      const res = await fetch("/paper/close", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ symbol, price: pricesBySymbol[symbol] }),
      });
      const json = await res.json();
      if (!res.ok) throw new Error(json.detail || `HTTP ${res.status}`);
      const pnl = json.closed?.pnl;
      pushToast(
        `Closed ${symbol}${pnl != null ? ` · P&L ${fmtMoney(pnl, true)}` : ""}`,
        pnl != null && pnl < 0 ? "warn" : "ok"
      );
      state.reload();
      events.reload();
    } catch (err) {
      pushToast(`Close failed: ${err.message}`, "err");
    } finally {
      setClosingSymbol(null);
    }
  };

  const chartLabel = selectedSymbol.replace("BINANCE:", "").replace("USDT", " / USDT");

  return (
    <div className="app">
      <TopBar
        mode={mode}
        paused={paused}
        error={error}
        lastSignalTs={state.data?.last_signal_ts}
        heartbeat={heartbeat.data}
        scanning={manualScanning}
        onScan={handleForceScan}
        onTogglePause={handleTogglePause}
      />

      <KpiRow
        equity={equity}
        equityPoints={equityPoints}
        todayPnl={todayPnl}
        tradesToday={tradesToday}
        positions={positions}
        openRisk={openRisk}
        riskUsedPct={riskUsedPct}
        gauge={news.data?.gauge ?? state.data?.gauge ?? 0}
        sourceCount={activeSourceCount || (health.data?.news_sources?.length ?? 0)}
      />

      <TickerStrip
        opportunities={scanner.data?.opportunities ?? []}
        selectedSymbol={selectedSymbol}
        onSelect={setSelectedSymbol}
      />

      <section className="main-grid">
        <section className="card chart-card">
          <div className="card-head">
            <div className="card-title-row">
              <h2 className="card-title">{chartLabel}</h2>
              <span className="card-meta mono">BINANCE SPOT · {timeframe.toUpperCase()}</span>
            </div>
            <div className="segmented" role="group" aria-label="Chart timeframe">
              {["1h", "4h", "1d"].map((tf) => (
                <button
                  key={tf}
                  type="button"
                  className={`seg-btn ${timeframe === tf ? "active" : ""}`}
                  onClick={() => setTimeframe(tf)}
                >
                  {tf.toUpperCase()}
                </button>
              ))}
            </div>
          </div>
          <TradingViewChart symbol={selectedSymbol} timeframe={timeframe} />
        </section>

        <div className="side-col">
          <RiskCard
            riskUsedPct={riskUsedPct}
            openRisk={openRisk}
            equity={equity}
            dailyLimitPct={state.data?.daily_limit_pct ?? 2.0}
          />
          <PositionsCard
            positions={positions}
            pricesBySymbol={pricesBySymbol}
            onClose={handleClosePosition}
            closingSymbol={closingSymbol}
          />
          <ActivityCard events={events.data?.events ?? []} />
        </div>
      </section>

      <ScannerCard
        scanner={scanner.data}
        timeframe={timeframe}
        onTimeframe={setTimeframe}
        scanning={manualScanning}
        onRefresh={handleForceScan}
        onSelectChart={setSelectedSymbol}
        onTrade={setTradeTarget}
        openSymbols={openSymbols}
        isLiveMode={mode === "live"}
      />

      <HeadlinesCard items={news.data?.items ?? []} />

      {tradeTarget && (
        <PaperTradeModal
          opportunity={tradeTarget}
          equity={equity}
          mode={mode}
          onClose={() => setTradeTarget(null)}
          onExecute={handleExecutePaper}
        />
      )}

      {toasts.length > 0 && (
        <div className="toast-wrap" aria-live="polite">
          {toasts.map((t) => (
            <div key={t.id} className={`toast ${t.kind}`}>
              {t.msg}
            </div>
          ))}
        </div>
      )}
    </div>
  );
}
