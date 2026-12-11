"""
trading_assistant — an isolated trading module for JARVIS.

Nothing in here imports main.py, ui.py or any JARVIS action. The rest of the
app talks to this package through a small surface (the execution engine, the
kill switch and, from Phase 7, a dashboard router and one voice action), so
the trading code can be tested, disabled or removed without touching JARVIS.

Safety model, in one place:

  * Signals come from deterministic code only (strategy.py). An LLM may later
    explain a signal, but nothing it writes is ever read by risk or execution.
  * Every order passes RiskEngine.check_entry / check_exit. There is no other
    path to Broker.place_order.
  * The kill switch is persistent (SQLite) and cannot be reset by voice or AI.
  * LIVE mode does not exist in this build: config validation, the engine
    constructor and the risk engine each refuse it independently.
"""

__all__ = ["LIVE_TRADING_ENABLED"]

# Phase 9 gate. Flipping this alone is not enough — config, engine and risk
# each carry their own check, and the Angel One live broker is not wired in.
LIVE_TRADING_ENABLED = False
