"""
app.py — the whole TradeSentinel user interface (CustomTkinter).

One file holds the dark "trading terminal" look and every screen:
  • Top header   — brand, live clock, connection status, equity
  • Sidebar      — Dashboard / Intel / Portfolio / Journal / Settings
  • Dashboard    — KPI tiles + ranked signal cards + Run ORB Scan
  • Execute      — confirmation ticket with full risk impact
  • Charts       — in-app candles (matplotlib) or browser fallback
  • Journal      — log trades + rule-based suggestions
  • Settings     — tweak ORB parameters live

Network/CPU work runs on background threads; results are pushed back to the
UI thread with self.after(...). Optional libraries degrade gracefully.
"""

from __future__ import annotations

import tempfile
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, messagebox

import customtkinter as ctk

from backend import (AlpacaBroker, Database, Intel, Learner, MarketData,
                     MISTAKE_CATEGORIES, Notifier, ORBProcessor, OUTCOMES,
                     RiskManager, fmt_money, fmt_price, is_market_open, log,
                     market_clock_info, now_ny, params_from_settings)
from config import Config

# ═════════════════════════════════════════════════════════════════════
# Theme (colors, fonts, spacing)
# ═════════════════════════════════════════════════════════════════════
BG_DARK = "#080b10"
BG_PANEL = "#0d1219"
BG_CARD = "#121925"
BG_CARD_HOVER = "#18212f"
BG_ELEV = "#1b2433"
BG_INPUT = "#0f1620"
BORDER = "#1e2733"
BORDER_LIGHT = "#2a3543"
TEXT = "#e9eef5"
TEXT_MUTED = "#7f8b99"
TEXT_DIM = "#525c68"
TEAL = "#16c2b3"
TEAL_HOVER = "#22d6c6"
TEAL_DIM = "#0e6f68"
GREEN = "#1fc77d"
RED = "#f6465d"
RED_HOVER = "#ff5d72"
BLUE = "#3b82f6"
BLUE_HOVER = "#5b9bff"
AMBER = "#f0b90b"
PURPLE = "#a371f7"

import sys as _sys
_FAM = "Segoe UI" if _sys.platform.startswith("win") else ("SF Pro Display" if _sys.platform == "darwin" else "Ubuntu")
_MONO = "Cascadia Mono" if _sys.platform.startswith("win") else ("SF Mono" if _sys.platform == "darwin" else "DejaVu Sans Mono")

F_TITLE = (_FAM, 20, "bold")
F_HEAD = (_FAM, 15, "bold")
F_SUB = (_FAM, 13, "bold")
F_BODY = (_FAM, 13)
F_BODYB = (_FAM, 13, "bold")
F_SMALL = (_FAM, 11)
F_TINY = (_FAM, 10)
F_LABEL = (_FAM, 10, "bold")
F_MONO = (_MONO, 13)
F_MONO_LG = (_MONO, 22, "bold")


def action_color(action):
    return TEAL if action == "long" else RED if action == "short" else TEXT_MUTED


def conf_color(c):
    return TEAL if c >= 70 else AMBER if c >= 45 else TEXT_MUTED


def pnl_color(v):
    return TEXT_MUTED if not v else (GREEN if v > 0 else RED)


def bias_color(b):
    return TEAL if b == "bullish" else RED if b == "bearish" else TEXT_MUTED


def _hex_to_rgb(value):
    value = value.lstrip("#")
    return tuple(int(value[i:i + 2], 16) for i in (0, 2, 4))


def _lerp(c1, c2, t):
    """Blend two hex colors (t in 0..1) for smooth hover fades."""
    t = max(0.0, min(1.0, t))
    a, b = _hex_to_rgb(c1), _hex_to_rgb(c2)
    return "#{:02x}{:02x}{:02x}".format(*[round(a[i] + (b[i] - a[i]) * t) for i in range(3)])


def _safe_config(widget, **kwargs):
    try:
        widget.configure(**kwargs)
    except Exception:
        pass


def _hover(widget, normal, hover, steps=6, interval_ms=16):
    """Smoothly fade a widget's fill color between two values on hover."""
    state = {"job": None}

    def animate(to_hover):
        if state["job"]:
            try:
                widget.after_cancel(state["job"])
            except Exception:
                pass
        frames = [_lerp(normal, hover, i / steps) for i in range(steps + 1)]
        if not to_hover:
            frames.reverse()

        def step(i=0):
            if i > steps:
                state["job"] = None
                return
            _safe_config(widget, fg_color=frames[i])
            state["job"] = widget.after(interval_ms, lambda: step(i + 1))

        step()

    widget.bind("<Enter>", lambda _e: animate(True), add="+")
    widget.bind("<Leave>", lambda _e: animate(False), add="+")


def attach_tooltip(widget, text):
    """Hover tooltip via CTkToolTip if installed; silently skipped otherwise."""
    if not text:
        return
    try:
        from CTkToolTip import CTkToolTip
        CTkToolTip(widget, message=text, delay=0.3, bg_color=BG_ELEV, text_color=TEXT,
                   corner_radius=8, border_width=1, border_color=BORDER_LIGHT, font=F_SMALL)
    except Exception:
        pass


ctk.set_appearance_mode("dark")
ctk.set_default_color_theme("blue")

NAV_ITEMS = [("Dashboard", "📊"), ("Congress / Whales", "🏛"),
             ("Portfolio", "💼"), ("Journal", "📓"), ("Settings", "⚙")]


# ═════════════════════════════════════════════════════════════════════
# Execute confirmation ticket
# ═════════════════════════════════════════════════════════════════════
class ExecuteModal(ctk.CTkToplevel):
    def __init__(self, master, signal, equity, is_paper, on_confirm):
        super().__init__(master)
        self.signal = signal
        self.on_confirm = on_confirm
        self.title("Review & Execute")
        self.geometry("440x560")
        self.configure(fg_color=BG_PANEL)
        self.resizable(False, False)
        self.grab_set()

        action = (signal.get("action") or "").upper()
        acc = action_color(signal.get("action"))
        ctk.CTkLabel(self, text=f"{action}  {signal.get('symbol')}", font=F_TITLE,
                     text_color=acc).pack(pady=(20, 2))
        ctk.CTkLabel(self, text="PAPER TRADING" if is_paper else "LIVE TRADING",
                     font=F_SMALL, text_color=TEAL if is_paper else RED).pack(pady=(0, 12))

        entry = signal.get("entry") or 0.0
        stop = signal.get("stop") or 0.0
        tp1 = signal.get("tp1") or 0.0
        qty = int(signal.get("qty") or 0)
        risk_ps = abs(entry - stop)
        risk_d = risk_ps * qty
        risk_pct = (risk_d / equity * 100.0) if equity > 0 else 0.0

        plan = ctk.CTkFrame(self, fg_color=BG_CARD, corner_radius=10)
        plan.pack(fill="x", padx=20, pady=10)
        self._row(plan, "Entry (market)", fmt_price(entry))
        self._row(plan, "Stop loss", fmt_price(stop), RED)
        self._row(plan, "Target 1", fmt_price(tp1), TEAL)
        self._row(plan, "Quantity", f"{qty} shares")
        self._row(plan, "Reward : Risk", str(signal.get("rr")))
        self._row(plan, "Confidence", f"{signal.get('confidence', 0):.0f}%")

        risk = ctk.CTkFrame(self, fg_color=BG_CARD, corner_radius=10)
        risk.pack(fill="x", padx=20, pady=(0, 10))
        ctk.CTkLabel(risk, text="RISK IMPACT", font=F_LABEL, text_color=TEXT_MUTED).pack(
            anchor="w", padx=14, pady=(10, 2))
        self._row(risk, "Risk per share", fmt_price(risk_ps))
        self._row(risk, "Total $ at risk", fmt_money(risk_d), RED if risk_pct > 1.5 else TEXT)
        self._row(risk, "% of equity", f"{risk_pct:.2f}%", RED if risk_pct > 1.5 else GREEN)
        self._row(risk, "Notional", fmt_money(entry * qty))

        warnings = signal.get("warnings") or []
        if warnings:
            ctk.CTkLabel(self, text="⚠ " + "  •  ".join(warnings), font=F_SMALL,
                         text_color=AMBER, wraplength=400).pack(padx=20, pady=(0, 6))

        btns = ctk.CTkFrame(self, fg_color="transparent")
        btns.pack(fill="x", padx=20, pady=16, side="bottom")
        ctk.CTkButton(btns, text="Cancel", fg_color=BORDER, hover_color=BORDER_LIGHT,
                      command=self.destroy).pack(side="left", expand=True, fill="x", padx=(0, 6))
        ctk.CTkButton(btns, text=f"Confirm {action}", fg_color=acc,
                      hover_color=TEAL_HOVER if signal.get("action") == "long" else RED_HOVER,
                      command=self._confirm).pack(side="left", expand=True, fill="x", padx=(6, 0))

    def _row(self, parent, label, value, color=TEXT):
        row = ctk.CTkFrame(parent, fg_color="transparent")
        row.pack(fill="x", padx=14, pady=3)
        ctk.CTkLabel(row, text=label, font=F_BODY, text_color=TEXT_MUTED).pack(side="left")
        ctk.CTkLabel(row, text=value, font=F_BODY, text_color=color).pack(side="right")

    def _confirm(self):
        try:
            self.on_confirm(self.signal)
        finally:
            self.destroy()


