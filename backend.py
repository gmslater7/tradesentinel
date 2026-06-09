"""
backend.py — TradeSentinel's "engine room".

Everything that isn't the UI or the raw strategy lives here:
  • logging + tiny formatting helpers
  • Database        (SQLite: trades, journal, settings)
  • RiskManager     (pre-trade safety checks + kill switch)
  • AlpacaBroker    (connect, account, positions, bracket orders, close)
  • MarketData      (5-min bars from Alpaca)
  • ORBProcessor    (scan the whole watchlist in parallel)
  • Intel           (Congress + whale flow + signal fusion) — all optional
  • Notifier        (desktop + Telegram alerts) — all optional
  • Learner         (journal-based suggestions)

Heavy/optional libraries are imported lazily and guarded, so the app keeps
running even on a minimal install.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from typing import Any, Optional
from zoneinfo import ZoneInfo

import pandas as pd

from config import Config
from orb import ORBParams, ORBSignal, ORBStrategy

NY_TZ = ZoneInfo("America/New_York")


# ═════════════════════════════════════════════════════════════════════
# Logging
# ═════════════════════════════════════════════════════════════════════
def _make_logger() -> logging.Logger:
    Config.ensure_dirs()
    logger = logging.getLogger("tradesentinel")
    if logger.handlers:
        return logger
    logger.setLevel(logging.DEBUG)
    fmt = logging.Formatter("%(asctime)s | %(levelname)-7s | %(message)s", "%H:%M:%S")

    console = logging.StreamHandler()
    console.setLevel(logging.INFO)
    console.setFormatter(fmt)
    logger.addHandler(console)

    try:
        fileh = logging.FileHandler(Config.LOGS_DIR / "tradesentinel.log", encoding="utf-8")
        fileh.setLevel(logging.DEBUG)
        fileh.setFormatter(fmt)
        logger.addHandler(fileh)
    except OSError:
        pass
    return logger


log = _make_logger()


# ═════════════════════════════════════════════════════════════════════
# Formatting / time helpers
# ═════════════════════════════════════════════════════════════════════
def fmt_money(value: float | None, decimals: int = 2) -> str:
    if value is None:
        return "—"
    sign = "-" if value < 0 else ""
    return f"{sign}${abs(value):,.{decimals}f}"


def fmt_price(value: float | None, decimals: int = 2) -> str:
    return "—" if value is None else f"{value:,.{decimals}f}"


def now_ny() -> datetime:
    return datetime.now(NY_TZ)


def is_market_open(dt: datetime | None = None) -> bool:
    dt = dt or now_ny()
    if dt.weekday() >= 5:
        return False
    return time(9, 30) <= dt.time() <= time(16, 0)


def market_clock_info() -> dict:
    """
    Build a small dict for the sidebar Market Clock, converting US market
    times into the user's local timezone (Config.USER_TIMEZONE).
    """
    try:
        user_tz = ZoneInfo(getattr(Config, "USER_TIMEZONE", "Australia/Brisbane"))
    except Exception:
        user_tz = ZoneInfo("Australia/Brisbane")

    ny = now_ny()
    local = ny.astimezone(user_tz)

    def to_local(h, m):
        return ny.replace(hour=h, minute=m, second=0, microsecond=0).astimezone(user_tz)

    def fmt(dt):
        return dt.strftime("%I:%M %p").lstrip("0")

    weekday = ny.weekday() < 5
    t = ny.time()
    session = "OPEN" if (weekday and time(9, 30) <= t < time(16, 0)) else "CLOSED"
    orb_live = weekday and time(9, 35) <= t < time(12, 0)

    if orb_live:
        orb_status = "LIVE NOW"
    else:
        nxt = ny.replace(hour=9, minute=35, second=0, microsecond=0)
        if t >= time(9, 35):
            nxt = nxt + timedelta(days=1)
        while nxt.weekday() >= 5:
            nxt = nxt + timedelta(days=1)
        delta = nxt - ny
        hrs = int(delta.total_seconds() // 3600)
        mins = int((delta.total_seconds() % 3600) // 60)
        orb_status = f"opens in {hrs}h {mins}m"

    return {
        "local_time": local.strftime("%I:%M:%S %p").lstrip("0"),
        "local_day": local.strftime("%a"),
        "local_zone": str(user_tz).split("/")[-1].replace("_", " "),
        "ny_time": ny.strftime("%I:%M %p").lstrip("0"),
        "session": session,
        "orb_window": f"{fmt(to_local(9, 35))} – {fmt(to_local(12, 0))}",
        "orb_status": orb_status,
        "mkt_window": f"{fmt(to_local(9, 30))} – {fmt(to_local(16, 0))}",
    }


# ═════════════════════════════════════════════════════════════════════
# Database (SQLite)
# ═════════════════════════════════════════════════════════════════════
_SCHEMA = """
CREATE TABLE IF NOT EXISTS trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    symbol TEXT NOT NULL, side TEXT NOT NULL, qty INTEGER NOT NULL,
    entry_price REAL, stop_price REAL, tp1_price REAL, exit_price REAL,
    rr REAL, confidence REAL, status TEXT NOT NULL DEFAULT 'open',
    pnl REAL, broker_order_id TEXT, is_paper INTEGER NOT NULL DEFAULT 1,
    reason TEXT, opened_at TEXT NOT NULL, closed_at TEXT
);
CREATE TABLE IF NOT EXISTS journal_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    trade_id INTEGER, symbol TEXT, outcome TEXT, mistake_category TEXT,
    rvol REAL, followed_plan INTEGER, notes TEXT, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY, value TEXT, updated_at TEXT NOT NULL
);
"""


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Database:
    def __init__(self, db_path=None) -> None:
        self.db_path = db_path or Config.DB_PATH
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False, timeout=30.0)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(_SCHEMA)
        self._conn.commit()
        log.info("Database ready at %s", self.db_path)

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _exec(self, sql: str, params=()) -> sqlite3.Cursor:
        with self._lock:
            cur = self._conn.execute(sql, tuple(params))
            self._conn.commit()
            return cur

    def _query(self, sql: str, params=()) -> list[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(sql, tuple(params)).fetchall()

    # trades
    def insert_trade(self, t: dict) -> int:
        cur = self._exec(
            """INSERT INTO trades (symbol, side, qty, entry_price, stop_price, tp1_price,
                                   rr, confidence, status, broker_order_id, is_paper, reason, opened_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (t["symbol"], t["side"], int(t["qty"]), t.get("entry_price"), t.get("stop_price"),
             t.get("tp1_price"), t.get("rr"), t.get("confidence"), t.get("status", "open"),
             t.get("broker_order_id"), 1 if t.get("is_paper", True) else 0,
             t.get("reason"), _utc_now()),
        )
        return int(cur.lastrowid)

    def get_trades(self, limit: int = 200) -> list[sqlite3.Row]:
        return self._query("SELECT * FROM trades ORDER BY opened_at DESC LIMIT ?", (limit,))

    def daily_realized_pnl(self) -> float:
        today = datetime.now(timezone.utc).date().isoformat()
        rows = self._query(
            "SELECT COALESCE(SUM(pnl),0) AS total FROM trades "
            "WHERE status='closed' AND substr(closed_at,1,10)=?", (today,))
        return float(rows[0]["total"]) if rows else 0.0

    # journal
    def add_journal_entry(self, e: dict) -> int:
        cur = self._exec(
            """INSERT INTO journal_entries (trade_id, symbol, outcome, mistake_category,
                                            rvol, followed_plan, notes, created_at)
               VALUES (?,?,?,?,?,?,?,?)""",
            (e.get("trade_id"), e.get("symbol"), e.get("outcome"), e.get("mistake_category"),
             e.get("rvol"), 1 if e.get("followed_plan") else 0, e.get("notes"), _utc_now()),
        )
        return int(cur.lastrowid)

    def get_journal_entries(self, limit: int = 500) -> list[sqlite3.Row]:
        return self._query("SELECT * FROM journal_entries ORDER BY created_at DESC LIMIT ?", (limit,))

    # settings
    def set_setting(self, key: str, value: Any) -> None:
        self._exec(
            """INSERT INTO settings(key, value, updated_at) VALUES(?,?,?)
               ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at""",
            (key, json.dumps(value), _utc_now()))

    def get_setting(self, key: str, default: Any = None) -> Any:
        rows = self._query("SELECT value FROM settings WHERE key=?", (key,))
        if not rows:
            return default
        try:
            return json.loads(rows[0]["value"])
        except (json.JSONDecodeError, TypeError):
            return default


