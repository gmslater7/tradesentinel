"""
test_orb.py — quick checks for the ORB strategy.

Run from the tradesentinel-simple folder:
    pip install pytest
    pytest -v

These build tiny synthetic 5-minute sessions, so they need no internet.
"""

from __future__ import annotations

from datetime import timedelta

import pandas as pd
import pytest

from orb import ORBParams, ORBStrategy

NY = "America/New_York"


def _df(rows, date="2025-06-02"):
    start = pd.Timestamp(f"{date} 09:30", tz=NY)
    idx = pd.DatetimeIndex([start + timedelta(minutes=5 * i) for i in range(len(rows))])
    return pd.DataFrame(rows, index=idx)[["open", "high", "low", "close", "volume"]]


def _params():
    return ORBParams(orb_duration_mins=5, rvol_min=1.0, require_vwap=False,
                     require_vol_confirm=False, rr_min=1.0, account_size=50_000, risk_pct=1.0)


def test_no_signal_before_orb_formed():
    df = _df([{"open": 100, "high": 101, "low": 99, "close": 100, "volume": 10_000}])
    assert ORBStrategy(_params()).generate_signal("TEST", df).action is None


def test_long_breakout_fires():
    df = _df([
        {"open": 100, "high": 101, "low": 99, "close": 100, "volume": 50_000},
        {"open": 101, "high": 103, "low": 100.5, "close": 102.5, "volume": 80_000},
    ])
    sig = ORBStrategy(_params()).generate_signal("TEST", df)
    assert sig.action == "long"
    assert sig.stop == pytest.approx(99.0)
    assert sig.tp1 == pytest.approx(103.0)
    assert sig.qty > 0


def test_short_breakout_fires():
    df = _df([
        {"open": 100, "high": 101, "low": 99, "close": 100, "volume": 50_000},
        {"open": 99, "high": 99.5, "low": 96.5, "close": 97.0, "volume": 80_000},
    ])
    sig = ORBStrategy(_params()).generate_signal("TEST", df)
    assert sig.action == "short"
    assert sig.stop == pytest.approx(101.0)
    assert sig.tp1 == pytest.approx(97.0)


def test_rvol_filter_blocks_weak_volume():
    p = _params()
    p.rvol_min = 5.0
    df = _df([
        {"open": 100, "high": 101, "low": 99, "close": 100, "volume": 50_000},
        {"open": 101, "high": 103, "low": 100.5, "close": 102.5, "volume": 50_000},
    ])
    assert ORBStrategy(p).generate_signal("TEST", df).action is None


def test_position_sizing_respects_risk():
    df = _df([
        {"open": 100, "high": 101, "low": 99, "close": 100, "volume": 50_000},
        {"open": 101, "high": 103, "low": 100.5, "close": 102.5, "volume": 80_000},
    ])
    sig = ORBStrategy(_params()).generate_signal("TEST", df)
    assert sig.qty * (sig.entry - sig.stop) <= 500 + 1e-6  # 1% of 50k


def test_backtest_runs():
    rows = [{"open": 100, "high": 101, "low": 99, "close": 100, "volume": 50_000}]
    price = 102.5
    for _ in range(20):
        rows.append({"open": price, "high": price + 1, "low": price - 0.3,
                     "close": price + 0.8, "volume": 90_000})
        price += 0.8
    result = ORBStrategy(_params()).backtest("TEST", _df(rows))
    assert result["stats"]["trades"] >= 1