# ═════════════════════════════════════════════════════════════════════
# Chart window (embedded candles, browser fallback)
# ═════════════════════════════════════════════════════════════════════
class ChartWindow(ctk.CTkToplevel):
    def __init__(self, master, symbol, df, strategy):
        super().__init__(master)
        self.symbol = symbol
        self.df = df
        self.strategy = strategy
        self.title(f"{symbol} — ORB 5-min")
        self.geometry("1000x620")
        self.configure(fg_color=BG_DARK)
        self.grab_set()

        bar = ctk.CTkFrame(self, fg_color=BG_PANEL, corner_radius=0, height=48)
        bar.pack(fill="x")
        ctk.CTkLabel(bar, text=f"{symbol}  ·  Candles · ORB · VWAP · 9-EMA", font=F_HEAD,
                     text_color=TEXT).pack(side="left", padx=20, pady=10)
        ctk.CTkButton(bar, text="Open in browser", width=140, fg_color=BG_ELEV,
                      hover_color=BORDER_LIGHT, command=self._browser).pack(side="right", padx=20)

        self.body = ctk.CTkFrame(self, fg_color=BG_DARK)
        self.body.pack(fill="both", expand=True, padx=8, pady=8)
        if not self._embedded():
            self._fallback()

    def _embedded(self) -> bool:
        try:
            import matplotlib
            matplotlib.use("TkAgg")
            import matplotlib.pyplot as plt
            import mplfinance as mpf
            from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg

            data = self.strategy.prepare(self.df)
            if data.empty:
                return False
            data = data[data["session_date"] == data["session_date"].iloc[-1]]
            if data.empty:
                return False
            ohlc = data[["open", "high", "low", "close", "volume"]].copy()
            ohlc.columns = ["Open", "High", "Low", "Close", "Volume"]

            mc = mpf.make_marketcolors(up=TEAL, down=RED, edge="inherit",
                                       wick={"up": TEAL, "down": RED},
                                       volume={"up": TEAL_DIM, "down": "#5a1f28"})
            style = mpf.make_mpf_style(base_mpf_style="nightclouds", marketcolors=mc,
                                       facecolor=BG_DARK, figcolor=BG_DARK, gridcolor=BORDER)
            adds = []
            if "vwap" in data:
                adds.append(mpf.make_addplot(data["vwap"].values, color=PURPLE, width=1.3))
            if "ema_trail" in data:
                adds.append(mpf.make_addplot(data["ema_trail"].values, color=AMBER, width=1.0))
            fig, axes = mpf.plot(ohlc, type="candle", style=style, addplot=adds, volume=True,
                                 returnfig=True, figsize=(11, 5.8), tight_layout=True,
                                 datetime_format="%H:%M")
            if "orb_high" in data and not data["orb_high"].isna().all():
                axes[0].axhline(float(data["orb_high"].dropna().iloc[-1]), color=TEAL,
                                linestyle="--", linewidth=1.1)
                axes[0].axhline(float(data["orb_low"].dropna().iloc[-1]), color=AMBER,
                                linestyle="--", linewidth=1.1)
            canvas = FigureCanvasTkAgg(fig, master=self.body)
            canvas.draw()
            canvas.get_tk_widget().pack(fill="both", expand=True)
            self._fig = fig
            plt.close(fig)
            return True
        except Exception as exc:
            log.warning("Embedded chart unavailable (%s); using browser.", exc)
            return False

    def _fallback(self):
        ctk.CTkLabel(self.body,
                     text="In-app charts need matplotlib + mplfinance.\n"
                          "Open the interactive chart in your browser instead:",
                     font=F_BODY, text_color=TEXT_MUTED, justify="center").pack(pady=40)
        ctk.CTkButton(self.body, text="Open interactive chart", width=200, fg_color=BLUE,
                      hover_color=BLUE_HOVER, command=self._browser).pack()

    def _browser(self):
        try:
            import plotly.graph_objects as go
            data = self.strategy.prepare(self.df)
            data = data[data["session_date"] == data["session_date"].iloc[-1]]
            fig = go.Figure(go.Candlestick(x=data.index, open=data["open"], high=data["high"],
                                           low=data["low"], close=data["close"], name=self.symbol))
            if "vwap" in data:
                fig.add_scatter(x=data.index, y=data["vwap"], name="VWAP",
                                line=dict(color=PURPLE))
            if "ema_trail" in data:
                fig.add_scatter(x=data.index, y=data["ema_trail"], name="9-EMA",
                                line=dict(color=AMBER))
            if not data["orb_high"].isna().all():
                fig.add_hline(y=float(data["orb_high"].dropna().iloc[-1]), line_dash="dash",
                              line_color=TEAL)
                fig.add_hline(y=float(data["orb_low"].dropna().iloc[-1]), line_dash="dash",
                              line_color=AMBER)
            fig.update_layout(title=f"{self.symbol} — ORB 5-min", template="plotly_dark",
                              xaxis_rangeslider_visible=False, height=600)
            path = Path(tempfile.gettempdir()) / f"tradesentinel_{self.symbol}.html"
            fig.write_html(str(path), include_plotlyjs="cdn")
            webbrowser.open(path.as_uri())
        except Exception as exc:
            messagebox.showerror("Chart error", f"Could not render chart:\n{exc}")