# ═════════════════════════════════════════════════════════════════════
# Risk manager
# ═════════════════════════════════════════════════════════════════════
@dataclass
class RiskDecision:
    approved: bool
    reason: str
    risk_dollars: float = 0.0
    risk_pct: float = 0.0


class RiskManager:
    def __init__(self, db: Database | None = None) -> None:
        self.db = db
        self.trading_halted = False
        self.halt_reason = ""

    def halt(self, reason: str) -> None:
        self.trading_halted = True
        self.halt_reason = reason
        log.warning("TRADING HALTED: %s", reason)

    def resume(self) -> None:
        self.trading_halted = False
        self.halt_reason = ""

    def _check_daily_loss(self, equity: float) -> tuple[bool, str]:
        if self.db is None or equity <= 0:
            return True, ""
        realized = self.db.daily_realized_pnl()
        limit = -abs(equity * Config.MAX_DAILY_LOSS_PCT)
        if realized <= limit:
            self.halt(f"Daily loss limit hit ({fmt_money(realized)})")
            return False, self.halt_reason
        return True, ""

    def validate_order(self, *, side: str, qty: int, entry: float, stop: float,
                       equity: float, open_positions: int) -> RiskDecision:
        if self.trading_halted:
            return RiskDecision(False, f"Trading halted: {self.halt_reason}")
        if qty <= 0:
            return RiskDecision(False, "Quantity must be > 0")
        if entry <= 0 or stop <= 0:
            return RiskDecision(False, "Entry/stop must be positive")
        if side == "long" and stop >= entry:
            return RiskDecision(False, "Long stop must be below entry")
        if side == "short" and stop <= entry:
            return RiskDecision(False, "Short stop must be above entry")
        if open_positions >= Config.MAX_OPEN_POSITIONS:
            return RiskDecision(False, f"Max open positions reached ({Config.MAX_OPEN_POSITIONS})")
        ok, reason = self._check_daily_loss(equity)
        if not ok:
            return RiskDecision(False, reason)
        risk_dollars = abs(entry - stop) * qty
        risk_pct = (risk_dollars / equity * 100.0) if equity > 0 else 0.0
        if risk_pct > Config.RISK_PER_TRADE * 100.0 + 0.25:
            return RiskDecision(False, f"Risk {risk_pct:.2f}% exceeds cap", risk_dollars, risk_pct)
        return RiskDecision(True, "Approved", risk_dollars, risk_pct)


