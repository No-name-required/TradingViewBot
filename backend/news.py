"""News collectors + hub: London Strategic Edge first, RSS as auxiliary.

The hub refreshes on a cadence, summarizes each item (LLM or heuristic),
keeps a bounded rolling window, and exposes:
  * a rolling sentiment gauge (-100..+100)
  * per-ticker sentiment averages
  * per-source status (ok / unauthorized / error) for the dashboard header
"""
from __future__ import annotations

import html
import json
import re
import threading
import time
import xml.etree.ElementTree as ET
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Optional

from .config import Settings
from .llm import Summary, heuristic_summarize, summarize_text

MAX_ITEMS_PER_SOURCE = 40
RSS_ITEMS_PER_FEED = 10


@dataclass
class NewsItem:
    url: str
    title: str
    source: str
    published: Optional[str]
    summary: str
    sentiment: float
    tickers: list[str]
    engine: str
    fetched_ts: float

    def to_dict(self) -> dict:
        return {
            "url": self.url,
            "title": self.title,
            "source": self.source,
            "published": self.published,
            "summary": self.summary,
            "sentiment": self.sentiment,
            "tickers": self.tickers,
            "engine": self.engine,
        }


class NewsSourceError(RuntimeError):
    def __init__(self, message: str, status: str = "error") -> None:
        super().__init__(message)
        self.status = status


