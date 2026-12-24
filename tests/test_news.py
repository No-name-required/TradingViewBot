"""News collectors, parsers and hub aggregation (no network)."""
from __future__ import annotations

from backend.config import Settings
from backend.llm import Summary
from backend.news import NewsHub, NewsSourceError, parse_lse_json, parse_rss

RSS_XML = """<?xml version="1.0"?>
<rss version="2.0"><channel>
  <title>Example Business</title>
  <item>
    <title>Bitcoin surges to record high after ETF approval</title>
    <link>https://example.com/btc</link>
    <pubDate>Fri, 18 Dec 2026 10:00:00 GMT</pubDate>
    <description>Investors pile in.</description>
  </item>
  <item>
    <title>Exchange hacks wallet, users face losses</title>
    <link>https://example.com/hack</link>
    <pubDate>Fri, 18 Dec 2026 09:00:00 GMT</pubDate>
  </item>
</channel></rss>"""

LSE_JSON = {
    "items": [
        {"title": "FTSE rally stalls", "url": "https://lse/1", "publishedAt": "2026-12-18T08:00:00Z", "summary": "Index slides."},
        {"headline": "Oil tumbles on demand fears", "link": "https://lse/2"},
    ]
}


def test_parse_rss_extracts_items() -> None:
    items = parse_rss(RSS_XML, source_name="example")
    assert len(items) == 2
    assert items[0]["title"].startswith("Bitcoin surges")
    assert items[0]["url"] == "https://example.com/btc"
    assert items[0]["source"] == "example"
    assert items[0]["published"].startswith("Fri, 18 Dec 2026")
    assert items[1]["description"] == ""


def test_parse_lse_json_shapes() -> None:
    items = parse_lse_json(LSE_JSON, source_name="LSE")
    assert len(items) == 2
    assert items[0]["title"] == "FTSE rally stalls"
    assert items[1]["title"] == "Oil tumbles on demand fears"
    assert parse_lse_json([{"title": "bare list row"}], "LSE")[0]["title"] == "bare list row"
    try:
        parse_lse_json("not a list", "LSE")
        raise AssertionError("expected NewsSourceError")
    except NewsSourceError:
        pass


class FakeCollector:
    def __init__(self, rows: list[dict], status: str = "ok") -> None:
        self.rows = rows
        self.last_status = status

    def fetch(self) -> list[dict]:
        if self.status_error:
            raise NewsSourceError(self.status_error, status=self.last_status)
        return self.rows

    status_error: str | None = None


def test_hub_aggregates_gauge_and_tickers() -> None:
    rows = [
        {"title": "Bitcoin surges $BTC", "url": "u1", "source": "LSE", "published": None, "description": ""},
        {"title": "ETH crash fears grow $ETH", "url": "u2", "source": "LSE", "published": None, "description": ""},
    ]
    hub = NewsHub([FakeCollector(rows)], summarize=lambda t: Summary(0.8 if "surges" in t else -0.8, ["BTC"] if "surges" in t else ["ETH"], "s", "heuristic"))
    result = hub.refresh()
    assert result["added"] == 2
    snap = hub.snapshot()
    assert snap["gauge"] == 0.0  # +0.8 and -0.8 average out
    assert snap["per_ticker"]["BTC"] == 80.0
    assert snap["per_ticker"]["ETH"] == -80.0
    assert snap["sources_status"]["FakeCollector"] == "ok"


def test_hub_context_for_veto_and_global_fallback() -> None:
    rows = [{"title": "BTC hack scandal", "url": "u1", "source": "S", "published": None, "description": ""}]
    hub = NewsHub([FakeCollector(rows)], summarize=lambda t: Summary(-0.9, ["BTC"], "s", "heuristic"))
    hub.refresh()
    ctx = hub.context_for("BTCUSDT", "BINANCE:BTCUSDT", veto_threshold=-0.35)
    assert ctx is not None and ctx["veto"] is True and ctx["sentiment"] == -0.9
    empty = NewsHub([], summarize=lambda t: Summary(0, [], "", "heuristic"))
    assert empty.context_for("BTCUSDT") is None


class BadCollector(FakeCollector):
    def fetch(self) -> list[dict]:
        self.last_status = "unauthorized"
        raise NewsSourceError("LSE news API returned 401/403 - set TRENDRIDER_LSE_API_KEY", status="unauthorized")