# ═════════════════════════════════════════════════════════════════════
# Alpaca broker
# ═════════════════════════════════════════════════════════════════════
@dataclass
class AccountSnapshot:
    equity: float
    cash: float
    buying_power: float
    status: str
    is_paper: bool


@dataclass
class OrderResult:
    accepted: bool
    message: str
    order_id: Optional[str] = None


class AlpacaBroker:
    def __init__(self, risk: RiskManager | None = None) -> None:
        self.risk = risk or RiskManager()
        self._client = None
        self._connected = False

    def connect(self) -> bool:
        if not Config.alpaca_configured():
            log.warning("Alpaca keys not set — running in offline preview mode.")
            return False
        try:
            from alpaca.trading.client import TradingClient
            self._client = TradingClient(Config.ALPACA_API_KEY, Config.ALPACA_SECRET_KEY,
                                         paper=Config.ALPACA_PAPER)
            acct = self._client.get_account()
            self._connected = True
            log.info("Connected to Alpaca [%s] equity=%s",
                     "PAPER" if Config.ALPACA_PAPER else "LIVE", acct.equity)
            return True
        except Exception as exc:
            log.error("Alpaca connection failed: %s", exc)
            self._connected = False
            return False

    def _ensure(self) -> bool:
        return True if (self._connected and self._client) else self.connect()

    def get_account(self) -> Optional[AccountSnapshot]:
        if not self._ensure():
            return None
        try:
            a = self._client.get_account()
            return AccountSnapshot(float(a.equity), float(a.cash), float(a.buying_power),
                                   str(a.status), Config.ALPACA_PAPER)
        except Exception as exc:
            log.error("get_account failed: %s", exc)
            return None

    def get_positions(self) -> list[dict]:
        if not self._ensure():
            return []
        try:
            return [{
                "symbol": p.symbol, "qty": float(p.qty),
                "side": "long" if float(p.qty) >= 0 else "short",
                "avg_entry": float(p.avg_entry_price), "market_value": float(p.market_value),
                "unrealized_pl": float(p.unrealized_pl),
                "unrealized_plpc": float(p.unrealized_plpc) * 100.0,
            } for p in self._client.get_all_positions()]
        except Exception as exc:
            log.error("get_positions failed: %s", exc)
            return []

    def submit_bracket_order(self, *, symbol: str, side: str, qty: int,
                             entry: float, stop: float, take_profit: float) -> OrderResult:
        if not self._ensure():
            return OrderResult(False, "Not connected to Alpaca")
        acct = self.get_account()
        equity = acct.equity if acct else Config.ACCOUNT_SIZE
        decision = self.risk.validate_order(
            side=side, qty=qty, entry=entry, stop=stop,
            equity=equity, open_positions=len(self.get_positions()))
        if not decision.approved:
            return OrderResult(False, decision.reason)
        try:
            from alpaca.trading.enums import OrderClass, OrderSide, TimeInForce
            from alpaca.trading.requests import (MarketOrderRequest, StopLossRequest,
                                                 TakeProfitRequest)
            req = MarketOrderRequest(
                symbol=symbol, qty=qty,
                side=OrderSide.BUY if side == "long" else OrderSide.SELL,
                time_in_force=TimeInForce.DAY, order_class=OrderClass.BRACKET,
                take_profit=TakeProfitRequest(limit_price=round(take_profit, 2)),
                stop_loss=StopLossRequest(stop_price=round(stop, 2)))
            order = self._client.submit_order(req)
            log.info("Order submitted: %s %s x%s", side, symbol, qty)
            return OrderResult(True, "Order submitted", str(order.id))
        except Exception as exc:
            log.error("submit_order failed for %s: %s", symbol, exc)
            return OrderResult(False, f"Broker error: {exc}")

    def close_position(self, symbol: str) -> bool:
        if not self._ensure():
            return False
        try:
            self._client.close_position(symbol)
            return True
        except Exception as exc:
            log.error("close_position failed: %s", exc)
            return False

    def close_all(self) -> bool:
        if not self._ensure():
            return False
        try:
            self._client.close_all_positions(cancel_orders=True)
            self.risk.halt("Manual emergency close-all")
            return True
        except Exception as exc:
            log.error("close_all failed: %s", exc)
            return False


