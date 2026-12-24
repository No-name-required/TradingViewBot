"""News summarization: LLM-backed with a deterministic heuristic fallback.

The LLM path speaks the OpenAI-compatible chat-completions API, so OpenAI,
OpenRouter, a local Ollama (``http://localhost:11434/v1``) or any proxy works
by changing ``TRENDRIDER_LLM_BASE_URL`` / ``TRENDRIDER_LLM_MODEL``.

Every item is summarized to ``Summary(sentiment_score, tickers, summary)``.
If the LLM is unconfigured, errors out, or returns garbage, the heuristic
lexicon scorer takes over and the item is labelled ``engine="heuristic"``.
"""
from __future__ import annotations

import json
import math
import os
import re
from dataclasses import dataclass, field
from typing import Any, Optional

BULLISH_WORDS = (
    "surge", "surges", "soar", "soars", "rally", "rallies", "gain", "gains", "jump",
    "jumps", "beat", "beats", "record", "records", "high", "upgrade", "upgrades",
    "bullish", "breakout", "growth", "profit", "profits", "rise", "rises", "climb",
    "climbs", "approval", "approve", "adopt", "adoption", "partnership", "buyback",
    "outperform", "rebound", "recover", "recovers", "optimism", "milestone",
)
BEARISH_WORDS = (
    "crash", "crashes", "plunge", "plunges", "fall", "falls", "drop", "drops",
    "slide", "slides", "sink", "sinks", "miss", "misses", "cut", "cuts", "downgrade",
    "downgrades", "bearish", "breakdown", "loss", "losses", "layoff", "layoffs",
    "ban", "bans", "lawsuit", "sue", "sues", "fraud", "investigation", "probe",
    "hack", "hacked", "exploit", "sanction", "sanctions", "default", "bankrupt",
    "delist", "delisting", "fear", "worries", "warning", "warns", "tumble", "tumbles",
)
CRYPTO_NAMES = {
    "bitcoin": "BTC", "ethereum": "ETH", "solana": "SOL", "ripple": "XRP",
    "dogecoin": "DOGE", "cardano": "ADA", "polkadot": "DOT", "chainlink": "LINK",
    "litecoin": "LTC", "binance coin": "BNB", "bnb": "BNB",
}
_TICKER_RE = re.compile(r"\$([A-Z]{1,5})\b")
_BARE_CRYPTO_RE = re.compile(r"\b(BTC|ETH|SOL|XRP|DOGE|ADA|DOT|LINK|LTC|BNB)\b")


@dataclass
class Summary:
    sentiment_score: float  # -1.0 (very bearish) .. +1.0 (very bullish)
    tickers: list[str] = field(default_factory=list)
    summary: str = ""
    engine: str = "heuristic"  # "llm" | "heuristic"


def _clamp(x: float, lo: float = -1.0, hi: float = 1.0) -> float:
    return max(lo, min(hi, x))


def heuristic_summarize(text: str) -> Summary:
    """Deterministic lexicon + ticker-extraction fallback (no network)."""
    low = (text or "").lower()
    score = 0
    for w in BULLISH_WORDS:
        if re.search(r"\b" + re.escape(w) + r"\b", low):
            score += 1
    for w in BEARISH_WORDS:
        if re.search(r"\b" + re.escape(w) + r"\b", low):
            score -= 1
    sentiment = _clamp(score / 3.0) if score else 0.0

    tickers: list[str] = []
    for t in _TICKER_RE.findall(text or ""):
        if t not in tickers:
            tickers.append(t)
    for m in _BARE_CRYPTO_RE.finditer(text or ""):
        if m.group(1) not in tickers:
            tickers.append(m.group(1))
    for name, sym in CRYPTO_NAMES.items():
        if re.search(r"\b" + re.escape(name) + r"\b", low) and sym not in tickers:
            tickers.append(sym)

    clean = re.sub(r"\s+", " ", (text or "").strip())
    first = clean.split(". ")[0]
    summary = (first if first else clean)[:180]
    return Summary(sentiment_score=sentiment, tickers=tickers, summary=summary, engine="heuristic")


