# TradeSentinel (compact edition)

The same TradeSentinel you designed — full ORB strategy, dashboard, paper
trading, Congress/whale intel, journal, learning suggestions, charts and
alerts — packed into **5 Python files** instead of 38.

```
tradesentinel-simple/
├── main.py            # you run this
├── config.py          # settings & API keys
├── orb.py             # the ORB 5-min strategy engine
├── backend.py         # data, broker, risk, intel, alerts, journal
├── app.py             # the whole CustomTkinter interface
├── test_orb.py        # optional: validate the strategy
├── requirements.txt
└── .env.example
```

Nothing was removed vs. the multi-file version — it's the same features, just
fewer files to manage.

---

## Getting it running (step by step)

**1. Install Python 3.11+** (from python.org). On Linux also run
`sudo apt install python3-tk`.

**2. Open a terminal in this folder and create a virtual environment:**
```bash
python -m venv .venv
# Windows:
.venv\Scripts\activate
# macOS / Linux:
source .venv/bin/activate
```

**3. Install the libraries:**
```bash
pip install -r requirements.txt
```

**4. Add your Alpaca keys:**
- Rename `.env.example` to `.env`
- Get free **paper** keys at https://alpaca.markets (Paper account → API Keys)
- Paste them into `.env`. Keep `ALPACA_PAPER=true` while learning.

**5. Start the app:**
```bash
python main.py
```

The window opens. Click **▶ Run ORB Scan** (or press `Ctrl+R`). Actionable
setups appear as cards — **Review & Execute** opens an order ticket showing
exactly how much you'd risk, then places a paper bracket order on confirm.

### Keyboard shortcuts
| Key | Action |
|-----|--------|
| `Ctrl+R` | Run a scan |
| `Ctrl+E` | Execute the top signal |
| `Ctrl+W` | Emergency close-all |

The app still opens without keys so you can look around — it just can't fetch
data or trade until Alpaca keys are added.

---

## Optional extras
- **Phone alerts:** add `TELEGRAM_TOKEN` + `TELEGRAM_CHAT_ID` to `.env`.
- **Congress / whale intel:** add `QUIVER_API_KEY` (or `FINNHUB_API_KEY`) and
  `UNUSUAL_WHALES_API_KEY`. Without them, that tab simply stays empty.
- **In-app charts:** `matplotlib` + `mplfinance` are in requirements; if they're
  missing the chart opens in your browser instead.

---

## Validate the strategy (optional)
```bash
pip install pytest
pytest -v
```

---

## Build a desktop app (.exe / .app)
```bash
pip install pyinstaller
pyinstaller --onefile --windowed --name TradeSentinel --collect-all customtkinter main.py
```
The result lands in the `dist/` folder. Build on the OS you want to ship to
(Windows makes the `.exe`, macOS makes the `.app`, Linux makes a binary).

---

## Safety notes
- Starts in **paper mode** — practice money, no real risk.
- Every order passes risk checks (per-trade cap, max positions, daily-loss kill
  switch) before it reaches the broker.
- Keep trading on paper until fills, sizing, and the 12:00 ET time-exit all
  behave the way you expect.