# ═════════════════════════════════════════════════════════════════════
# Market data
# ═════════════════════════════════════════════════════════════════════
class MarketData:
    def __init__(self) -> None:
        self._client = None

    def _get_client(self):
        if self._client is not None:
            return self._client
        if not Config.alpaca_configured():
            return None
        try:
            from alpaca.data.historical import StockHistoricalDataClient
            self._client = StockHistoricalDataClient(Config.ALPACA_API_KEY, Config.ALPACA_SECRET_KEY)
        except Exception as exc:
            log.error("Market data client init failed: %s", exc)
            self._client = None
        return self._client

    def get_intraday_bars(self, symbol: str, days_back: int = 25) -> pd.DataFrame:
        client = self._get_client()
        if client is None:
            return _empty_ohlcv()
        try:
            from alpaca.data.requests import StockBarsRequest
            from alpaca.data.timeframe import TimeFrame, TimeFrameUnit
            req = StockBarsRequest(
                symbol_or_symbols=symbol,
                timeframe=TimeFrame(Config.BAR_TIMEFRAME_MINS, TimeFrameUnit.Minute),
                start=datetime.now(timezone.utc) - timedelta(days=days_back), feed="iex")
            df = client.get_stock_bars(req).df
            if df is None or df.empty:
                return _empty_ohlcv()
            if isinstance(df.index, pd.MultiIndex):
                df = df.xs(symbol, level="symbol")
            df = df[["open", "high", "low", "close", "volume"]].copy()
            df.index = pd.to_datetime(df.index, utc=True)
            return df.sort_index()
        except Exception as exc:
            log.error("get_intraday_bars failed for %s: %s", symbol, exc)
            return _empty_ohlcv()

    def get_top_movers(self, limit: int = 10) -> list[dict]:
        """
        Return today's most-active US stocks (the names actually 'in play').
        Uses Alpaca's free screener endpoint. Each item:
            {symbol, price, change_pct, volume}
        Returns [] if unavailable (no keys / market closed / network).
        """
        if not Config.alpaca_configured():
            return []
        # Most-active by volume (great proxy for high-RVOL "stocks in play").
        payload = _http_get(
            "https://data.alpaca.markets/v1beta1/screener/stocks/most-actives",
            params={"by": "volume", "top": max(1, min(limit, 25))},
            headers={"APCA-API-KEY-ID": Config.ALPACA_API_KEY,
                     "APCA-API-SECRET-KEY": Config.ALPACA_SECRET_KEY})
        movers = []
        for r in (payload or {}).get("most_actives", []):
            sym = (r.get("symbol") or "").upper()
            if sym:
                movers.append({"symbol": sym, "volume": _to_float(r.get("volume")),
                               "trade_count": _to_float(r.get("trade_count"))})

        # Enrich with price + % change from the daily bar (best-effort).
        if movers:
            self._enrich_movers(movers)
        log.info("Top movers fetched: %d", len(movers))
        return movers[:limit]

    def _enrich_movers(self, movers: list[dict]) -> None:
        client = self._get_client()
        if client is None:
            return
        try:
            from alpaca.data.requests import StockBarsRequest
            from alpaca.data.timeframe import TimeFrame, TimeFrameUnit
            syms = [m["symbol"] for m in movers]
            req = StockBarsRequest(
                symbol_or_symbols=syms,
                timeframe=TimeFrame(1, TimeFrameUnit.Day),
                start=datetime.now(timezone.utc) - timedelta(days=5), feed="iex")
            df = client.get_stock_bars(req).df
            if df is None or df.empty:
                return
            for m in movers:
                try:
                    sub = df.xs(m["symbol"], level="symbol") if isinstance(df.index, pd.MultiIndex) else df
                    last = float(sub["close"].iloc[-1])
                    prev = float(sub["close"].iloc[-2]) if len(sub) > 1 else last
                    m["price"] = round(last, 2)
                    m["change_pct"] = round((last - prev) / prev * 100.0, 2) if prev else 0.0
                except Exception:
                    m["price"] = None
                    m["change_pct"] = None
        except Exception as exc:
            log.warning("Mover enrichment failed: %s", exc)