class LLMOpenAISummarizer:
    """OpenAI-compatible summarizer with hard failure -> heuristic fallback."""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        model: str,
        timeout: float = 25.0,
        session: Any = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.timeout = timeout
        self._session = session
        self.degraded = False

    def _http_post(self, payload: dict) -> Any:
        if self._session is not None:
            return self._session.post(f"{self.base_url}/chat/completions", json=payload, timeout=self.timeout)
        import requests

        return requests.post(f"{self.base_url}/chat/completions", json=payload, timeout=self.timeout)

    def summarize(self, text: str) -> Summary:
        prompt = (
            "You are a markets news summarizer. Reply with STRICT JSON only, no prose:\n"
            '{"sentiment_score": <float -1..1>, "tickers": [<uppercase tickers, e.g. "BTC">], '
            '"summary": "<one sentence>"}\n'
            "sentiment_score: +1 extremely bullish, 0 neutral, -1 extremely bearish.\n"
            f"News item:\n{text[:1200]}"
        )
        payload = {
            "model": self.model,
            "temperature": 0,
            "messages": [
                {"role": "system", "content": "You output only strict JSON."},
                {"role": "user", "content": prompt},
            ],
        }
        headers = {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}
        try:
            session = self._session
            resp = (
                session.post(f"{self.base_url}/chat/completions", json=payload, headers=headers, timeout=self.timeout)
                if session is not None
                else __import__("requests").post(
                    f"{self.base_url}/chat/completions", json=payload, headers=headers, timeout=self.timeout
                )
            )
            resp.raise_for_status()
            content = resp.json()["choices"][0]["message"]["content"]
            data = self._parse_json(content)
            raw_score = float(data.get("sentiment_score", 0.0))
            if not math.isfinite(raw_score):
                raise ValueError("non-finite sentiment_score")
            score = _clamp(raw_score)
            tickers = [str(t).upper().strip() for t in (data.get("tickers") or []) if str(t).strip()][:8]
            summary = str(data.get("summary") or "").strip()[:300]
            return Summary(sentiment_score=score, tickers=tickers, summary=summary or heuristic_summarize(text).summary, engine="llm")
        except Exception:
            self.degraded = True
            return heuristic_summarize(text)

    @staticmethod
    def _parse_json(content: str) -> dict:
        content = content.strip()
        if content.startswith("```"):
            content = re.sub(r"^```[a-zA-Z]*\n?", "", content)
            content = re.sub(r"\n?```$", "", content.strip())
        start, end = content.find("{"), content.rfind("}")
        if start == -1 or end == -1:
            raise ValueError("no JSON object in model output")
        return json.loads(content[start : end + 1])


_summarizer_cache: Optional[Any] = None


def get_summarizer(session: Any = None) -> Any:
    global _summarizer_cache
    if _summarizer_cache is not None and session is None:
        return _summarizer_cache
    api_key = os.getenv("TRENDRIDER_LLM_API_KEY", "")
    base_url = os.getenv("TRENDRIDER_LLM_BASE_URL", "https://api.openai.com/v1")
    model = os.getenv("TRENDRIDER_LLM_MODEL", "gpt-4o-mini")
    if not api_key:
        summarizer: Any = None  # None -> heuristic only
    else:
        summarizer = LLMOpenAISummarizer(base_url, api_key, model, session=session)
    if session is None:
        _summarizer_cache = summarizer
    return summarizer


def summarize_text(text: str, session: Any = None) -> Summary:
    """Summarize one news item, using the LLM when configured, else heuristic."""
    summarizer = get_summarizer(session)
    if summarizer is None:
        return heuristic_summarize(text)
    return summarizer.summarize(text)
