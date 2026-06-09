"""
config.py — all of TradeSentinel's settings in one place.

Secrets (API keys) are read from a `.env` file so they never live in code.
Trading parameters have sensible defaults and can be changed in the Settings
tab while the app is running.
"""

from __future__ import annotations

import os
from pathlib import Path

try:
    from dotenv import load_dotenv
except ImportError:  # dotenv missing -> still run, just no .env auto-loading
    def load_dotenv(*_args, **_kwargs):
        return False

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")


def _as_bool(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "y", "on"}


def _as_list(value: str | None, default: list[str]) -> list[str]:
    if not value:
        return list(default)
    return [item.strip().upper() for item in value.split(",") if item.strip()]


class Config:
    """App-wide configuration (class attributes — read as Config.RVOL_MIN etc.)."""

    # ── Paths ────────────────────────────────────────────────────────
    BASE_DIR: Path = BASE_DIR
    LOGS_DIR: Path = BASE_DIR / "logs"
    DB_PATH: Path = BASE_DIR / "journal.db"

    # ── Alpaca account (from .env) ───────────────────────────────────
    ALPACA_API_KEY: str | None = os.getenv("ALPACA_API_KEY")
    ALPACA_SECRET_KEY: str | None = os.getenv("ALPACA_SECRET_KEY")
    ALPACA_PAPER: bool = _as_bool(os.getenv("ALPACA_PAPER"), default=True)

    # ── Optional providers (from .env) ───────────────────────────────
    TELEGRAM_TOKEN: str | None = os.getenv("TELEGRAM_TOKEN")
    TELEGRAM_CHAT_ID: str | None = os.getenv("TELEGRAM_CHAT_ID")
    QUIVER_API_KEY: str | None = os.getenv("QUIVER_API_KEY")
    FINNHUB_API_KEY: str | None = os.getenv("FINNHUB_API_KEY")
    UNUSUAL_WHALES_API_KEY: str | None = os.getenv("UNUSUAL_WHALES_API_KEY")

    # ── Risk management ──────────────────────────────────────────────
    RISK_PER_TRADE: float = 0.01      # risk 1% of the account per trade
    ACCOUNT_SIZE: float = 50_000.0    # auto-synced with Alpaca on connect
    MAX_DAILY_LOSS_PCT: float = 0.05  # stop trading after a 5% down day
    MAX_OPEN_POSITIONS: int = 5

    # ── ORB strategy (matches your Pine Script inputs) ───────────────
    ORB_TIMEZONE: str = "America/New_York"
    ORB_DURATION_MINS: int = 5
    BAR_TIMEFRAME_MINS: int = 5
    RVOL_MIN: float = 1.5
    RVOL_LOOKBACK_DAYS: int = 20
    REQUIRE_VWAP_ALIGNMENT: bool = True
    REQUIRE_VOLUME_CONFIRMATION: bool = True
    MIN_RR: float = 1.5
    TP1_RANGE_MULT: float = 1.0
    TP1_CLOSE_PCT: float = 50.0
    TRAIL_WITH_EMA: bool = True
    TRAIL_EMA_PERIOD: int = 9
    SESSION_OPEN_MIN: int = 9 * 60 + 30   # 09:30 ET
    SESSION_CUTOFF_MIN: int = 12 * 60     # 12:00 ET hard exit

    # ── App behaviour ────────────────────────────────────────────────
    AUTO_REFRESH_SECONDS: int = 60
    # Your local timezone, used for the sidebar Market Clock display.
    USER_TIMEZONE: str = os.getenv("USER_TIMEZONE", "Australia/Brisbane")
    WATCHLIST: list[str] = _as_list(
        os.getenv("WATCHLIST"),
        default=["AAPL", "NVDA", "TSLA", "AMD", "MSFT", "META", "AMZN", "GOOGL", "SPY", "QQQ"],
    )

    # ── Branding ─────────────────────────────────────────────────────
    APP_NAME: str = "TradeSentinel"
    APP_VERSION: str = "1.0.0"

    # ── Helpers ──────────────────────────────────────────────────────
    @classmethod
    def alpaca_configured(cls) -> bool:
        return bool(cls.ALPACA_API_KEY and cls.ALPACA_SECRET_KEY
                    and "paste_your" not in (cls.ALPACA_API_KEY or ""))

    @classmethod
    def telegram_configured(cls) -> bool:
        return bool(cls.TELEGRAM_TOKEN and cls.TELEGRAM_CHAT_ID)

    @classmethod
    def ensure_dirs(cls) -> None:
        cls.LOGS_DIR.mkdir(parents=True, exist_ok=True)


Config.ensure_dirs()
