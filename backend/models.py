"""Pydantic model for the JSON payload emitted by TrendRider_Strategy.pine."""
from __future__ import annotations

from datetime import datetime
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field


class WebhookPayload(BaseModel):
    """Validated order-fill webhook.

    Note: the shared secret field is named ``key`` in the JSON because that is
    what the Pine strategy emits. It is checked in app.py *before* this model
    is constructed.
    """

    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    key: str = Field(min_length=1)
    event: Literal["entry", "exit"]
    side: Literal["long", "short"]
    symbol: str = Field(min_length=1)
    ticker: str = Field(min_length=1)
    exchange: str = Field(min_length=1)
    price: float = Field(gt=0)
    qty: float = Field(gt=0)
    stop_loss: Optional[float] = Field(default=None, gt=0)
    take_profit: Optional[float] = Field(default=None, gt=0)
    strategy: str = "TrendRider"
    timeframe: str = Field(min_length=1)
    time: datetime
    bar: int
