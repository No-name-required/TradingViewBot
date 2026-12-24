"""Summarizer tests: heuristic lexicon + LLM adapter with a fake HTTP session."""
from __future__ import annotations

import json

from backend.llm import LLMOpenAISummarizer, heuristic_summarize, summarize_text


def test_heuristic_bullish_and_bearish() -> None:
    bull = heuristic_summarize("Bitcoin ETF approval triggers a rally to record highs")
    bear = heuristic_summarize("Exchange crash: users face losses after hack and lawsuit")
    assert bull.sentiment_score > 0.3
    assert bear.sentiment_score < -0.3
    assert 0.0 == heuristic_summarize("Quarterly maintenance scheduled").sentiment_score


def test_heuristic_ticker_extraction() -> None:
    s = heuristic_summarize("$BTC and $AAPL rally; bitcoin and ethereum follow")
    assert "BTC" in s.tickers and "AAPL" in s.tickers and "ETH" in s.tickers
    assert s.engine == "heuristic"
    assert s.summary  # always has a one-line summary


class FakeResponse:
    def __init__(self, payload: dict) -> None:
        self._payload = payload

    def raise_for_status(self) -> None:
        pass

    def json(self) -> dict:
        return self._payload


class FakeSession:
    def __init__(self, content: str) -> None:
        self.content = content
        self.calls = 0

    def post(self, url, json=None, headers=None, timeout=None):
        self.calls += 1
        return FakeResponse({"choices": [{"message": {"content": self.content}}]})


def test_llm_adapter_parses_strict_json() -> None:
    session = FakeSession('{"sentiment_score": 0.7, "tickers": ["btc", "eth"], "summary": "Risk-on crypto rally."}')
    summarizer = LLMOpenAISummarizer("https://x/v1", "key", "model", session=session)
    out = summarizer.summarize("Bitcoin and ethereum jump")
    assert out.engine == "llm"
    assert out.sentiment_score == 0.7
    assert out.tickers == ["BTC", "ETH"]
    assert session.calls == 1


def test_llm_adapter_strips_code_fences_and_clamps() -> None:
    session = FakeSession('```json\n{"sentiment_score": 5, "tickers": [], "summary": "x"}\n```')
    out = LLMOpenAISummarizer("https://x/v1", "key", "model", session=session).summarize("anything")
    assert out.sentiment_score == 1.0


def test_llm_adapter_falls_back_to_heuristic_on_garbage() -> None:
    session = FakeSession("I cannot help with that.")
    summarizer = LLMOpenAISummarizer("https://x/v1", "key", "model", session=session)
    out = summarizer.summarize("Bitcoin rally continues")
    assert out.engine == "heuristic"
    assert summarizer.degraded is True


def test_summarize_text_without_llm_key_is_heuristic(monkeypatch) -> None:
    monkeypatch.delenv("TRENDRIDER_LLM_API_KEY", raising=False)
    import backend.llm as llm

    llm._summarizer_cache = None
    out = summarize_text("ETH plunges on delisting fears")
    assert out.engine == "heuristic" and out.sentiment_score < 0


def test_llm_adapter_falls_back_on_non_finite_sentiment() -> None:
    for raw in ('{"sentiment_score": NaN, "tickers": [], "summary": "x"}', '{"sentiment_score": Infinity, "tickers": [], "summary": "x"}'):
        summarizer = LLMOpenAISummarizer("https://x/v1", "key", "model", session=FakeSession(raw))
        out = summarizer.summarize("Quarterly maintenance scheduled")
        assert out.engine == "heuristic"
        assert out.sentiment_score == 0.0
        assert summarizer.degraded is True


def test_heuristic_crypto_name_uses_word_boundaries() -> None:
    s = heuristic_summarize("Debt woes cripple legacy retailer as ripples spread")
    assert "XRP" not in s.tickers
