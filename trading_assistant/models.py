"""Plain data types shared by every part of the trading module."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Optional


def tick_round(price: float, tick: float, direction: str) -> float:
    """Snap to the tick grid: 'up' (buy limits, stop triggers — never wider
    than approved) or 'down' (sell limits). Shared by engine and backtester."""
    import math
    t = tick or 0.05
    n = price / t
    n = math.ceil(n - 1e-9) if direction == "up" else math.floor(n + 1e-9)
    return round(max(n, 1) * t, 2)


class Mode(str, Enum):
    ANALYSIS = "ANALYSIS"   # signals only, no orders of any kind
    PAPER    = "PAPER"      # simulated orders against PaperBroker
    LIVE     = "LIVE"       # real broker orders — refused in this build


class Action(str, Enum):
    BUY  = "BUY"
    SELL = "SELL"
    HOLD = "HOLD"


class Side(str, Enum):
    BUY  = "BUY"
    SELL = "SELL"


class OrderType(str, Enum):
    MARKET          = "MARKET"
    LIMIT           = "LIMIT"
    STOPLOSS_LIMIT  = "STOPLOSS_LIMIT"
    # Kept only so broker order books can be read. Exchange rules for API
    # algos (effective 1 Apr 2026) prohibit MARKET orders; see compliance.py.
    STOPLOSS_MARKET = "STOPLOSS_MARKET"


class Purpose(str, Enum):
    ENTRY = "ENTRY"
    STOP  = "STOP"    # protective stop-loss resting at the broker
    EXIT  = "EXIT"    # target hit, SELL signal, square-off or emergency flatten
    EXTERNAL = "EXTERNAL"   # read from the broker; not placed by this module


class OrderStatus(str, Enum):
    PENDING          = "PENDING"           # recorded locally, not yet sent / acked
    OPEN             = "OPEN"              # accepted by the broker, nothing filled
    PARTIALLY_FILLED = "PARTIALLY_FILLED"
    FILLED           = "FILLED"
    CANCELLED        = "CANCELLED"
    REJECTED         = "REJECTED"
    UNKNOWN          = "UNKNOWN"           # the request may or may not have reached the broker

    @property
    def terminal(self) -> bool:
        return self in (OrderStatus.FILLED, OrderStatus.CANCELLED, OrderStatus.REJECTED)


@dataclass(frozen=True)
class Candle:
    ts: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float


@dataclass(frozen=True)
class Quote:
    symbol: str
    ltp: float
    ts: datetime


@dataclass
class Signal:
    symbol: str
    action: Action
    entry: float
    stop_loss: Optional[float]
    target: Optional[float]
    risk_reward: Optional[float]
    strategy: str
    ts: datetime                      # timestamp of the candle the signal was computed on
    reason: str
    # Left None until a backtest has produced a calibrated hit rate for this
    # setup — a made-up confidence number is worse than none.
    confidence: Optional[float] = None
    indicators: dict = field(default_factory=dict)


@dataclass
class OrderRequest:
    symbol: str
    side: Side
    qty: int
    order_type: OrderType
    purpose: Purpose
    tag: str                          # idempotency key; unique per intended order
    price: Optional[float] = None
    trigger_price: Optional[float] = None


@dataclass
class Order:
    tag: str
    symbol: str
    side: Side
    qty: int
    order_type: OrderType
    purpose: Purpose
    status: OrderStatus
    broker_order_id: Optional[str] = None
    filled_qty: int = 0
    avg_price: float = 0.0
    price: Optional[float] = None
    trigger_price: Optional[float] = None
    message: str = ""
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None
    meta: dict = field(default_factory=dict)   # planned stop/target, exit reason
    charges: float = 0.0                       # cumulative charges on this order's fills


@dataclass
class Position:
    symbol: str
    qty: int                          # currently open quantity (long only)
    avg_price: float                  # average entry price
    stop_loss: float
    target: float
    strategy: str
    opened_at: datetime
    entry_qty: int = 0                # total quantity bought
    realized_pnl: float = 0.0         # NET so far: gross from exits minus ALL charges paid (entry included)
    gross_pnl: float = 0.0            # gross from exit fills so far
    charges: float = 0.0              # entry + exit charges paid so far
    exit_value: float = 0.0           # sum(price * qty) of exit fills
    stop_order_tag: Optional[str] = None
    exit_reason: Optional[str] = None  # set once an exit is decided; the engine keeps working it


@dataclass
class AccountState:
    available_cash: float
    verified: bool
    verified_at: datetime