def _empty_ohlcv() -> pd.DataFrame:
    df = pd.DataFrame(columns=["open", "high", "low", "close", "volume"])
    df.index = pd.DatetimeIndex([], tz="UTC")
    return df


# ═════════════════════════════════════════════════════════════════════
# ORB processor (scan the watchlist)
# ═════════════════════════════════════════════════════════════════════
class ORBProcessor:
    def __init__(self, market: MarketData | None = None, params: ORBParams | None = None) -> None:
        self.market = market or MarketData()
        self.strategy = ORBStrategy(params)

    def update_params(self, params: ORBParams) -> None:
        self.strategy = ORBStrategy(params)

    def process_symbol(self, symbol: str) -> ORBSignal:
        days = max(25, self.strategy.p.rvol_lookback_days + 5)
        df = self.market.get_intraday_bars(symbol, days_back=days)
        if df.empty:
            return ORBSignal(symbol=symbol, reason="No market data")
        try:
            return self.strategy.generate_signal(symbol, df)
        except Exception as exc:
            log.error("ORB failed for %s: %s", symbol, exc)
            return ORBSignal(symbol=symbol, reason=f"Error: {exc}")

    def process_watchlist(self, symbols: list[str]) -> list[ORBSignal]:
        results: list[ORBSignal] = []
        with ThreadPoolExecutor(max_workers=6) as pool:
            futures = {pool.submit(self.process_symbol, s): s for s in symbols}
            for fut in as_completed(futures):
                try:
                    results.append(fut.result())
                except Exception as exc:
                    results.append(ORBSignal(symbol=futures[fut], reason=f"Error: {exc}"))
        results.sort(key=lambda s: (s.is_actionable, s.confidence), reverse=True)
        return results


