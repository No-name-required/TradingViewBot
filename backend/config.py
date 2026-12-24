"""Environment-driven configuration for the TrendRider backend."""
from __future__ import annotations

import math
import os
from dataclasses import dataclass


def _load_dotenv(path: str | None = None) -> None:
    """Minimal .env loader: KEY=VALUE lines. Real environment variables win."""
    if path is None:
        path = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env"
        )
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, val = line.partition("=")
                key = key.strip()
                val = val.strip().strip('"').strip("'")
                if key and key not in os.environ:
                    os.environ[key] = val
    except OSError:
        pass


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_safety_bool(name: str, default: bool) -> bool:
    """Fail-closed parser for the trading-mode safety flags.

    Only the explicit lowercase values are honoured (surrounding whitespace is
    ignored); anything else falls back to the safe default:

      * default True  (dry_run, sandbox): only "false" turns it off.
      * default False (allow_live): only "true" turns it on.
    """
    raw = os.getenv(name)
    if raw is None:
        return default
    value = raw.strip()
    if default:
        return value != "false"
    return value == "true"


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer") from exc


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be a float") from exc
    if not math.isfinite(value):
        raise ValueError(f"{name} must be finite")
    return value


@dataclass(frozen=True)
class Settings:
    """Runtime settings.

    Safety defaults:
      * dry_run=True  -> no exchange calls at all
      * sandbox=True  -> CCXT sandbox/testnet, never real money
      * allow_live=False -> live trading needs an explicit opt-in flag *and*
        both dry_run and sandbox disabled.
    """

    webhook_key: str = "MY_SECRET_KEY"
    dry_run: bool = True
    sandbox: bool = True
    allow_live: bool = False
    api_key: str = ""
    api_secret: str = ""
    api_password: str = ""
    idempotency_ttl_seconds: int = 86_400
    idempotency_max_entries: int = 10_000
    log_level: str = "INFO"

    # ── news / sentiment layer ──
    lse_api_key: str = ""
    lse_news_url: str = ""
    news_rss: tuple[str, ...] = ()
    news_refresh_seconds: int = 300
    llm_base_url: str = "https://api.openai.com/v1"
    llm_api_key: str = ""
    llm_model: str = "gpt-4o-mini"
    sentiment_veto: float = -0.35
    sentiment_confirm: float = 0.30
    news_gate: bool = True
    equity_poll_seconds: int = 20

    @classmethod
    def from_env(cls) -> "Settings":
        _load_dotenv()
        return cls(
            webhook_key=os.getenv("TRENDRIDER_WEBHOOK_KEY", "MY_SECRET_KEY"),
            dry_run=_env_safety_bool("TRENDRIDER_DRY_RUN", True),
            sandbox=_env_safety_bool("TRENDRIDER_SANDBOX", True),
            allow_live=_env_safety_bool("TRENDRIDER_ALLOW_LIVE", False),
            api_key=os.getenv("TRENDRIDER_API_KEY", ""),
            api_secret=os.getenv("TRENDRIDER_API_SECRET", ""),
            api_password=os.getenv("TRENDRIDER_API_PASSWORD", ""),
            idempotency_ttl_seconds=_env_int("TRENDRIDER_IDEMPOTENCY_TTL", 86_400),
            idempotency_max_entries=_env_int("TRENDRIDER_IDEMPOTENCY_MAX", 10_000),
            log_level=os.getenv("TRENDRIDER_LOG_LEVEL", "INFO"),
            lse_api_key=os.getenv("TRENDRIDER_LSE_API_KEY", ""),
            lse_news_url=os.getenv(
                "TRENDRIDER_LSE_NEWS_URL", "https://api.londonstrategicedge.com/news"
            ),
            news_rss=tuple(
                part.strip()
                for part in os.getenv("TRENDRIDER_NEWS_RSS", "").split(",")
                if part.strip()
            ),
            news_refresh_seconds=_env_int("TRENDRIDER_NEWS_REFRESH", 300),
            llm_base_url=os.getenv("TRENDRIDER_LLM_BASE_URL", "https://api.openai.com/v1"),
            llm_api_key=os.getenv("TRENDRIDER_LLM_API_KEY", ""),
            llm_model=os.getenv("TRENDRIDER_LLM_MODEL", "gpt-4o-mini"),
            sentiment_veto=_env_float("TRENDRIDER_SENTIMENT_VETO", -0.35),
            sentiment_confirm=_env_float("TRENDRIDER_SENTIMENT_CONFIRM", 0.30),
            news_gate=_env_bool("TRENDRIDER_NEWS_GATE", True),
            equity_poll_seconds=_env_int("TRENDRIDER_EQUITY_POLL", 20),
        )
