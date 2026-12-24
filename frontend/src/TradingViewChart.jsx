import { useEffect, useRef, useState } from "react";

const WIDGET_SCRIPT =
  "https://s3.tradingview.com/external-embedding/embed-widget-advanced-chart.js";

const TF_TO_INTERVAL = {
  "1h": "60",
  "4h": "240",
  "1d": "D",
};

export default function TradingViewChart({ symbol = "BINANCE:BTCUSDT", timeframe = "4h" }) {
  const containerRef = useRef(null);
  const [status, setStatus] = useState("loading");
  const interval = TF_TO_INTERVAL[timeframe] || "240";

  useEffect(() => {
    const container = containerRef.current;
    if (!container) return undefined;

    let cancelled = false;
    setStatus("loading");
    container.innerHTML = "";

    const widget = document.createElement("div");
    widget.className = "tradingview-widget-container__widget";
    container.appendChild(widget);

    const script = document.createElement("script");
    script.type = "text/javascript";
    script.async = true;
    script.src = WIDGET_SCRIPT;
    script.text = JSON.stringify({
      autosize: true,
      symbol,
      interval,
      timezone: "Etc/UTC",
      theme: "dark",
      style: "1",
      locale: "en",
      backgroundColor: "#111419",
      gridColor: "rgba(255, 255, 255, 0.04)",
      hide_top_toolbar: false,
      hide_side_toolbar: false,
      hide_legend: false,
      hide_volume: false,
      allow_symbol_change: false,
      save_image: false,
      calendar: false,
      withdateranges: true,
      support_host: "https://www.tradingview.com",
    });
    script.onload = () => {
      if (!cancelled) setStatus("live");
    };
    script.onerror = () => {
      if (!cancelled) setStatus("unavailable");
    };
    container.appendChild(script);

    return () => {
      cancelled = true;
      container.innerHTML = "";
    };
  }, [symbol, interval]);

  const externalUrl = `https://www.tradingview.com/chart/?symbol=${encodeURIComponent(
    symbol
  )}&interval=${encodeURIComponent(interval)}`;

  return (
    <div className="chart-wrap">
      <div
        ref={containerRef}
        className="tradingview-widget-container candle-chart"
      />
      {status !== "live" && (
        <span className="chart-note">
          {status === "loading" ? (
            `Loading ${symbol.replace("BINANCE:", "")} chart…`
          ) : (
            <>
              TradingView chart unavailable ·{" "}
              <a href={externalUrl} target="_blank" rel="noopener noreferrer">
                open on TradingView ↗
              </a>
            </>
          )}
        </span>
      )}
    </div>
  );
}