# ═════════════════════════════════════════════════════════════════════
# Intel: Congress + whale flow + signal fusion (all optional)
# ═════════════════════════════════════════════════════════════════════
def _http_get(url: str, **kwargs):
    """Lazy, guarded requests.get — returns None if requests missing/fails."""
    try:
        import requests
        resp = requests.get(url, timeout=20, **kwargs)
        resp.raise_for_status()
        return resp.json()
    except Exception as exc:
        log.warning("HTTP GET failed (%s): %s", url, exc)
        return None


class Intel:
    """Fetches Congress + whale data and fuses it with ORB direction."""

    def fetch_congress(self) -> dict[str, dict]:
        # Provider 1: QuiverQuant (preferred).  Provider 2: Finnhub (fallback).
        records: list[tuple[str, str, float]] = []  # (ticker, txn, amount)
        if Config.QUIVER_API_KEY:
            rows = _http_get("https://api.quiverquant.com/beta/live/congresstrading",
                             headers={"Authorization": f"Bearer {Config.QUIVER_API_KEY}"})
            for r in rows or []:
                records.append((
                    (r.get("Ticker") or "").upper(),
                    (r.get("Transaction") or "").lower(),
                    _parse_amount(r.get("Amount") or r.get("Range")),
                ))
        elif Config.FINNHUB_API_KEY:
            for symbol in Config.WATCHLIST:
                payload = _http_get("https://finnhub.io/api/v1/stock/congressional-trading",
                                    params={"symbol": symbol, "token": Config.FINNHUB_API_KEY})
                for r in (payload or {}).get("data", []):
                    records.append((
                        symbol,
                        (r.get("transactionType") or "").lower(),
                        _parse_amount(r.get("amountTo") or r.get("amountFrom")),
                    ))
        if not records:
            return {}
        agg: dict[str, dict] = {}
        for ticker, txn, amt in records:
            if not ticker:
                continue
            d = agg.setdefault(ticker, {"buy": 0.0, "sell": 0.0, "n": 0})
            d["n"] += 1
            if "purchase" in txn or "buy" in txn:
                d["buy"] += amt
            elif "sale" in txn or "sell" in txn:
                d["sell"] += amt
        out = {}
        for ticker, d in agg.items():
            total = d["buy"] + d["sell"]
            if total <= 0:
                continue
            net = d["buy"] - d["sell"]
            bias = "bullish" if net > 0 else "bearish" if net < 0 else "mixed"
            score = min(100.0, abs(net) / total * 60.0 + min(d["n"], 6) * 6.0)
            out[ticker] = {"bias": bias, "score": round(score, 1),
                           "notes": f"{d['n']} disclosures"}
        return out

    def fetch_whales(self, tickers: list[str]) -> dict[str, dict]:
        if not Config.UNUSUAL_WHALES_API_KEY:
            return {}
        payload = _http_get("https://api.unusualwhales.com/api/option-trades/flow-alerts",
                            headers={"Authorization": f"Bearer {Config.UNUSUAL_WHALES_API_KEY}",
                                     "Accept": "application/json"})
        if not payload:
            return {}
        rows = payload.get("data", payload if isinstance(payload, list) else [])
        agg: dict[str, dict] = {}
        wanted = {t.upper() for t in tickers}
        for r in rows:
            ticker = (r.get("ticker") or r.get("underlying_symbol") or "").upper()
            if ticker not in wanted:
                continue
            premium = _to_float(r.get("total_premium") or r.get("premium"))
            opt = (r.get("type") or r.get("option_type") or "").lower()
            d = agg.setdefault(ticker, {"bull": 0.0, "bear": 0.0, "n": 0})
            d["n"] += 1
            if opt == "call":
                d["bull"] += premium
            elif opt == "put":
                d["bear"] += premium
        out = {}
        for ticker, d in agg.items():
            total = d["bull"] + d["bear"]
            if total <= 0:
                continue
            net = d["bull"] - d["bear"]
            bias = "bullish" if net > 0 else "bearish" if net < 0 else "mixed"
            score = min(100.0, abs(net) / total * 55.0 + min(d["n"], 6) * 5.0)
            out[ticker] = {"bias": bias, "score": round(score, 1),
                           "notes": f"{d['n']} flow alerts"}
        return out

    def combine(self, orb_signals: list[ORBSignal], congress: dict, whale: dict) -> list[dict]:
        combined = []
        for sig in orb_signals:
            d = sig.to_dict()
            c = congress.get(sig.symbol)
            w = whale.get(sig.symbol)
            boosters, warnings = [], []
            orb_bias = "bullish" if sig.action == "long" else "bearish" if sig.action == "short" else None
            conf = sig.confidence
            for label, intel in (("Congress", c), ("Whale", w)):
                if not intel:
                    continue
                if orb_bias and intel["bias"] == orb_bias:
                    boosters.append(f"{label} {intel['bias']} ({intel['score']:.0f})")
                    conf = min(100.0, conf + intel["score"] * 0.12)
                elif orb_bias and intel["bias"] in ("bullish", "bearish"):
                    warnings.append(f"{label} {intel['bias']} conflicts")
                    conf = max(0.0, conf - 5.0)
            d["confidence"] = round(conf, 1)
            d["boosters"] = boosters
            d["warnings"] = warnings
            combined.append(d)
        combined.sort(key=lambda s: (s["action"] is not None, s["confidence"]), reverse=True)
        return combined