# ── pure parsers (unit-testable, no network) ─────────────────────────────────
def _strip_tags(text: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", text or ""))).strip()


def parse_rss(xml_text: str, source_name: str) -> list[dict]:
    """Parse RSS 2.0 / Atom into raw item dicts."""
    root = ET.fromstring(xml_text)
    items: list[dict] = []
    for node in list(root.iter()):
        tag = node.tag.split("}")[-1].lower()
        if tag not in ("item", "entry"):
            continue
        get = {}
        for child in node:
            get[child.tag.split("}")[-1].lower()] = (child.text or "").strip()
        title = _strip_tags(get.get("title", ""))
        link = get.get("link", "") or ""
        if not link:
            for child in node:
                if child.tag.split("}")[-1].lower() == "link":
                    link = (child.get("href") or child.text or "").strip()
                    break
        published = get.get("pubdate") or get.get("published") or get.get("updated") or None
        description = _strip_tags(get.get("description") or get.get("summary") or "")[:400]
        if title:
            items.append(
                {
                    "title": title,
                    "url": link,
                    "source": source_name,
                    "published": published,
                    "description": description,
                }
            )
    return items


def parse_lse_json(obj: Any, source_name: str = "LSE") -> list[dict]:
    """Accept the shapes an LSE-style news API might return."""
    if isinstance(obj, dict):
        for key in ("items", "news", "data", "results", "articles", "headlines"):
            if isinstance(obj.get(key), list):
                obj = obj[key]
                break
        else:
            obj = [obj]
    if not isinstance(obj, list):
        raise NewsSourceError("unexpected LSE news payload shape")
    items: list[dict] = []
    for row in obj:
        if not isinstance(row, dict):
            continue
        title = str(row.get("title") or row.get("headline") or "").strip()
        if not title:
            continue
        items.append(
            {
                "title": title,
                "url": str(row.get("url") or row.get("link") or ""),
                "source": source_name,
                "published": row.get("published") or row.get("publishedAt") or row.get("date") or row.get("time"),
                "description": _strip_tags(str(row.get("summary") or row.get("description") or ""))[:400],
            }
        )
    return items


# ── collectors ───────────────────────────────────────────────────────────────
class LSENewsCollector:
    """London Strategic Edge news API (api.londonstrategicedge.com/news).

    The endpoint answers 401 without a key; supply ``TRENDRIDER_LSE_API_KEY``
    (free plan key from londonstrategicedge.com).
    """

    def __init__(self, url: str, api_key: str, session: Any = None) -> None:
        self.url = url
        self.api_key = api_key
        self._session = session
        self.last_status = "idle"

    def _get(self) -> Any:
        if self._session is not None:
            return self._session
        import requests

        return requests

    def fetch(self) -> list[dict]:
        requests = self._get()
        headers = {"User-Agent": "TrendRider-NewsHub/1.0"}
        if self.api_key:
            headers["X-API-Key"] = self.api_key
            headers["Authorization"] = f"Bearer {self.api_key}"
        try:
            resp = requests.get(self.url, headers=headers, timeout=15)
        except Exception as exc:
            self.last_status = "error"
            raise NewsSourceError(f"{type(exc).__name__}: {exc}") from exc
        if resp.status_code in (401, 403):
            self.last_status = "unauthorized"
            raise NewsSourceError(
                "LSE news API returned 401/403 - set TRENDRIDER_LSE_API_KEY", status="unauthorized"
            )
        if resp.status_code != 200:
            self.last_status = f"http_{resp.status_code}"
            raise NewsSourceError(
                f"LSE news API returned HTTP {resp.status_code}", status=self.last_status
            )
        try:
            items = parse_lse_json(resp.json(), source_name="LSE")
        except NewsSourceError as exc:
            self.last_status = exc.status
            raise
        except Exception as exc:
            self.last_status = "error"
            raise NewsSourceError(f"bad LSE payload: {exc}") from exc
        self.last_status = "ok"
        return items


class RSSNewsCollector:
    """Auxiliary RSS sources (clearly labelled by source name in the UI)."""

    def __init__(self, urls: Iterable[str], session: Any = None) -> None:
        self.urls = [u.strip() for u in urls if u.strip()]
        self._session = session
        self.last_status = "idle"

    def fetch(self) -> list[dict]:
        requests = self._session
        if requests is None:
            import requests as _requests

            requests = _requests
        per_feed: list[list[dict]] = []
        errors = 0
        for url in self.urls:
            name = re.sub(r"^https?://", "", url).split("/")[0]
            try:
                resp = requests.get(url, headers={"User-Agent": "TrendRider-NewsHub/1.0"}, timeout=15)
                resp.raise_for_status()
                rows = parse_rss(resp.text, source_name=name)[:RSS_ITEMS_PER_FEED]
                if rows:
                    per_feed.append(rows)
            except Exception:
                errors += 1
        # Round-robin so one verbose feed cannot fill the whole quota.
        out: list[dict] = []
        for index in range(RSS_ITEMS_PER_FEED):
            for rows in per_feed:
                if index < len(rows):
                    out.append(rows[index])
        self.last_status = "ok" if out else ("error" if errors else "idle")
        if errors and not out:
            raise NewsSourceError(f"all {len(self.urls)} RSS sources failed")
        return out


# ── hub ──────────────────────────────────────────────────────────────────────
class NewsHub:
    def __init__(
        self,
        collectors: list[Any],
        session: Any = None,
        maxlen: int = 200,
        summarize: Callable[[str], Summary] | None = None,
    ) -> None:
        self.collectors = collectors
        self._session = session
        self._summarize = summarize or summarize_text
        self.items: deque[NewsItem] = deque(maxlen=maxlen)
        self._summary_cache: dict[str, Summary] = {}
        self._lock = threading.Lock()
        self.gauge: float = 0.0
        self.per_ticker: dict[str, float] = {}
        self.sources_status: dict[str, str] = {}
        self.refreshed_at: float | None = None
        self.override_tickers: list[str] = []

    @classmethod
    def from_env(cls, settings: Settings, session: Any = None) -> "NewsHub":
        collectors: list[Any] = []
        if settings.lse_news_url:
            collectors.append(LSENewsCollector(settings.lse_news_url, settings.lse_api_key, session))
        if settings.news_rss:
            collectors.append(RSSNewsCollector(settings.news_rss, session))
        return cls(collectors, session=session)

    def _summarize_cached(self, url: str, text: str) -> Summary:
        key = url or text
        cached = self._summary_cache.get(key)
        if cached is not None:
            return cached
        summary = self._summarize(text)
        self._summary_cache[key] = summary
        if len(self._summary_cache) > 2000:
            self._summary_cache.clear()
            self._summary_cache[key] = summary
        return summary

    def refresh(self) -> dict:
        raw: list[dict] = []
        statuses: dict[str, str] = {}
        for collector in self.collectors:
            name = type(collector).__name__
            try:
                items = collector.fetch()[:MAX_ITEMS_PER_SOURCE]
                raw.extend(items)
                statuses[name] = getattr(collector, "last_status", "ok")
            except NewsSourceError as exc:
                statuses[name] = exc.status
            except Exception as exc:
                statuses[name] = f"error: {type(exc).__name__}"
        fresh: list[NewsItem] = []
        now = time.time()
        for row in raw:
            text = f"{row['title']}. {row.get('description') or ''}".strip()
            summary = self._summarize_cached(row["url"], text)
            fresh.append(
                NewsItem(
                    url=row.get("url") or "",
                    title=row["title"],
                    source=row.get("source") or "unknown",
                    published=row.get("published"),
                    summary=summary.summary,
                    sentiment=summary.sentiment_score,
                    tickers=summary.tickers,
                    engine=summary.engine,
                    fetched_ts=now,
                )
            )
        fresh.sort(key=lambda it: it.fetched_ts, reverse=True)
        with self._lock:
            known = {it.url for it in self.items}
            added: list[NewsItem] = []
            for it in fresh:
                if it.url and it.url not in known:
                    known.add(it.url)
                    added.append(it)
            for it in reversed(added):
                self.items.appendleft(it)
            if self.items:
                self.gauge = _clamp100(100.0 * (sum(it.sentiment for it in self.items) / len(self.items)))
            agg: dict[str, list[float]] = {}
            for it in self.items:
                for t in it.tickers:
                    agg.setdefault(t, []).append(it.sentiment)
            self.per_ticker = {t: _clamp100(100.0 * (sum(v) / len(v))) for t, v in agg.items()}
            self.sources_status = statuses
            self.refreshed_at = now
            return {"added": len(added), "total": len(self.items), "statuses": statuses}

    def context_for(self, *symbols: str, veto_threshold: float = -0.35) -> Optional[dict]:
        """Sentiment context for a decision agent. Returns None when no data."""
        with self._lock:
            if not self.items:
                return None
            for sym in symbols:
                if not sym:
                    continue
                upper = sym.upper()
                clean = upper.rpartition(":")[2]
                if clean.endswith(".P"):
                    clean = clean[:-2]
                base = re.sub(r"(USDT|USDC|USD|BUSD|FDUSD|TUSD)$", "", clean)
                for key in (upper, clean, base):
                    if key in self.per_ticker:
                        score = self.per_ticker[key] / 100.0
                        return {
                            "sentiment": score,
                            "veto": score <= veto_threshold,
                            "ticker": key,
                            "items": sum(1 for it in self.items if key in it.tickers),
                        }
            score = self.gauge / 100.0
            return {
                "sentiment": score,
                "veto": score <= veto_threshold,
                "ticker": None,
                "items": len(self.items),
            }

    def snapshot(self, limit: int = 100) -> dict:
        with self._lock:
            return {
                "items": [it.to_dict() for it in list(self.items)[:limit]],
                "gauge": self.gauge,
                "per_ticker": self.per_ticker,
                "sources_status": self.sources_status,
                "refreshed_at": self.refreshed_at,
                "override": {
                    "active": bool(self.override_tickers),
                    "tickers": list(self.override_tickers),
                },
            }


def _clamp100(x: float) -> float:
    return max(-100.0, min(100.0, x))
