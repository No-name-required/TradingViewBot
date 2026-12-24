"""Decision agent: vets or overrides chart-based signals with news sentiment.

Rules (all thresholds configurable via env):
  * ``exit`` events always execute - risk management outranks sentiment.
  * entries are BLOCKED when the sentiment for that ticker (or the global
    gauge when the ticker is unknown) is at/below ``sentiment_veto``.
  * entries are CONFIRMED when sentiment is at/above ``sentiment_confirm``.
  * everything else passes with a neutral note.
The gate itself can be disabled with ``TRENDRIDER_NEWS_GATE=false``.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional


@dataclass
class Decision:
    action: str  # "allow" | "block"
    reasons: list[str] = field(default_factory=list)
    sentiment: Optional[float] = None
    veto: bool = False
    confirmed: bool = False

    def to_dict(self) -> dict:
        return {
            "action": self.action,
            "reasons": self.reasons,
            "sentiment": self.sentiment,
            "veto": self.veto,
            "confirmed": self.confirmed,
        }


class DecisionAgent:
    def __init__(
        self,
        veto: float = -0.35,
        confirm: float = 0.30,
        gate: bool = True,
    ) -> None:
        self.veto = veto
        self.confirm = confirm
        self.gate = gate

    def decide(self, event: str, side: str, symbol: str, ctx: Optional[dict]) -> Decision:
        if event != "entry":
            return Decision("allow", ["non-entry event: executes regardless of sentiment"], None, False, False)
        if not self.gate:
            return Decision("allow", ["news gate disabled (TRENDRIDER_NEWS_GATE)"], None, False, False)
        if not ctx or ctx.get("sentiment") is None:
            return Decision("allow", ["no news sentiment available - chart signal passes"], None, False, False)

        score = float(ctx["sentiment"])
        label = ctx.get("ticker") or symbol or "?"
        if score <= self.veto:
            return Decision(
                "block",
                [
                    f"news sentiment for {label} is {score:+.2f} (veto <= {self.veto:+.2f})",
                    "NEWS OVERRIDE: no-trade rule triggered",
                ],
                score,
                True,
                False,
            )
        if score >= self.confirm:
            return Decision("allow", [f"news sentiment for {label} is {score:+.2f} - confirms chart signal"], score, False, True)
        return Decision("allow", [f"news sentiment for {label} is {score:+.2f} - neutral, chart signal passes"], score, False, False)