def _parse_amount(value) -> float:
    if value is None:
        return 0.0
    if isinstance(value, (int, float)):
        return float(value)
    cleaned = str(value).replace("$", "").replace(",", "").replace("–", "-")
    nums = []
    for p in cleaned.split("-"):
        try:
            nums.append(float(p.strip()))
        except ValueError:
            continue
    return sum(nums) / len(nums) if nums else 0.0


def _to_float(value, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


# ═════════════════════════════════════════════════════════════════════
# Notifier (optional channels)
# ═════════════════════════════════════════════════════════════════════
class Notifier:
    def __init__(self, enable_sound: bool = True) -> None:
        self.enable_sound = enable_sound

    def notify(self, title: str, message: str, *, urgent: bool = False) -> None:
        self._desktop(title, message)
        self._telegram(f"*{title}*\n{message}")
        if urgent and self.enable_sound:
            self._beep()

    def alert_signal(self, s: dict) -> None:
        self.notify(
            f"{s.get('symbol')} {str(s.get('action') or '').upper()} ({s.get('confidence', 0):.0f}%)",
            f"Entry {fmt_price(s.get('entry'))} | Stop {fmt_price(s.get('stop'))} | "
            f"T1 {fmt_price(s.get('tp1'))} | Qty {s.get('qty')}", urgent=True)

    def _desktop(self, title: str, message: str) -> None:
        try:
            from plyer import notification
            notification.notify(title=f"{Config.APP_NAME} — {title}", message=message,
                                app_name=Config.APP_NAME, timeout=10)
        except Exception:
            pass

    def _telegram(self, text: str) -> None:
        if not Config.telegram_configured():
            return
        try:
            import requests
            requests.post(f"https://api.telegram.org/bot{Config.TELEGRAM_TOKEN}/sendMessage",
                          json={"chat_id": Config.TELEGRAM_CHAT_ID, "text": text,
                                "parse_mode": "Markdown"}, timeout=10)
        except Exception as exc:
            log.warning("Telegram failed: %s", exc)

    def _beep(self) -> None:
        try:
            import winsound  # Windows only
            winsound.Beep(880, 300)
        except Exception:
            try:
                print("\a", end="", flush=True)  # cross-platform terminal bell
            except Exception:
                pass


# ═════════════════════════════════════════════════════════════════════
# Learner (journal suggestions)
# ═════════════════════════════════════════════════════════════════════
MISTAKE_CATEGORIES = ["none", "low_rvol", "chased_entry", "ignored_vwap", "moved_stop",
                      "early_exit", "oversized", "fomo", "revenge_trade", "no_volume_confirm"]
OUTCOMES = ["win", "loss", "breakeven"]


@dataclass
class Suggestion:
    title: str
    detail: str
    severity: str  # info | warning | critical


class Learner:
    def __init__(self, db: Database) -> None:
        self.db = db

    def log_trade_review(self, **kwargs) -> int:
        return self.db.add_journal_entry(kwargs)

    def generate_suggestions(self) -> list[Suggestion]:
        entries = [dict(r) for r in self.db.get_journal_entries(limit=500)]
        if not entries:
            return [Suggestion("Start journaling",
                               "Log each closed trade to unlock personalized tips.", "info")]
        out: list[Suggestion] = []

        low_rvol = [e for e in entries[:30]
                    if e.get("outcome") == "loss" and e.get("mistake_category") == "low_rvol"]
        if len(low_rvol) >= 3:
            out.append(Suggestion("Raise RVOL minimum",
                                  f"{len(low_rvol)} recent losses tagged 'low_rvol'. "
                                  "Try raising the RVOL filter (e.g. 1.5x -> 2.0x).", "warning"))

        recent = entries[:20]
        off_plan = [e for e in recent if not e.get("followed_plan")]
        if recent and len(off_plan) >= max(3, len(recent) // 3):
            out.append(Suggestion("Discipline slipping",
                                  f"{len(off_plan)} of last {len(recent)} trades went off-plan.",
                                  "critical"))

        counts: dict[str, int] = {}
        for e in entries[:25]:
            cat = e.get("mistake_category") or "none"
            if cat != "none":
                counts[cat] = counts.get(cat, 0) + 1
        for cat, n in counts.items():
            if n >= 3:
                out.append(Suggestion(f"Recurring: {cat.replace('_', ' ')}",
                                      f"Tagged {n} times recently — add a checklist guard.", "warning"))

        rated = [e for e in entries[:20] if e.get("outcome") in ("win", "loss")]
        if len(rated) >= 10:
            wins = sum(1 for e in rated if e["outcome"] == "win")
            rate = wins / len(rated) * 100.0
            if rate < 40.0:
                out.append(Suggestion("Win rate below 40%",
                                      f"Last {len(rated)} trades: {rate:.0f}% wins. Tighten filters.",
                                      "critical"))

        return out or [Suggestion("On track", "No risk patterns detected recently.", "info")]


def params_from_settings(db: Database) -> ORBParams:
    """Build ORBParams from saved settings (falling back to Config defaults)."""
    g = db.get_setting
    return ORBParams(
        orb_duration_mins=int(g("ORB_DURATION_MINS", Config.ORB_DURATION_MINS)),
        rvol_min=float(g("RVOL_MIN", Config.RVOL_MIN)),
        rvol_lookback_days=int(g("RVOL_LOOKBACK_DAYS", Config.RVOL_LOOKBACK_DAYS)),
        rr_min=float(g("MIN_RR", Config.MIN_RR)),
        tp1_mult=float(g("TP1_RANGE_MULT", Config.TP1_RANGE_MULT)),
        tp1_close_pct=float(g("TP1_CLOSE_PCT", Config.TP1_CLOSE_PCT)),
        ema_len=int(g("TRAIL_EMA_PERIOD", Config.TRAIL_EMA_PERIOD)),
        account_size=Config.ACCOUNT_SIZE,
        risk_pct=float(g("RISK_PER_TRADE", Config.RISK_PER_TRADE)) * 100.0,
        test_mode=bool(g("TEST_MODE", False)),
    )
