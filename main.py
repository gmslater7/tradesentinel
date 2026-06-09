"""
main.py — start TradeSentinel.

This is the only file you run:

    python main.py

It checks your setup, prints a friendly message, and opens the window.
"""

from __future__ import annotations

import sys


def main() -> int:
    from config import Config

    mode = "PAPER (practice money)" if Config.ALPACA_PAPER else "LIVE (real money)"
    print("=" * 56)
    print(f"  {Config.APP_NAME} v{Config.APP_VERSION}  —  {mode}")
    print("=" * 56)
    if not Config.alpaca_configured():
        print("  Heads up: no Alpaca keys found yet.")
        print("  1) rename  .env.example  to  .env")
        print("  2) paste your Alpaca paper keys into it")
        print("  The app will still open so you can look around.\n")

    try:
        from app import TradeSentinelApp
    except Exception as exc:
        print(f"\nCould not start the interface: {exc}")
        print("Did you install the requirements?")
        print("    pip install -r requirements.txt")
        return 1

    try:
        app = TradeSentinelApp()
        app.protocol("WM_DELETE_WINDOW", app.on_close)
        app.mainloop()
        return 0
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