def test_hub_records_source_errors_without_crashing() -> None:
    good = FakeCollector([{"title": "ok row", "url": "u9", "source": "rss", "published": None, "description": ""}])
    hub = NewsHub([BadCollector([]), good], summarize=lambda t: Summary(0.1, [], "s", "heuristic"))
    result = hub.refresh()
    assert result["statuses"]["BadCollector"] == "unauthorized"
    assert result["statuses"]["FakeCollector"] == "ok"
    assert result["added"] == 1


def test_from_env_respects_settings() -> None:
    settings = Settings(
        lse_news_url="https://api.londonstrategicedge.com/news",
        news_rss=("https://a.example/rss", " https://b.example/rss "),
    )
    hub = NewsHub.from_env(settings)
    assert [type(c).__name__ for c in hub.collectors] == ["LSENewsCollector", "RSSNewsCollector"]
    assert hub.collectors[1].urls == ["https://a.example/rss", "https://b.example/rss"]
    empty = NewsHub.from_env(Settings(lse_news_url="", news_rss=()))
    assert empty.collectors == []


class _FakeResp:
    def __init__(self, text: str) -> None:
        self.text = text

    def raise_for_status(self) -> None:
        pass


class _FakeRSSSession:
    def __init__(self, texts: dict[str, str]) -> None:
        self.texts = texts

    def get(self, url, headers=None, timeout=None):
        return _FakeResp(self.texts[url])


def _rss_with(prefix: str, count: int) -> str:
    items = "".join(
        f"<item><title>{prefix}{i}</title><link>https://x/{prefix}{i}</link></item>"
        for i in range(count)
    )
    return f"<rss><channel>{items}</channel></rss>"


def test_rss_collector_caps_and_interleaves_feeds() -> None:
    from backend.news import RSSNewsCollector

    session = _FakeRSSSession(
        {
            "https://a.example/rss": _rss_with("A", 15),
            "https://b.example/rss": _rss_with("B", 15),
        }
    )
    rows = RSSNewsCollector(
        ["https://a.example/rss", "https://b.example/rss"], session=session
    ).fetch()
    titles = [row["title"] for row in rows]
    assert len(rows) == 20
    assert titles[:4] == ["A0", "B0", "A1", "B1"]
    assert sum(1 for title in titles if title.startswith("A")) == 10
    assert rows[0]["source"] == "a.example"


def test_hub_refresh_deduplicates_urls_within_single_batch() -> None:
    rows = [
        {"title": "BTC surges $BTC", "url": "https://example.com/same", "source": "A", "published": None, "description": ""},
        {"title": "BTC surges $BTC", "url": "https://example.com/same", "source": "B", "published": None, "description": ""},
        {"title": "ETH slides $ETH", "url": "https://example.com/eth", "source": "A", "published": None, "description": ""},
    ]
    hub = NewsHub(
        [FakeCollector(rows)],
        summarize=lambda t: Summary(0.9 if "BTC" in t else -0.3, ["BTC"] if "BTC" in t else ["ETH"], "s", "heuristic"),
    )
    result = hub.refresh()
    assert result["added"] == 2
    assert result["total"] == 2
    snap = hub.snapshot()
    assert len(snap["items"]) == 2
    import pytest

    assert snap["gauge"] == pytest.approx(30.0)  # average of +90 and -30 (not double-counted +90)


def test_hub_context_for_perp_and_prefixed_symbols() -> None:
    rows = [{"title": "BTC hack scandal", "url": "u1", "source": "S", "published": None, "description": ""}]
    hub = NewsHub([FakeCollector(rows)], summarize=lambda t: Summary(-0.9, ["BTC"], "s", "heuristic"))
    hub.refresh()
    for candidate in ("BTCUSDT.P", "BINANCE:BTCUSDT", "BINANCE:BTCUSDT.P"):
        ctx = hub.context_for(candidate, veto_threshold=-0.35)
        assert ctx is not None and ctx["ticker"] == "BTC" and ctx["veto"] is True


def test_lse_collector_sets_error_status_on_bad_shape() -> None:
    from backend.news import LSENewsCollector

    class _BadShapeResp:
        status_code = 200

        def json(self):
            return "not a dict or list"

    class _BadShapeSession:
        def get(self, url, headers=None, timeout=None):
            return _BadShapeResp()

    collector = LSENewsCollector("https://api.example/news", "key", session=_BadShapeSession())
    try:
        collector.fetch()
        raise AssertionError("expected NewsSourceError")
    except NewsSourceError as exc:
        assert exc.status == "error"
    assert collector.last_status == "error"
