"""Decision agent: sentiment vet/override rules."""
from __future__ import annotations

from backend.decision import DecisionAgent


def test_exit_always_allowed() -> None:
    agent = DecisionAgent(veto=-0.35, confirm=0.3)
    d = agent.decide("exit", "long", "BTCUSDT", {"sentiment": -0.9, "veto": True, "ticker": "BTC", "items": 3})
    assert d.action == "allow" and d.veto is False


def test_gate_disabled_passes_everything() -> None:
    agent = DecisionAgent(veto=-0.35, gate=False)
    d = agent.decide("entry", "long", "BTCUSDT", {"sentiment": -0.9, "veto": True, "ticker": "BTC", "items": 3})
    assert d.action == "allow"


def test_no_context_passes() -> None:
    agent = DecisionAgent()
    d = agent.decide("entry", "long", "BTCUSDT", None)
    assert d.action == "allow" and d.sentiment is None


def test_bearish_sentiment_blocks_entry() -> None:
    agent = DecisionAgent(veto=-0.35, confirm=0.3)
    d = agent.decide("entry", "long", "BTCUSDT", {"sentiment": -0.5, "veto": True, "ticker": "BTC", "items": 2})
    assert d.action == "block" and d.veto is True
    assert any("NEWS OVERRIDE" in r for r in d.reasons)


def test_bullish_sentiment_confirms() -> None:
    agent = DecisionAgent(veto=-0.35, confirm=0.3)
    d = agent.decide("entry", "long", "BTCUSDT", {"sentiment": 0.6, "veto": False, "ticker": "BTC", "items": 2})
    assert d.action == "allow" and d.confirmed is True


def test_neutral_sentiment_passes_silently() -> None:
    agent = DecisionAgent(veto=-0.35, confirm=0.3)
    d = agent.decide("entry", "long", "BTCUSDT", {"sentiment": 0.0, "veto": False, "ticker": "BTC", "items": 2})
    assert d.action == "allow" and d.confirmed is False and d.veto is False
