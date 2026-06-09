"""
orb.py — Opening Range Breakout (5-minute) strategy.

A faithful Python port of your TradingView Pine Script v6 strategy
("ORB 5-Min - Stocks in Play"). Each Pine SECTION is reproduced and annotated.

Feed it any symbol + a 5-minute OHLCV pandas DataFrame and it returns a
structured signal dict:

    {
        "symbol": str,
        "action": "long" | "short" | None,
        "entry":  float, "stop": float, "tp1": float,
        "qty": int, "rr": float,
        "confidence": float,   # 0-100
        "reason": str,
    }
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from typing import Optional

import numpy as np
import pandas as pd

from config import Config

_BARS_PER_RTH_DAY_DEFAULT = 78  # 390 minutes of regular hours / 5-min bars


# ─────────────────────────────────────────────────────────────────────
# Parameters (Pine SECTION 1 — INPUTS)
# ─────────────────────────────────────────────────────────────────────
@dataclass
class ORBParams:
    timezone: str = Config.ORB_TIMEZONE
    orb_duration_mins: int = Config.ORB_DURATION_MINS
    bar_minutes: int = Config.BAR_TIMEFRAME_MINS

    rvol_min: float = Config.RVOL_MIN
    rvol_lookback_days: int = Config.RVOL_LOOKBACK_DAYS
    require_vwap: bool = Config.REQUIRE_VWAP_ALIGNMENT
    require_vol_confirm: bool = Config.REQUIRE_VOLUME_CONFIRMATION
    rr_min: float = Config.MIN_RR

    account_size: float = Config.ACCOUNT_SIZE
    risk_pct: float = Config.RISK_PER_TRADE * 100.0
    tp1_mult: float = Config.TP1_RANGE_MULT
    tp1_close_pct: float = Config.TP1_CLOSE_PCT
    trail_ema: bool = Config.TRAIL_WITH_EMA
    ema_len: int = Config.TRAIL_EMA_PERIOD

    t_open: int = Config.SESSION_OPEN_MIN
    t_cutoff: int = Config.SESSION_CUTOFF_MIN

    # TEST MODE (paper only): ignore the time window + entry filters so you can
    # watch the execute->order->journal pipeline run anytime. Turn OFF to trade
    # your real, filtered strategy. Set from the UI toggle.
    test_mode: bool = False

    @property
    def bars_per_day(self) -> int:
        if self.bar_minutes <= 0:
            return _BARS_PER_RTH_DAY_DEFAULT
        return max(1, round(390 / self.bar_minutes))

    @property
    def t_orb_end(self) -> int:
        return self.t_open + self.orb_duration_mins


# ─────────────────────────────────────────────────────────────────────
# Signal output
# ─────────────────────────────────────────────────────────────────────
@dataclass
class ORBSignal:
    symbol: str
    action: Optional[str] = None
    entry: Optional[float] = None
    stop: Optional[float] = None
    tp1: Optional[float] = None
    qty: int = 0
    rr: float = 0.0
    confidence: float = 0.0
    reason: str = ""
    orb_high: Optional[float] = None
    orb_low: Optional[float] = None
    vwap: Optional[float] = None
    rvol: Optional[float] = None
    timestamp: Optional[str] = None

    def to_dict(self) -> dict:
        return asdict(self)

    @property
    def is_actionable(self) -> bool:
        return self.action in ("long", "short") and self.qty > 0


# ─────────────────────────────────────────────────────────────────────
# Strategy
# ─────────────────────────────────────────────────────────────────────
class ORBStrategy:
    """Stateless evaluator — one instance can score many symbols."""

    def __init__(self, params: ORBParams | None = None) -> None:
        self.p = params or ORBParams()

    # ── public API ───────────────────────────────────────────────────
    def generate_signal(self, symbol: str, df: pd.DataFrame) -> ORBSignal:
        """Evaluate the most recent bar of `df` for a live ORB entry."""
        if df is None or len(df) == 0:
            return ORBSignal(symbol=symbol, reason="No data")
        enriched = self.prepare(df)
        if enriched.empty:
            return ORBSignal(symbol=symbol, reason="Insufficient data")
        return self._evaluate_row(symbol, enriched, enriched.iloc[-1])

    def build_trade(self, symbol: str, df: pd.DataFrame, action: str) -> dict | None:
        """
        Build a sized trade plan for a forced direction (used by the webhook
        when TradingView is the trigger). Uses the latest session's ORB levels
        for stop/target and risk-based sizing. Returns a signal-style dict, or
        None if the opening range isn't available yet.
        """
        if df is None or len(df) == 0:
            return None
        data = self.prepare(df)
        if data.empty:
            return None
        row = data.iloc[-1]
        if pd.isna(row.get("orb_high")) or pd.isna(row.get("orb_low")):
            return None

        close = float(row["close"])
        orb_high = float(row["orb_high"])
        orb_low = float(row["orb_low"])
        orb_range = orb_high - orb_low

        if action == "long":
            entry, stop, tp1 = close, orb_low, orb_high + orb_range * self.p.tp1_mult
            risk = entry - stop
        else:
            entry, stop, tp1 = close, orb_high, orb_low - orb_range * self.p.tp1_mult
            risk = stop - entry

        qty = self._position_size(risk)
        if qty <= 0 or risk <= 0:
            return None
        reward = (tp1 - entry) if action == "long" else (entry - tp1)
        rr = round(reward / risk, 2) if risk > 0 else 0.0
        return {
            "symbol": symbol, "action": action,
            "entry": round(entry, 4), "stop": round(stop, 4), "tp1": round(tp1, 4),
            "qty": qty, "rr": rr,
            "confidence": float(row.get("rvol") or 0) and None or 0.0,
            "reason": "TradingView webhook trigger",
        }

    def backtest(self, symbol: str, df: pd.DataFrame) -> dict:
        """Event-driven backtest mirroring the Pine execution model."""
        enriched = self.prepare(df)
        trades: list[dict] = []
        if enriched.empty:
            return {"symbol": symbol, "trades": [], "stats": _empty_stats()}
        for _, day in enriched.groupby(enriched["session_date"]):
            trades.extend(self._backtest_session(symbol, day))
        return {"symbol": symbol, "trades": trades, "stats": _summarize(trades)}

    # ── data prep (Pine SECTIONS 2-4) ────────────────────────────────
    def prepare(self, df: pd.DataFrame) -> pd.DataFrame:
        data = self._normalize(df)
        if data.empty:
            return data

        # SECTION 2 — time & session
        local = data.index.tz_convert(self.p.timezone)
        data["ny_minute"] = local.hour * 60 + local.minute
        data["session_date"] = local.date
        data["is_orb_bar"] = (data["ny_minute"] >= self.p.t_open) & (data["ny_minute"] < self.p.t_orb_end)
        data["is_trade_bar"] = (data["ny_minute"] >= self.p.t_orb_end) & (data["ny_minute"] < self.p.t_cutoff)

        # SECTION 4 — indicators
        data["vwap"] = self._session_vwap(data)
        data["ema_trail"] = data["close"].ewm(span=self.p.ema_len, adjust=False).mean()
        rvol_window = max(1, self.p.rvol_lookback_days * self.p.bars_per_day)
        avg_vol = data["volume"].rolling(rvol_window, min_periods=1).mean()
        data["rvol"] = np.where(avg_vol > 0, data["volume"] / avg_vol, 0.0)

        # SECTION 3 — opening range per session
        self._attach_orb_levels(data)
        return data

    @staticmethod
    def _normalize(df: pd.DataFrame) -> pd.DataFrame:
        data = df.copy()
        data.rename(columns={c: c.lower() for c in data.columns}, inplace=True)
        required = {"open", "high", "low", "close", "volume"}
        missing = required - set(data.columns)
        if missing:
            raise ValueError(f"DataFrame missing columns: {sorted(missing)}")
        if not isinstance(data.index, pd.DatetimeIndex):
            raise ValueError("DataFrame must have a DatetimeIndex")
        if data.index.tz is None:
            data.index = data.index.tz_localize(Config.ORB_TIMEZONE)
        return data.sort_index()

    def _session_vwap(self, data: pd.DataFrame) -> pd.Series:
        typical = (data["high"] + data["low"] + data["close"]) / 3.0
        tpv = typical * data["volume"]
        cum_tpv = tpv.groupby(data["session_date"]).cumsum()
        cum_vol = data["volume"].groupby(data["session_date"]).cumsum()
        return pd.Series(np.where(cum_vol > 0, cum_tpv / cum_vol, typical), index=data.index)

    def _attach_orb_levels(self, data: pd.DataFrame) -> None:
        orb_high = pd.Series(np.nan, index=data.index)
        orb_low = pd.Series(np.nan, index=data.index)
        orb_range = pd.Series(np.nan, index=data.index)
        orb_volume = pd.Series(np.nan, index=data.index)
        orb_ready = pd.Series(False, index=data.index)

        for _, idx in data.groupby("session_date").groups.items():
            day = data.loc[idx]
            orb_bars = day[day["is_orb_bar"]]
            if orb_bars.empty:
                continue
            hi = float(orb_bars["high"].max())
            lo = float(orb_bars["low"].min())
            vol = float(orb_bars["volume"].sum())
            ready_mask = day["ny_minute"] >= self.p.t_orb_end
            orb_high.loc[day.index] = hi
            orb_low.loc[day.index] = lo
            orb_range.loc[day.index] = hi - lo
            orb_volume.loc[day.index] = vol
            orb_ready.loc[day.index[ready_mask.values]] = True

        data["orb_high"] = orb_high
        data["orb_low"] = orb_low
        data["orb_range"] = orb_range
        data["orb_volume"] = orb_volume
        data["orb_ready"] = orb_ready

    # ── single-bar evaluation (Pine SECTIONS 5-6) ────────────────────
    def _evaluate_row(self, symbol: str, data: pd.DataFrame, row: pd.Series) -> ORBSignal:
        sig = ORBSignal(
            symbol=symbol,
            orb_high=_nan_to_none(row["orb_high"]),
            orb_low=_nan_to_none(row["orb_low"]),
            vwap=_nan_to_none(row["vwap"]),
            rvol=_nan_to_none(row["rvol"]),
            timestamp=str(row.name),
        )

        if not bool(row["orb_ready"]):
            sig.reason = "Opening range not yet formed"
            if not self.p.test_mode:
                return sig
        if not bool(row["is_trade_bar"]) and not self.p.test_mode:
            sig.reason = "Outside trade window (09:35-12:00 ET)"
            return sig
        if pd.isna(row["orb_high"]) or pd.isna(row["orb_low"]) or pd.isna(row["orb_range"]):
            sig.reason = "Opening range unavailable"
            return sig

        close = float(row["close"])
        orb_high = float(row["orb_high"])
        orb_low = float(row["orb_low"])
        orb_range = float(row["orb_range"])
        rvol_live = float(row["rvol"])
        vwap_val = float(row["vwap"])
        volume = float(row["volume"])

        # SECTION 5 — breakout (candle CLOSES outside the range)
        long_breakout = close > orb_high
        short_breakout = close < orb_low
        if not (long_breakout or short_breakout):
            if self.p.test_mode:
                # No real breakout, but in test mode pick the nearer side so a
                # demo trade can be built and executed on paper.
                if (close - orb_low) <= (orb_high - close):
                    short_breakout = True
                else:
                    long_breakout = True
            else:
                sig.reason = "No breakout (close inside opening range)"
                return sig

        rvol_ok = rvol_live >= self.p.rvol_min
        vwap_long_ok = (not self.p.require_vwap) or (close > vwap_val)
        vwap_short_ok = (not self.p.require_vwap) or (close < vwap_val)
        orb_avg_bar_vol = float(row["orb_volume"]) / max(self.p.orb_duration_mins, 1)
        vol_ok = (not self.p.require_vol_confirm) or (volume > orb_avg_bar_vol)

        long_tp1 = orb_high + orb_range * self.p.tp1_mult
        short_tp1 = orb_low - orb_range * self.p.tp1_mult
        long_risk = close - orb_low
        short_risk = orb_high - close
        long_rr = ((long_tp1 - close) / long_risk) if long_risk > 0 else 0.0
        short_rr = ((close - short_tp1) / short_risk) if short_risk > 0 else 0.0
        long_rr_ok = long_risk > 0 and long_rr >= self.p.rr_min
        short_rr_ok = short_risk > 0 and short_rr >= self.p.rr_min

        if long_breakout:
            direction = "long"
            checks = {
                "RVOL": (rvol_ok, ""),
                "VWAP": (vwap_long_ok, ""),
                "Volume": (vol_ok, ""),
                "R:R": (long_rr_ok, ""),
            }
            entry, stop, tp1, rr, risk = close, orb_low, long_tp1, long_rr, long_risk
        else:
            direction = "short"
            checks = {
                "RVOL": (rvol_ok, ""),
                "VWAP": (vwap_short_ok, ""),
                "Volume": (vol_ok, ""),
                "R:R": (short_rr_ok, ""),
            }
            entry, stop, tp1, rr, risk = close, orb_high, short_tp1, short_rr, short_risk

        passed = all(ok for ok, _ in checks.values())
        qty = self._position_size(risk)
        confidence = self._confidence(rvol_live, rr, checks)

        sig.entry = round(entry, 4)
        sig.stop = round(stop, 4)
        sig.tp1 = round(tp1, 4)
        sig.rr = round(rr, 2)
        sig.confidence = round(confidence, 1)

        if self.p.test_mode and qty > 0:
            sig.action = direction
            sig.qty = qty
            sig.reason = "TEST MODE - filters bypassed (paper demo, not a real signal)"
        elif passed and qty > 0:
            sig.action = direction
            sig.qty = qty
            sig.reason = f"{direction.upper()} breakout - all filters passed"
        else:
            failed = [name for name, (ok, _) in checks.items() if not ok]
            if qty <= 0:
                failed.append("position size = 0")
            sig.action = None
            sig.qty = 0
            sig.reason = f"{direction.upper()} breakout but rejected - failed: " + ", ".join(failed)
        return sig

    def _position_size(self, stop_distance: float) -> int:
        if stop_distance <= 0:
            return 0
        risk_dollars = self.p.account_size * (self.p.risk_pct / 100.0)
        return int(math.floor(risk_dollars / stop_distance))

    def _confidence(self, rvol_live: float, rr: float, checks: dict) -> float:
        passed = sum(1 for ok, _ in checks.values() if ok)
        filter_score = (passed / len(checks)) * 60.0
        rvol_score = min(max(0.0, rvol_live - self.p.rvol_min) / 1.5, 1.0) * 25.0
        rr_score = min(max(rr - self.p.rr_min, 0.0) / 1.5, 1.0) * 15.0
        return float(np.clip(filter_score + rvol_score + rr_score, 0.0, 100.0))

    # ── backtest engine (Pine SECTION 7) ─────────────────────────────
    def _backtest_session(self, symbol: str, day: pd.DataFrame) -> list[dict]:
        trades: list[dict] = []
        position: Optional[dict] = None
        traded_today = False

        for ts, row in day.iterrows():
            ny_minute = int(row["ny_minute"])
            if position is not None and ny_minute >= self.p.t_cutoff:
                position = self._close_position(position, float(row["open"]), ts, "Time Exit 12:00", trades)
                continue
            if position is not None:
                position = self._manage_position(position, row, ts, trades)
                if position is None:
                    continue
            if position is None and not traded_today:
                sig = self._evaluate_row(symbol, day, row)
                if sig.is_actionable:
                    traded_today = True
                    position = {
                        "symbol": symbol, "side": sig.action, "entry": sig.entry,
                        "stop": sig.stop, "tp1": sig.tp1, "qty": sig.qty,
                        "qty_open": sig.qty, "entry_time": str(ts), "tp1_hit": False,
                        "realized": 0.0, "confidence": sig.confidence, "rr": sig.rr,
                    }
        if position is not None:
            last = day.iloc[-1]
            self._close_position(position, float(last["close"]), day.index[-1], "EOD", trades)
        return trades

    def _manage_position(self, pos: dict, row: pd.Series, ts, trades: list[dict]) -> Optional[dict]:
        high, low, ema = float(row["high"]), float(row["low"]), float(row["ema_trail"])
        side = pos["side"]
        if not pos["tp1_hit"]:
            hit = (side == "long" and high >= pos["tp1"]) or (side == "short" and low <= pos["tp1"])
            if hit:
                close_qty = int(math.floor(pos["qty"] * self.p.tp1_close_pct / 100.0))
                close_qty = max(0, min(close_qty, pos["qty_open"]))
                if close_qty > 0:
                    pos["realized"] += self._pnl(side, pos["entry"], pos["tp1"], close_qty)
                    pos["qty_open"] -= close_qty
                pos["tp1_hit"] = True
                if pos["qty_open"] <= 0:
                    return self._finalize(pos, pos["tp1"], ts, "T1 (full)", trades)
        if not pos["tp1_hit"]:
            stopped = (side == "long" and low <= pos["stop"]) or (side == "short" and high >= pos["stop"])
            if stopped:
                return self._close_position(pos, pos["stop"], ts, "Stop", trades)
            return pos
        if self.p.trail_ema and pos["qty_open"] > 0:
            trailed = (side == "long" and low <= ema) or (side == "short" and high >= ema)
            if trailed:
                return self._close_position(pos, ema, ts, "EMA trail", trades)
        return pos

    def _close_position(self, pos: dict, price: float, ts, reason: str, trades: list[dict]) -> None:
        if pos["qty_open"] > 0:
            pos["realized"] += self._pnl(pos["side"], pos["entry"], price, pos["qty_open"])
            pos["qty_open"] = 0
        return self._finalize(pos, price, ts, reason, trades)

    @staticmethod
    def _finalize(pos: dict, exit_price: float, ts, reason: str, trades: list[dict]) -> None:
        trades.append({
            "symbol": pos["symbol"], "side": pos["side"], "qty": pos["qty"],
            "entry": pos["entry"], "exit": round(exit_price, 4),
            "entry_time": pos["entry_time"], "exit_time": str(ts),
            "pnl": round(pos["realized"], 2), "reason": reason,
            "confidence": pos["confidence"], "rr": pos["rr"],
        })
        return None

    @staticmethod
    def _pnl(side: str, entry: float, exit_price: float, qty: int) -> float:
        return (exit_price - entry) * qty if side == "long" else (entry - exit_price) * qty


# ── helpers ───────────────────────────────────────────────────────────
def _nan_to_none(value) -> Optional[float]:
    try:
        if value is None or (isinstance(value, float) and math.isnan(value)) or pd.isna(value):
            return None
        return round(float(value), 4)
    except (TypeError, ValueError):
        return None


def _empty_stats() -> dict:
    return {"trades": 0, "wins": 0, "losses": 0, "win_rate": 0.0,
            "net_pnl": 0.0, "profit_factor": 0.0, "avg_win": 0.0, "avg_loss": 0.0}


def _summarize(trades: list[dict]) -> dict:
    if not trades:
        return _empty_stats()
    pnls = [t["pnl"] for t in trades]
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p < 0]
    gross_profit, gross_loss = sum(wins), abs(sum(losses))
    return {
        "trades": len(trades), "wins": len(wins), "losses": len(losses),
        "win_rate": round(len(wins) / len(trades) * 100.0, 1),
        "net_pnl": round(sum(pnls), 2),
        "profit_factor": round(gross_profit / gross_loss, 2) if gross_loss > 0 else float("inf"),
        "avg_win": round(gross_profit / len(wins), 2) if wins else 0.0,
        "avg_loss": round(-gross_loss / len(losses), 2) if losses else 0.0,
    }