# ═════════════════════════════════════════════════════════════════════
# Main application
# ═════════════════════════════════════════════════════════════════════
class TradeSentinelApp(ctk.CTk):
    def __init__(self):
        super().__init__()
        self.title(f"{Config.APP_NAME} v{Config.APP_VERSION}")
        self.geometry("1280x840")
        self.minsize(1040, 680)
        self.configure(fg_color=BG_DARK)

        # services
        self.db = Database()
        self.risk = RiskManager(db=self.db)
        self.broker = AlpacaBroker(risk=self.risk)
        self.processor = ORBProcessor(MarketData(), params_from_settings(self.db))
        self.intel = Intel()
        self.notifier = Notifier()
        self.learner = Learner(self.db)
        self.pool = ThreadPoolExecutor(max_workers=6)

        self._signals: list[dict] = []
        self._dismissed: set[str] = set()
        self._auto = True
        self._auto_job = None

        self._build()
        self.bind("<Control-r>", lambda e: self.run_scan())
        self.bind("<Control-e>", lambda e: self.execute_best())
        self.bind("<Control-w>", lambda e: self.close_all())

        self.after(300, self._connect_async)
        self.after(1200, self.run_scan)
        self._schedule_auto()
        self._tick_clock()

    # ── layout ───────────────────────────────────────────────────────
    def _build(self):
        self.grid_columnconfigure(1, weight=1)
        self.grid_rowconfigure(1, weight=1)
        self._build_header()
        self._build_sidebar()

        self.content = ctk.CTkFrame(self, fg_color=BG_DARK, corner_radius=0)
        self.content.grid(row=1, column=1, sticky="nsew")
        self.content.grid_rowconfigure(0, weight=1)
        self.content.grid_columnconfigure(0, weight=1)
        self._build_statusbar()

        self.views = {}
        self.views["Dashboard"] = self._build_dashboard()
        self.views["Congress / Whales"] = self._build_intel_view()
        self.views["Portfolio"] = self._build_portfolio_view()
        self.views["Journal"] = self._build_journal_view()
        self.views["Settings"] = self._build_settings_view()
        self.show_view("Dashboard")

    def _build_header(self):
        h = ctk.CTkFrame(self, fg_color=BG_PANEL, height=64, corner_radius=0)
        h.grid(row=0, column=0, columnspan=2, sticky="ew")
        h.grid_propagate(False)
        brand = ctk.CTkFrame(h, fg_color="transparent")
        brand.pack(side="left", padx=20, pady=8)
        ctk.CTkLabel(brand, text="◆", font=(_FAM, 22, "bold"), text_color=TEAL).pack(side="left", padx=(0, 8))
        tb = ctk.CTkFrame(brand, fg_color="transparent")
        tb.pack(side="left")
        ctk.CTkLabel(tb, text="TradeSentinel", font=F_TITLE, text_color=TEXT).pack(anchor="w")
        ctk.CTkLabel(tb, text="ORB Command Center", font=F_TINY, text_color=TEXT_MUTED).pack(anchor="w")

        cl = ctk.CTkFrame(h, fg_color="transparent")
        cl.pack(side="right", padx=20)
        self.h_equity = ctk.CTkLabel(cl, text="— —", font=F_MONO, text_color=TEXT)
        self.h_equity.pack(side="right", padx=(14, 0))
        ctk.CTkLabel(cl, text="EQUITY", font=F_LABEL, text_color=TEXT_DIM).pack(side="right", padx=(14, 4))
        self.h_mode = ctk.CTkLabel(cl, text="PAPER" if Config.ALPACA_PAPER else "LIVE", font=F_LABEL,
                                   text_color=TEAL if Config.ALPACA_PAPER else RED,
                                   fg_color=BG_ELEV, corner_radius=8, padx=10, pady=3)
        self.h_mode.pack(side="right", padx=10)
        self.h_dot = ctk.CTkLabel(cl, text="●", font=F_BODY, text_color=TEXT_DIM)
        self.h_dot.pack(side="right", padx=(10, 2))
        self.h_conn = ctk.CTkLabel(cl, text="Connecting…", font=F_SMALL, text_color=TEXT_MUTED)
        self.h_conn.pack(side="right")
        self.h_clock = ctk.CTkLabel(cl, text="", font=(_MONO, 11), text_color=TEXT_MUTED)
        self.h_clock.pack(side="right", padx=(0, 18))

    def _build_sidebar(self):
        sb = ctk.CTkFrame(self, fg_color=BG_PANEL, width=216, corner_radius=0)
        sb.grid(row=1, column=0, sticky="nsew")
        sb.grid_propagate(False)
        ctk.CTkLabel(sb, text="NAVIGATION", font=F_LABEL, text_color=TEXT_DIM).pack(
            anchor="w", padx=20, pady=(20, 8))
        self.nav = {}
        for label, icon in NAV_ITEMS:
            b = ctk.CTkButton(sb, text=f"  {icon}   {label}", anchor="w", height=42,
                              fg_color="transparent", hover_color=BG_CARD, text_color=TEXT_MUTED,
                              font=F_BODY, corner_radius=8, command=lambda i=label: self.show_view(i))
            b.pack(fill="x", padx=10, pady=2)
            self.nav[label] = b

        # ── Market Clock (your local time + US session in your time) ──
        mc = ctk.CTkFrame(sb, fg_color=BG_CARD, corner_radius=10, border_width=1,
                          border_color=BORDER)
        mc.pack(fill="x", padx=10, pady=(16, 4))
        ctk.CTkLabel(mc, text="MARKET CLOCK", font=F_LABEL, text_color=TEXT_DIM).pack(
            anchor="w", padx=12, pady=(10, 2))
        self.mc_local = ctk.CTkLabel(mc, text="—", font=(_MONO, 16, "bold"), text_color=TEXT)
        self.mc_local.pack(anchor="w", padx=12)
        self.mc_zone = ctk.CTkLabel(mc, text="", font=F_TINY, text_color=TEXT_MUTED)
        self.mc_zone.pack(anchor="w", padx=12, pady=(0, 6))

        self.mc_session = ctk.CTkLabel(mc, text="US market: —", font=F_SMALL,
                                       text_color=TEXT_MUTED)
        self.mc_session.pack(anchor="w", padx=12)
        ctk.CTkLabel(mc, text="ORB window (your time)", font=F_TINY,
                     text_color=TEXT_DIM).pack(anchor="w", padx=12, pady=(6, 0))
        self.mc_orb = ctk.CTkLabel(mc, text="—", font=F_SMALL, text_color=TEXT)
        self.mc_orb.pack(anchor="w", padx=12)
        self.mc_orb_status = ctk.CTkLabel(mc, text="", font=F_SMALL, text_color=TEAL)
        self.mc_orb_status.pack(anchor="w", padx=12, pady=(0, 10))

        # ── Today's Movers (most-active "stocks in play") ─────────────
        mv = ctk.CTkFrame(sb, fg_color=BG_CARD, corner_radius=10, border_width=1,
                          border_color=BORDER)
        mv.pack(fill="x", padx=10, pady=(4, 4))
        head = ctk.CTkFrame(mv, fg_color="transparent")
        head.pack(fill="x", padx=12, pady=(10, 2))
        ctk.CTkLabel(head, text="TODAY'S MOVERS", font=F_LABEL,
                     text_color=TEXT_DIM).pack(side="left")
        ctk.CTkButton(head, text="↻", width=24, height=22, fg_color=BG_ELEV,
                      hover_color=BORDER_LIGHT, command=self.refresh_movers).pack(side="right")
        self.movers_box = ctk.CTkFrame(mv, fg_color="transparent")
        self.movers_box.pack(fill="x", padx=8, pady=(0, 6))
        self._movers_placeholder = ctk.CTkLabel(self.movers_box, text="Tap ↻ to load",
                                                font=F_TINY, text_color=TEXT_DIM)
        self._movers_placeholder.pack(pady=6)
        self.scan_movers_btn = ctk.CTkButton(mv, text="Scan movers", height=28, fg_color=TEAL,
                                             hover_color=TEAL_HOVER, font=F_SMALL,
                                             command=self.scan_movers)
        self.scan_movers_btn.pack(fill="x", padx=10, pady=(0, 6))
        self.add_movers_btn = ctk.CTkButton(mv, text="Add to watchlist", height=28,
                                            fg_color=BG_ELEV, hover_color=BORDER_LIGHT,
                                            font=F_SMALL, command=self.add_movers_to_watchlist)
        self.add_movers_btn.pack(fill="x", padx=10, pady=(0, 10))
        self._movers: list[dict] = []

        ctk.CTkLabel(sb, text="Ctrl+R  Scan\nCtrl+E  Execute best\nCtrl+W  Close all",
                     font=F_TINY, text_color=TEXT_DIM, justify="left").pack(
            side="bottom", padx=20, pady=16, anchor="w")

    def _build_statusbar(self):
        bar = ctk.CTkFrame(self, fg_color=BG_PANEL, height=28, corner_radius=0)
        bar.grid(row=2, column=0, columnspan=2, sticky="ew")
        bar.grid_propagate(False)
        self.status = ctk.CTkLabel(bar, text="Ready.", font=F_SMALL, text_color=TEXT_MUTED)
        self.status.pack(side="left", padx=14)
        ctk.CTkLabel(bar, text=f"v{Config.APP_VERSION}", font=F_TINY,
                     text_color=TEXT_DIM).pack(side="right", padx=14)

    def set_status(self, text, color=TEXT_MUTED):
        self.status.configure(text=text, text_color=color)

    def show_view(self, name):
        for v in self.views.values():
            v.grid_forget()
        self.views[name].grid(row=0, column=0, sticky="nsew")
        for label, btn in self.nav.items():
            active = label == name
            btn.configure(fg_color=BG_CARD if active else "transparent",
                          text_color=TEAL if active else TEXT_MUTED)
        if name == "Portfolio":
            self.refresh_portfolio()
        elif name == "Journal":
            self.refresh_journal()

    # ── dashboard ────────────────────────────────────────────────────
    def _build_dashboard(self):
        f = ctk.CTkFrame(self.content, fg_color=BG_DARK)
        row = ctk.CTkFrame(f, fg_color="transparent")
        row.pack(fill="x", padx=20, pady=(20, 8))
        for i in range(5):
            row.grid_columnconfigure(i, weight=1, uniform="kpi")
        self.tiles = {}
        specs = [("equity", "Account Equity", TEAL), ("pnl", "Day P&L", GREEN),
                 ("positions", "Open Positions", BLUE), ("actionable", "Actionable", AMBER),
                 ("conf", "Avg Confidence", PURPLE)]
        for i, (key, label, accent) in enumerate(specs):
            self.tiles[key] = self._make_tile(row, i, label, accent)

        bar = ctk.CTkFrame(f, fg_color=BG_PANEL, corner_radius=12)
        bar.pack(fill="x", padx=20, pady=8)
        ctk.CTkLabel(bar, text="Live Signals", font=F_HEAD, text_color=TEXT).pack(
            side="left", padx=14, pady=12)
        self.scan_time = ctk.CTkLabel(bar, text="Not scanned yet", font=F_SMALL, text_color=TEXT_DIM)
        self.scan_time.pack(side="left", padx=8)
        ctk.CTkButton(bar, text="⛔  Close All", width=120, height=34, fg_color=RED,
                      hover_color=RED_HOVER, font=F_BODYB, command=self.close_all).pack(
            side="right", padx=(8, 14), pady=10)
        self.scan_btn = ctk.CTkButton(bar, text="▶  Run ORB Scan", width=150, height=34,
                                      fg_color=TEAL, hover_color=TEAL_HOVER, font=F_BODYB,
                                      command=self.run_scan)
        self.scan_btn.pack(side="right", padx=8, pady=10)
        attach_tooltip(self.scan_btn, "Scan the watchlist now (Ctrl+R)")
        self.best_btn = ctk.CTkButton(bar, text="⚡  Execute Best", width=150, height=34,
                                      fg_color=GREEN, hover_color="#2bdc8e", font=F_BODYB,
                                      command=self.execute_best)
        self.best_btn.pack(side="right", padx=8, pady=10)
        attach_tooltip(self.best_btn, "Place the highest-confidence signal for you (Ctrl+E)")
        self.auto_switch = ctk.CTkSwitch(bar, text="Auto", font=F_SMALL, progress_color=TEAL,
                                         command=self._toggle_auto)
        self.auto_switch.select()
        self.auto_switch.pack(side="right", padx=8)
        attach_tooltip(self.auto_switch, f"Auto-rescan every {Config.AUTO_REFRESH_SECONDS}s")
        self.test_switch = ctk.CTkSwitch(bar, text="🧪 Test", font=F_SMALL,
                                         progress_color=AMBER, command=self._toggle_test)
        if self.db.get_setting("TEST_MODE", False):
            self.test_switch.select()
        self.test_switch.pack(side="right", padx=8)
        attach_tooltip(self.test_switch,
                       "PAPER DEMO: ignores time window + filters so you can watch "
                       "trades execute anytime. Turn OFF for real trading.")

        self.signal_list = ctk.CTkScrollableFrame(f, fg_color="transparent",
                                                  scrollbar_button_color=BORDER_LIGHT)
        self.signal_list.pack(fill="both", expand=True, padx=14, pady=(0, 8))
        self._placeholder("Click  ▶ Run ORB Scan  to scan your watchlist.")
        return f

    def _make_tile(self, parent, col, label, accent):
        card = ctk.CTkFrame(parent, fg_color=BG_CARD, corner_radius=12, border_width=1,
                            border_color=BORDER)
        card.grid(row=0, column=col, sticky="nsew", padx=(0 if col == 0 else 8, 0))
        ctk.CTkFrame(card, fg_color=accent, height=3, corner_radius=2).pack(fill="x", padx=2, pady=(2, 0))
        inner = ctk.CTkFrame(card, fg_color="transparent")
        inner.pack(fill="both", expand=True, padx=14, pady=14)
        ctk.CTkLabel(inner, text=label.upper(), font=F_LABEL, text_color=TEXT_MUTED).pack(anchor="w")
        value = ctk.CTkLabel(inner, text="—", font=F_MONO_LG, text_color=TEXT)
        value.pack(anchor="w", pady=(4, 0))
        sub = ctk.CTkLabel(inner, text="", font=F_SMALL, text_color=TEXT_DIM)
        sub.pack(anchor="w")
        _hover(card, BG_CARD, BG_CARD_HOVER)
        return {"value": value, "sub": sub}

    def _placeholder(self, text):
        for c in self.signal_list.winfo_children():
            c.destroy()
        ctk.CTkLabel(self.signal_list, text=text, font=F_BODY, text_color=TEXT_MUTED).pack(pady=48)

    def _render_signals(self, signals):
        self._signals = signals
        for c in self.signal_list.winfo_children():
            c.destroy()
        visible = [s for s in signals if s.get("symbol") not in self._dismissed]
        actionable = [s for s in visible if s.get("action") in ("long", "short")]
        watch = [s for s in visible if s.get("action") not in ("long", "short")]

        self.tiles["actionable"]["value"].configure(text=str(len(actionable)))
        if actionable:
            avg = sum(s.get("confidence", 0) for s in actionable) / len(actionable)
            self.tiles["conf"]["value"].configure(text=f"{avg:.0f}", text_color=conf_color(avg))
        else:
            self.tiles["conf"]["value"].configure(text="—", text_color=TEXT_MUTED)
        self.scan_time.configure(text=f"Last scan {datetime.now().strftime('%H:%M:%S')}")

        if not actionable and not watch:
            self._placeholder("No signals match your filters right now.")
            return
        if actionable:
            ctk.CTkLabel(self.signal_list, text=f"ACTIONABLE · {len(actionable)}", font=F_LABEL,
                         text_color=TEAL).pack(anchor="w", pady=(8, 4))
            for s in actionable:
                self._signal_card(s)
        if watch:
            ctk.CTkLabel(self.signal_list, text=f"WATCHING · {len(watch)}", font=F_LABEL,
                         text_color=TEXT_MUTED).pack(anchor="w", pady=(14, 4))
            for s in watch[:15]:
                self._signal_card(s)

    def _signal_card(self, signal):
        action = signal.get("action")
        acc = action_color(action)
        conf = float(signal.get("confidence", 0) or 0)
        card = ctk.CTkFrame(self.signal_list, fg_color=BG_CARD, corner_radius=12,
                            border_width=1, border_color=BORDER)
        card.pack(fill="x", pady=5)
        _hover(card, BG_CARD, BG_CARD_HOVER)
        ctk.CTkFrame(card, fg_color=acc, width=5, corner_radius=3).pack(side="left", fill="y",
                                                                        padx=(6, 0), pady=10)
        body = ctk.CTkFrame(card, fg_color="transparent")
        body.pack(side="left", fill="both", expand=True, padx=14, pady=14)

        top = ctk.CTkFrame(body, fg_color="transparent")
        top.pack(fill="x")
        ctk.CTkLabel(top, text=signal.get("symbol", "?"), font=F_HEAD, text_color=TEXT).pack(side="left")
        ctk.CTkLabel(top, text=f"  {(action or 'watch').upper()}  ", font=F_LABEL, text_color=acc,
                     fg_color=BG_ELEV, corner_radius=8).pack(side="left", padx=8)
        ctk.CTkLabel(top, text=f"{conf:.0f}%", font=F_SUB, text_color=conf_color(conf)).pack(side="right")
        conf_lbl = ctk.CTkLabel(top, text="CONF", font=F_TINY, text_color=TEXT_DIM)
        conf_lbl.pack(side="right", padx=(0, 6))
        attach_tooltip(conf_lbl, "Combined ORB + intel conviction score (0-100)")

        levels = ctk.CTkFrame(body, fg_color="transparent")
        levels.pack(fill="x", pady=(8, 2))
        self._stat(levels, "ENTRY", fmt_price(signal.get("entry")), TEXT)
        self._stat(levels, "STOP", fmt_price(signal.get("stop")), RED)
        self._stat(levels, "TARGET", fmt_price(signal.get("tp1")), TEAL)
        self._stat(levels, "QTY", str(signal.get("qty") or "—"), TEXT)
        self._stat(levels, "R:R", str(signal.get("rr") or "—"), AMBER)

        for text, color in [(" ".join(signal.get("boosters") or []), TEAL),
                            (" ".join(signal.get("warnings") or []), AMBER)]:
            if text:
                prefix = "▲ " if color == TEAL else "⚠ "
                ctk.CTkLabel(body, text=prefix + text, font=F_SMALL, text_color=color,
                             anchor="w", wraplength=560, justify="left").pack(fill="x", pady=(2, 0))
        ctk.CTkLabel(body, text=signal.get("reason", ""), font=F_SMALL, text_color=TEXT_MUTED,
                     anchor="w", wraplength=560, justify="left").pack(fill="x", pady=(2, 8))

        if action in ("long", "short"):
            btns = ctk.CTkFrame(body, fg_color="transparent")
            btns.pack(fill="x")
            exec_btn = ctk.CTkButton(btns, text="Review & Execute", width=160, height=34, fg_color=acc,
                                     hover_color=TEAL_HOVER if action == "long" else RED_HOVER, font=F_BODYB,
                                     command=lambda s=signal: self.open_execute(s))
            exec_btn.pack(side="left")
            attach_tooltip(exec_btn, "Open the order ticket with full risk impact")
            chart_btn = ctk.CTkButton(btns, text="📈 Chart", width=90, height=34, fg_color=BG_ELEV,
                                      hover_color=BORDER_LIGHT, command=lambda s=signal: self.open_chart(s))
            chart_btn.pack(side="left", padx=8)
            attach_tooltip(chart_btn, "Candles + ORB + VWAP + EMA")
            ctk.CTkButton(btns, text="Dismiss", width=90, height=34, fg_color="transparent",
                          hover_color=BG_ELEV, text_color=TEXT_MUTED, border_width=1,
                          border_color=BORDER,
                          command=lambda s=signal: self._dismiss(s)).pack(side="left")

    def _stat(self, parent, label, value, color):
        cell = ctk.CTkFrame(parent, fg_color="transparent")
        cell.pack(side="left", expand=True, fill="x")
        ctk.CTkLabel(cell, text=label, font=F_TINY, text_color=TEXT_DIM).pack(anchor="w")
        ctk.CTkLabel(cell, text=value, font=F_MONO, text_color=color).pack(anchor="w")

    def _dismiss(self, signal):
        self._dismissed.add(signal.get("symbol"))
        self._render_signals(self._signals)

    # ── intel / portfolio / journal / settings ───────────────────────
    def _build_intel_view(self):
        f = ctk.CTkFrame(self.content, fg_color=BG_DARK)
        head = ctk.CTkFrame(f, fg_color="transparent")
        head.pack(fill="x", padx=20, pady=(20, 8))
        ctk.CTkLabel(head, text="Congress & Whale Intel", font=F_TITLE, text_color=TEXT).pack(side="left")
        ctk.CTkButton(head, text="↻  Fetch latest", width=140, height=34, fg_color=TEAL,
                      hover_color=TEAL_HOVER, font=F_BODYB, command=self.refresh_intel).pack(side="right")
        self.intel_list = ctk.CTkScrollableFrame(f, fg_color="transparent")
        self.intel_list.pack(fill="both", expand=True, padx=14, pady=8)
        ctk.CTkLabel(self.intel_list, text="Add QUIVER / UNUSUAL_WHALES keys in .env, then fetch.",
                     font=F_BODY, text_color=TEXT_MUTED).pack(pady=40)
        return f

    def _build_portfolio_view(self):
        f = ctk.CTkFrame(self.content, fg_color=BG_DARK)
        head = ctk.CTkFrame(f, fg_color="transparent")
        head.pack(fill="x", padx=20, pady=(20, 8))
        ctk.CTkLabel(head, text="Portfolio", font=F_TITLE, text_color=TEXT).pack(side="left")
        ctk.CTkButton(head, text="↻  Refresh", width=120, height=34, fg_color=TEAL,
                      hover_color=TEAL_HOVER, font=F_BODYB, command=self.refresh_portfolio).pack(side="right")
        self.portfolio_summary = ctk.CTkLabel(f, text="", font=F_HEAD, text_color=TEXT)
        self.portfolio_summary.pack(anchor="w", padx=20, pady=(0, 4))
        self.portfolio_list = ctk.CTkScrollableFrame(f, fg_color="transparent")
        self.portfolio_list.pack(fill="both", expand=True, padx=14, pady=8)
        return f

    def _build_journal_view(self):
        f = ctk.CTkFrame(self.content, fg_color=BG_DARK)
        ctk.CTkLabel(f, text="Journal & Learning", font=F_TITLE, text_color=TEXT).pack(
            anchor="w", padx=20, pady=(20, 4))
        top = ctk.CTkFrame(f, fg_color="transparent")
        top.pack(fill="x", padx=16, pady=8)

        form = ctk.CTkFrame(top, fg_color=BG_PANEL, corner_radius=12)
        form.pack(side="left", fill="both", expand=True, padx=(0, 8))
        ctk.CTkLabel(form, text="Log a closed trade", font=F_HEAD, text_color=TEXT).pack(
            anchor="w", padx=14, pady=(12, 8))
        self.j_symbol = self._labeled_entry(form, "Symbol")
        self.j_outcome = self._labeled_menu(form, "Outcome", OUTCOMES)
        self.j_mistake = self._labeled_menu(form, "Mistake category", MISTAKE_CATEGORIES)
        self.j_rvol = self._labeled_entry(form, "RVOL at entry (optional)")
        self.j_plan = ctk.CTkCheckBox(form, text="Followed plan")
        self.j_plan.select()
        self.j_plan.pack(anchor="w", padx=14, pady=6)
        ctk.CTkLabel(form, text="Notes", font=F_SMALL, text_color=TEXT_MUTED).pack(anchor="w", padx=14)
        self.j_notes = ctk.CTkTextbox(form, height=70)
        self.j_notes.pack(fill="x", padx=14, pady=(0, 8))
        ctk.CTkButton(form, text="Save entry", fg_color=BLUE, hover_color=BLUE_HOVER,
                      command=self._save_journal).pack(anchor="e", padx=14, pady=(0, 12))

        box = ctk.CTkFrame(top, fg_color=BG_PANEL, corner_radius=12)
        box.pack(side="left", fill="both", expand=True, padx=(8, 0))
        ctk.CTkLabel(box, text="Suggestions", font=F_HEAD, text_color=TEXT).pack(
            anchor="w", padx=14, pady=(12, 8))
        self.suggestions = ctk.CTkScrollableFrame(box, fg_color="transparent")
        self.suggestions.pack(fill="both", expand=True, padx=8, pady=(0, 10))

        bottom = ctk.CTkFrame(f, fg_color=BG_PANEL, corner_radius=12)
        bottom.pack(fill="both", expand=True, padx=16, pady=(4, 16))
        barf = ctk.CTkFrame(bottom, fg_color="transparent")
        barf.pack(fill="x", padx=14, pady=(10, 0))
        ctk.CTkLabel(barf, text="Recent entries", font=F_HEAD, text_color=TEXT).pack(side="left")
        ctk.CTkButton(barf, text="Export CSV", width=110, fg_color=BORDER, hover_color=BORDER_LIGHT,
                      command=self._export_csv).pack(side="right")
        self.entries_list = ctk.CTkScrollableFrame(bottom, fg_color="transparent")
        self.entries_list.pack(fill="both", expand=True, padx=8, pady=8)
        return f

    def _build_settings_view(self):
        f = ctk.CTkScrollableFrame(self.content, fg_color=BG_DARK)
        ctk.CTkLabel(f, text="Settings", font=F_TITLE, text_color=TEXT).pack(
            anchor="w", padx=8, pady=(20, 4))
        ctk.CTkLabel(f, text="Tweak ORB parameters — saved and applied on the next scan.",
                     font=F_SMALL, text_color=TEXT_MUTED).pack(anchor="w", padx=8, pady=(0, 12))
        self.setting_widgets = {}
        editable = {
            "RVOL_MIN": ("Min Relative Volume", Config.RVOL_MIN),
            "RVOL_LOOKBACK_DAYS": ("RVOL lookback (days)", Config.RVOL_LOOKBACK_DAYS),
            "MIN_RR": ("Min Reward:Risk", Config.MIN_RR),
            "TP1_RANGE_MULT": ("T1 range multiplier", Config.TP1_RANGE_MULT),
            "TP1_CLOSE_PCT": ("T1 close %", Config.TP1_CLOSE_PCT),
            "TRAIL_EMA_PERIOD": ("Trailing EMA period", Config.TRAIL_EMA_PERIOD),
            "ORB_DURATION_MINS": ("ORB duration (mins)", Config.ORB_DURATION_MINS),
            "RISK_PER_TRADE": ("Risk per trade (e.g. 0.01)", Config.RISK_PER_TRADE),
            "MAX_DAILY_LOSS_PCT": ("Max daily loss (e.g. 0.05)", Config.MAX_DAILY_LOSS_PCT),
        }
        for key, (label, value) in editable.items():
            stored = self.db.get_setting(key, value)
            row = ctk.CTkFrame(f, fg_color=BG_PANEL, corner_radius=8)
            row.pack(fill="x", padx=8, pady=3)
            ctk.CTkLabel(row, text=label, font=F_BODY, text_color=TEXT, width=260,
                         anchor="w").pack(side="left", padx=14, pady=8)
            entry = ctk.CTkEntry(row, width=120, fg_color=BG_INPUT, border_color=BORDER)
            entry.insert(0, str(stored))
            entry.pack(side="right", padx=14)
            self.setting_widgets[key] = entry

        wl = ctk.CTkFrame(f, fg_color=BG_PANEL, corner_radius=8)
        wl.pack(fill="x", padx=8, pady=3)
        ctk.CTkLabel(wl, text="Watchlist (comma-separated)", font=F_BODY, text_color=TEXT).pack(
            anchor="w", padx=14, pady=(8, 0))
        self.wl_entry = ctk.CTkEntry(wl, fg_color=BG_INPUT, border_color=BORDER)
        self.wl_entry.insert(0, ",".join(self.db.get_setting("WATCHLIST", Config.WATCHLIST)))
        self.wl_entry.pack(fill="x", padx=14, pady=8)
        ctk.CTkButton(f, text="Save settings", fg_color=GREEN, hover_color="#2bdc8e",
                      font=F_BODYB, command=self._save_settings).pack(anchor="e", padx=8, pady=12)
        self.settings_status = ctk.CTkLabel(f, text="", font=F_SMALL, text_color=TEAL)
        self.settings_status.pack(anchor="e", padx=8)
        return f

    def _labeled_entry(self, parent, label):
        ctk.CTkLabel(parent, text=label, font=F_SMALL, text_color=TEXT_MUTED).pack(anchor="w", padx=14)
        e = ctk.CTkEntry(parent)
        e.pack(fill="x", padx=14, pady=(0, 6))
        return e

    def _labeled_menu(self, parent, label, values):
        ctk.CTkLabel(parent, text=label, font=F_SMALL, text_color=TEXT_MUTED).pack(anchor="w", padx=14)
        m = ctk.CTkOptionMenu(parent, values=values)
        m.pack(fill="x", padx=14, pady=(0, 6))
        return m

    # ── live clock + auto refresh ─────────────────────────────────────
    def _tick_clock(self):
        ny = now_ny()
        session = "OPEN" if is_market_open(ny) else "CLOSED"
        self.h_clock.configure(text=f"{ny.strftime('%H:%M:%S')} ET  •  {session}",
                               text_color=GREEN if session == "OPEN" else TEXT_DIM)
        self._update_market_clock()
        self.after(1000, self._tick_clock)

    def _update_market_clock(self):
        try:
            info = market_clock_info()
        except Exception:
            return
        self.mc_local.configure(text=info["local_time"])
        self.mc_zone.configure(text=f"{info['local_day']} · {info['local_zone']} (your time)")
        open_now = info["session"] == "OPEN"
        self.mc_session.configure(
            text=f"US market: {info['session']}   ({info['mkt_window']})",
            text_color=GREEN if open_now else TEXT_MUTED)
        self.mc_orb.configure(text=info["orb_window"])
        live = info["orb_status"] == "LIVE NOW"
        self.mc_orb_status.configure(
            text=("● " + info["orb_status"]) if live else info["orb_status"],
            text_color=GREEN if live else TEXT_DIM)

    # ── Today's Movers ────────────────────────────────────────────────
    def refresh_movers(self):
        self.set_status("Fetching today's movers…")

        def work():
            movers = self.processor.market.get_top_movers(limit=10)
            self.after(0, lambda: self._render_movers(movers))
        self.pool.submit(work)

    def _render_movers(self, movers):
        self._movers = movers or []
        for c in self.movers_box.winfo_children():
            c.destroy()
        if not self._movers:
            ctk.CTkLabel(self.movers_box,
                         text="No data (market closed\nor add Alpaca keys).",
                         font=F_TINY, text_color=TEXT_DIM, justify="center").pack(pady=6)
            self.set_status("No movers available right now.", AMBER)
            return
        for m in self._movers:
            row = ctk.CTkFrame(self.movers_box, fg_color="transparent")
            row.pack(fill="x", pady=1)
            ctk.CTkLabel(row, text=m["symbol"], font=(_MONO, 11, "bold"),
                         text_color=TEXT).pack(side="left", padx=(4, 0))
            chg = m.get("change_pct")
            if chg is not None:
                ctk.CTkLabel(row, text=f"{chg:+.1f}%", font=(_MONO, 10),
                             text_color=GREEN if chg >= 0 else RED).pack(side="right", padx=(0, 4))
        self.set_status(f"Loaded {len(self._movers)} movers.", TEAL)

    def scan_movers(self):
        if not self._movers:
            self.set_status("Load movers first (tap ↻).", AMBER)
            self.refresh_movers()
            return
        symbols = [m["symbol"] for m in self._movers]
        self.scan_btn.configure(state="disabled", text="Scanning…")
        self.set_status(f"Scanning {len(symbols)} movers…")

        def work():
            try:
                orb = self.processor.process_watchlist(symbols)
                congress = self.intel.fetch_congress()
                whale = self.intel.fetch_whales(symbols)
                signals = self.intel.combine(orb, congress, whale)
            except Exception as exc:
                log.error("Mover scan failed: %s", exc)
                signals = []
            self.after(0, lambda: self._on_scan(signals))
        self.pool.submit(work)

    def add_movers_to_watchlist(self):
        if not self._movers:
            self.set_status("Load movers first (tap ↻).", AMBER)
            return
        current = list(Config.WATCHLIST)
        added = [m["symbol"] for m in self._movers if m["symbol"] not in current]
        if not added:
            self.set_status("Movers already in your watchlist.", TEXT_MUTED)
            return
        Config.WATCHLIST = current + added
        self.db.set_setting("WATCHLIST", Config.WATCHLIST)
        self.set_status(f"Added {len(added)} movers to watchlist: {', '.join(added)}", TEAL)

    def _toggle_auto(self):
        self._auto = bool(self.auto_switch.get())
        self.set_status(f"Auto-refresh {'on' if self._auto else 'paused'}.",
                        TEAL if self._auto else AMBER)

    def _toggle_test(self):
        on = bool(self.test_switch.get())
        self.db.set_setting("TEST_MODE", on)
        self.processor.update_params(params_from_settings(self.db))
        if on:
            self.set_status("🧪 TEST MODE ON — paper demo, filters bypassed. Run a scan.", AMBER)
            messagebox.showinfo(
                "Test Mode ON",
                "Test Mode lets you watch trades execute anytime on PAPER.\n\n"
                "It ignores the market-hours window and the entry filters, so the "
                "signals you see are NOT real setups — they're just for trying the "
                "execute → order → journal flow.\n\n"
                "Turn it OFF before trading your real strategy.")
        else:
            self.set_status("Test Mode OFF — real filtered strategy active.", TEAL)
        # Re-scan so the change takes effect immediately.
        self.run_scan()

    def _schedule_auto(self):
        self._auto_job = self.after(max(15, Config.AUTO_REFRESH_SECONDS) * 1000, self._auto_tick)

    def _auto_tick(self):
        if self._auto:
            self.run_scan()
            self._connect_async()
        self._schedule_auto()

    # ── broker connection ─────────────────────────────────────────────
    def _connect_async(self):
        def work():
            connected = self.broker.connect()
            snap = self.broker.get_account() if connected else None
            positions = self.broker.get_positions() if connected else []
            if snap:
                Config.ACCOUNT_SIZE = snap.equity
            day_pnl = self.db.daily_realized_pnl()
            self.after(0, lambda: self._on_account(snap, positions, day_pnl))
        self.pool.submit(work)

    def _on_account(self, snap, positions, day_pnl):
        if snap is not None:
            self.h_dot.configure(text_color=GREEN)
            self.h_conn.configure(text=f"Alpaca · {'PAPER' if snap.is_paper else 'LIVE'}",
                                  text_color=TEXT)
            self.h_equity.configure(text=fmt_money(snap.equity))
            self.tiles["equity"]["value"].configure(text=fmt_money(snap.equity), text_color=TEXT)
            self.tiles["equity"]["sub"].configure(text=f"BP {fmt_money(snap.buying_power)}")
        else:
            self.h_dot.configure(text_color=RED)
            self.h_conn.configure(text="Not connected", text_color=TEXT_MUTED)
            self.tiles["equity"]["value"].configure(text="Offline", text_color=AMBER)
            self.tiles["equity"]["sub"].configure(text="Add Alpaca keys in .env")
        self.tiles["pnl"]["value"].configure(text=fmt_money(day_pnl), text_color=pnl_color(day_pnl))
        self.tiles["pnl"]["sub"].configure(
            text="⚠ HALTED" if self.risk.trading_halted else "Realized today")
        self.tiles["positions"]["value"].configure(text=str(len(positions)))

    # ── scan ──────────────────────────────────────────────────────────
    def run_scan(self):
        self.scan_btn.configure(state="disabled", text="Scanning…")
        self.set_status("Scanning watchlist…")

        def work():
            try:
                orb = self.processor.process_watchlist(Config.WATCHLIST)
                congress = self.intel.fetch_congress()
                whale = self.intel.fetch_whales(Config.WATCHLIST)
                signals = self.intel.combine(orb, congress, whale)
            except Exception as exc:
                log.error("Scan failed: %s", exc)
                signals = []
            self.after(0, lambda: self._on_scan(signals))
        self.pool.submit(work)

    def _on_scan(self, signals):
        self.scan_btn.configure(state="normal", text="▶  Run ORB Scan")
        self._render_signals(signals)
        actionable = sum(1 for s in signals if s.get("action") in ("long", "short"))
        self.set_status(f"Scan complete · {actionable} actionable / {len(signals)} scanned.",
                        TEAL if actionable else TEXT_MUTED)
        for s in signals:
            if s.get("action") in ("long", "short") and s.get("confidence", 0) >= 60:
                self.notifier.alert_signal(s)
                break

    def execute_best(self):
        """One-click: place the highest-confidence actionable signal (after a
        quick confirm) using the entry/stop/target/size the app calculated."""
        candidates = [s for s in self._signals
                      if s.get("action") in ("long", "short")
                      and s.get("symbol") not in self._dismissed]
        if not candidates:
            self.set_status("No actionable signal yet — run an ORB scan first.", AMBER)
            messagebox.showinfo("Nothing to execute",
                                "There's no actionable signal right now.\n"
                                "Click ▶ Run ORB Scan, then try again.")
            return
        best = max(candidates, key=lambda s: s.get("confidence", 0))

        acct = self.broker.get_account()
        equity = acct.equity if acct else Config.ACCOUNT_SIZE
        entry = best.get("entry") or 0.0
        stop = best.get("stop") or 0.0
        qty = int(best.get("qty") or 0)
        risk_d = abs(entry - stop) * qty
        risk_pct = (risk_d / equity * 100.0) if equity > 0 else 0.0

        summary = (
            f"{best['action'].upper()}  {best['symbol']}     "
            f"(confidence {best.get('confidence', 0):.0f}%)\n\n"
            f"Entry ~ {fmt_price(entry)}     Stop {fmt_price(stop)}     "
            f"Target {fmt_price(best.get('tp1'))}\n"
            f"Quantity: {qty} shares\n"
            f"Risk: {fmt_money(risk_d)}  ({risk_pct:.2f}% of equity)\n\n"
            f"Place this {'PAPER' if Config.ALPACA_PAPER else 'LIVE'} order now?"
        )
        if messagebox.askyesno("Execute best signal", summary):
            self._submit(best)

    # ── execute ────────────────────────────────────────────────────────
    def open_execute(self, signal):
        acct = self.broker.get_account()
        equity = acct.equity if acct else Config.ACCOUNT_SIZE
        ExecuteModal(self, signal, equity, Config.ALPACA_PAPER, self._submit)

    def _submit(self, signal):
        self.set_status(f"Submitting {signal.get('action')} {signal.get('symbol')}…")

        def work():
            result = self.broker.submit_bracket_order(
                symbol=signal["symbol"], side=signal["action"], qty=int(signal["qty"]),
                entry=float(signal["entry"]), stop=float(signal["stop"]),
                take_profit=float(signal["tp1"]))
            self.after(0, lambda: self._on_order(signal, result))
        self.pool.submit(work)

    def _on_order(self, signal, result):
        if result.accepted:
            self.db.insert_trade({
                "symbol": signal["symbol"], "side": signal["action"], "qty": int(signal["qty"]),
                "entry_price": signal.get("entry"), "stop_price": signal.get("stop"),
                "tp1_price": signal.get("tp1"), "rr": signal.get("rr"),
                "confidence": signal.get("confidence"), "broker_order_id": result.order_id,
                "is_paper": Config.ALPACA_PAPER, "reason": signal.get("reason")})
            self.notifier.notify("Order accepted", f"{signal['action'].upper()} {signal['symbol']}")
            self.set_status(f"Order accepted · {signal['symbol']}", TEAL)
        else:
            self.set_status(f"Order rejected · {result.message}", RED)
            messagebox.showwarning("Order rejected", result.message)

    def close_all(self):
        if not messagebox.askyesno("Emergency Close All",
                                   "Flatten ALL positions and halt trading?"):
            return
        self.set_status("Closing all positions…", RED)

        def work():
            ok = self.broker.close_all()
            self.after(0, lambda: (self.set_status(
                "All positions closed." if ok else "Close-all failed (see logs).",
                AMBER if ok else RED), self.refresh_portfolio()))
        self.pool.submit(work)

    # ── charts ──────────────────────────────────────────────────────────
    def open_chart(self, signal):
        symbol = signal.get("symbol")
        if not symbol:
            return
        self.set_status(f"Loading chart for {symbol}…")

        def work():
            days = max(25, self.processor.strategy.p.rvol_lookback_days + 5)
            df = self.processor.market.get_intraday_bars(symbol, days_back=days)
            self.after(0, lambda: self._show_chart(symbol, df))
        self.pool.submit(work)

    def _show_chart(self, symbol, df):
        if df is None or df.empty:
            messagebox.showwarning("No data", f"No market data available for {symbol}.")
            self.set_status(f"No data for {symbol}.", AMBER)
            return
        ChartWindow(self, symbol, df, self.processor.strategy)
        self.set_status(f"Chart opened · {symbol}", TEXT_MUTED)

    # ── portfolio ─────────────────────────────────────────────────────
    def refresh_portfolio(self):
        self.set_status("Refreshing positions…")

        def work():
            positions = self.broker.get_positions()
            acct = self.broker.get_account()
            self.after(0, lambda: self._render_portfolio(positions, acct))
        self.pool.submit(work)

    def _render_portfolio(self, positions, acct):
        for c in self.portfolio_list.winfo_children():
            c.destroy()
        if acct:
            self.portfolio_summary.configure(
                text=f"Equity {fmt_money(acct.equity)}     "
                     f"Day P&L {fmt_money(self.db.daily_realized_pnl())}     "
                     f"Positions {len(positions)}")
        if not positions:
            ctk.CTkLabel(self.portfolio_list, text="No open positions.", font=F_BODY,
                         text_color=TEXT_MUTED).pack(pady=30)
            self.set_status("Positions refreshed · flat.", TEXT_MUTED)
            return
        for p in positions:
            row = ctk.CTkFrame(self.portfolio_list, fg_color=BG_CARD, corner_radius=8,
                               border_width=1, border_color=BORDER)
            row.pack(fill="x", pady=4)
            ctk.CTkLabel(row, text=p["symbol"], font=F_SUB, text_color=TEXT).pack(
                side="left", padx=14, pady=10)
            ctk.CTkLabel(row, text=f"{p['side'].upper()} ×{p['qty']:.0f}", font=F_SMALL,
                         text_color=action_color(p["side"])).pack(side="left")
            ctk.CTkLabel(row, text=f"{fmt_money(p['unrealized_pl'])} ({p['unrealized_plpc']:.1f}%)",
                         font=F_MONO, text_color=pnl_color(p["unrealized_pl"])).pack(side="left", padx=20)
            ctk.CTkLabel(row, text=f"@ {fmt_price(p['avg_entry'])}", font=(_MONO, 11),
                         text_color=TEXT_MUTED).pack(side="right", padx=14)
            ctk.CTkButton(row, text="Close", width=70, height=30, fg_color=RED,
                          hover_color=RED_HOVER,
                          command=lambda s=p["symbol"]: self._close_one(s)).pack(side="right", padx=8)
        self.set_status(f"Positions refreshed · {len(positions)} open.", TEXT_MUTED)

    def _close_one(self, symbol):
        if not messagebox.askyesno("Close position", f"Close your {symbol} position?"):
            return
        self.pool.submit(self.broker.close_position, symbol)
        self.set_status(f"Closing {symbol}…", AMBER)
        self.after(1500, self.refresh_portfolio)

    # ── intel ──────────────────────────────────────────────────────────
    def refresh_intel(self):
        self.set_status("Fetching intel…")

        def work():
            congress = self.intel.fetch_congress()
            whale = self.intel.fetch_whales(Config.WATCHLIST)
            self.after(0, lambda: self._render_intel(congress, whale))
        self.pool.submit(work)

    def _render_intel(self, congress, whale):
        for c in self.intel_list.winfo_children():
            c.destroy()
        if not congress and not whale:
            ctk.CTkLabel(self.intel_list, text="No intel available (add API keys in .env).",
                         font=F_BODY, text_color=TEXT_MUTED).pack(pady=30)
            self.set_status("No intel (configure API keys).", AMBER)
            return
        for title, data, color in [("CONGRESS", congress, TEAL), ("WHALE FLOW", whale, BLUE)]:
            if not data:
                continue
            ctk.CTkLabel(self.intel_list, text=title, font=F_LABEL, text_color=color).pack(
                anchor="w", pady=(10, 2))
            for ticker, d in sorted(data.items(), key=lambda kv: kv[1]["score"], reverse=True):
                row = ctk.CTkFrame(self.intel_list, fg_color=BG_CARD, corner_radius=8,
                                   border_width=1, border_color=BORDER)
                row.pack(fill="x", pady=3)
                ctk.CTkLabel(row, text=ticker, font=F_SUB, text_color=TEXT).pack(
                    side="left", padx=14, pady=9)
                ctk.CTkLabel(row, text=d["bias"].upper(), font=F_LABEL,
                             text_color=bias_color(d["bias"])).pack(side="left")
                ctk.CTkLabel(row, text=f"{d['score']:.0f}", font=F_MONO,
                             text_color=bias_color(d["bias"])).pack(side="right", padx=14)
                ctk.CTkLabel(row, text=d["notes"], font=F_SMALL, text_color=TEXT_MUTED).pack(
                    side="right", padx=8)
        self.set_status("Intel updated.", TEAL)

    # ── journal ─────────────────────────────────────────────────────────
    def _save_journal(self):
        symbol = self.j_symbol.get().strip().upper()
        if not symbol:
            return
        rvol_raw = self.j_rvol.get().strip()
        try:
            rvol = float(rvol_raw) if rvol_raw else None
        except ValueError:
            rvol = None
        self.learner.log_trade_review(
            trade_id=None, symbol=symbol, outcome=self.j_outcome.get(),
            mistake_category=self.j_mistake.get(), rvol=rvol,
            followed_plan=bool(self.j_plan.get()), notes=self.j_notes.get("1.0", "end").strip())
        self.j_symbol.delete(0, "end")
        self.j_rvol.delete(0, "end")
        self.j_notes.delete("1.0", "end")
        self.refresh_journal()
        self.set_status(f"Journaled {symbol}.", TEAL)

    def _export_csv(self):
        path = filedialog.asksaveasfilename(defaultextension=".csv",
                                            filetypes=[("CSV", "*.csv")],
                                            initialfile="tradesentinel_journal.csv")
        if not path:
            return
        import csv
        rows = [dict(r) for r in self.db.get_journal_entries(limit=5000)]
        try:
            with open(path, "w", newline="", encoding="utf-8") as fh:
                if rows:
                    writer = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
                    writer.writeheader()
                    writer.writerows(rows)
            self.set_status(f"Exported {len(rows)} entries.", TEAL)
        except OSError as exc:
            messagebox.showerror("Export failed", str(exc))

    def refresh_journal(self):
        for c in self.suggestions.winfo_children():
            c.destroy()
        for s in self.learner.generate_suggestions():
            color = {"info": TEAL, "warning": AMBER, "critical": RED}.get(s.severity, TEXT)
            card = ctk.CTkFrame(self.suggestions, fg_color=BG_CARD, corner_radius=8)
            card.pack(fill="x", pady=4)
            ctk.CTkLabel(card, text=s.title, font=F_BODY, text_color=color).pack(
                anchor="w", padx=10, pady=(6, 0))
            ctk.CTkLabel(card, text=s.detail, font=F_SMALL, text_color=TEXT_MUTED,
                         wraplength=320, justify="left").pack(anchor="w", padx=10, pady=(0, 6))

        for c in self.entries_list.winfo_children():
            c.destroy()
        entries = [dict(r) for r in self.db.get_journal_entries(limit=100)]
        if not entries:
            ctk.CTkLabel(self.entries_list, text="No journal entries yet.", font=F_BODY,
                         text_color=TEXT_MUTED).pack(pady=20)
            return
        for e in entries:
            color = GREEN if e.get("outcome") == "win" else RED if e.get("outcome") == "loss" else TEXT_MUTED
            row = ctk.CTkFrame(self.entries_list, fg_color=BG_CARD, corner_radius=8)
            row.pack(fill="x", pady=3)
            ctk.CTkLabel(row, text=f"{e.get('symbol', '?')}  •  {e.get('outcome', '')}",
                         font=F_BODY, text_color=color).pack(side="left", padx=10, pady=6)
            ctk.CTkLabel(row, text=f"{e.get('mistake_category', '')}  •  {str(e.get('created_at', ''))[:16]}",
                         font=F_SMALL, text_color=TEXT_MUTED).pack(side="right", padx=10)

    # ── settings ────────────────────────────────────────────────────────
    def _save_settings(self):
        for key, widget in self.setting_widgets.items():
            raw = widget.get().strip()
            try:
                value = float(raw) if "." in raw else int(raw)
            except ValueError:
                value = raw
            self.db.set_setting(key, value)
            setattr(Config, key, value)
        watchlist = [s.strip().upper() for s in self.wl_entry.get().split(",") if s.strip()]
        if watchlist:
            self.db.set_setting("WATCHLIST", watchlist)
            Config.WATCHLIST = watchlist
        self.processor.update_params(params_from_settings(self.db))
        self.settings_status.configure(text="Saved ✓  (applies to next scan)")
        self.set_status("Settings saved.", TEAL)

    # ── shutdown ────────────────────────────────────────────────────────
    def on_close(self):
        if self._auto_job:
            self.after_cancel(self._auto_job)
        self.pool.shutdown(wait=False)
        self.db.close()
        self.destroy()
