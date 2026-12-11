"""
Trading configuration and its validation.

The config is stored in the trading SQLite database (kv_config table), never
in config/api_keys.json — credentials live in the OS keyring (secrets.py) and
nothing in this file is secret.
"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field

from . import LIVE_TRADING_ENABLED
from .models import Mode
from .session import MarketSession


class ConfigError(ValueError):
    pass


class LiveTradingDisabled(ConfigError):
    """Raised anywhere something tries to turn LIVE mode on in this build."""


@dataclass
class RiskLimits:
    total_capital: float = 50_000.0
    max_capital_allocation_pct: float = 50.0   # of total_capital deployed at once
    max_positions: int = 3
    max_daily_loss: float = 1_000.0            # realized + unrealized, rupees
    max_risk_per_trade: float = 250.0          # (entry - stop) * qty, rupees
    max_order_qty: int = 500
    max_price_age_seconds: float = 15.0        # older quote = stale = no entry
    max_signal_drift_pct: float = 1.0          # LTP vs signal entry; beyond = stale signal
    max_account_age_seconds: float = 60.0      # funds snapshot must be this fresh
    max_consecutive_broker_errors: int = 3
    entry_fill_timeout_seconds: float = 60.0   # then cancel the unfilled remainder
    # After a timed-out place_order, an order that is not in the broker's book
    # is only declared "never placed" once this long has passed.
    unknown_order_grace_seconds: float = 30.0
    # MARKET orders are prohibited for API algos (compliance.py), so entries
    # and exits are marketable LIMIT orders this far through the LTP, and
    # stops are STOPLOSS_LIMIT with the limit this far beyond the trigger.
    limit_buffer_pct: float = 0.3
    stop_limit_buffer_pct: float = 1.0
    exit_reprice_seconds: float = 15.0         # unfilled exit limit → cancel and re-price
    # Size is capped at this share of the signal bar's volume — the same cap
    # in the paper engine and the backtester (the fill bar's volume is not
    # known when the order is sent).
    max_bar_volume_participation: float = 0.05
    allow_leverage: bool = False               # must stay False in this build
    allow_short: bool = False                  # must stay False in this build


@dataclass
class StrategyParams:
    ema_fast: int = 9
    ema_slow: int = 21
    rsi_period: int = 14
    rsi_buy_min: float = 50.0
    rsi_buy_max: float = 70.0
    volume_period: int = 20
    volume_multiple: float = 1.5
    sr_lookback: int = 20
    atr_period: int = 14
    stop_atr_multiple: float = 1.5
    reward_risk: float = 2.0
    # Indicators are computed on the last `window` candles only — identically
    # in live, paper and backtest — so a signal never depends on how much
    # history the caller happened to pass in.
    window: int = 300


@dataclass
class TradingConfig:
    mode: Mode = Mode.ANALYSIS
    product: str = "INTRADAY"                  # charges + square-off follow from this
    watchlist: list[str] = field(default_factory=list)
    limits: RiskLimits = field(default_factory=RiskLimits)
    session: MarketSession = field(default_factory=MarketSession)
    strategy: StrategyParams = field(default_factory=StrategyParams)

    def validate(self) -> "TradingConfig":
        if not isinstance(self.mode, Mode):
            try:
                self.mode = Mode(str(self.mode).upper())
            except ValueError:
                raise ConfigError(f"Unknown mode {self.mode!r}")
        if self.mode is Mode.LIVE and not LIVE_TRADING_ENABLED:
            raise LiveTradingDisabled("LIVE trading is disabled in this build.")
        lim = self.limits
        if lim.allow_leverage:
            raise ConfigError("Leverage is not supported.")
        if lim.allow_short:
            raise ConfigError("Short selling is not supported.")
        for name in ("total_capital", "max_daily_loss", "max_risk_per_trade",
                     "max_price_age_seconds", "max_account_age_seconds",
                     "entry_fill_timeout_seconds", "max_signal_drift_pct",
                     "unknown_order_grace_seconds", "limit_buffer_pct",
                     "stop_limit_buffer_pct", "exit_reprice_seconds"):
            if getattr(lim, name) <= 0:
                raise ConfigError(f"limits.{name} must be positive")
        if not 0 < lim.max_capital_allocation_pct <= 100:
            raise ConfigError("limits.max_capital_allocation_pct must be in (0, 100]")
        for name in ("max_positions", "max_order_qty", "max_consecutive_broker_errors"):
            if int(getattr(lim, name)) < 1:
                raise ConfigError(f"limits.{name} must be at least 1")
        if not 0 < lim.max_bar_volume_participation <= 1:
            raise ConfigError("limits.max_bar_volume_participation must be in (0, 1]")
        if self.product not in ("INTRADAY", "DELIVERY"):
            raise ConfigError("product must be INTRADAY or DELIVERY")
        if lim.limit_buffer_pct > 2 or lim.stop_limit_buffer_pct > 5:
            raise ConfigError("limit buffers are implausibly wide")
        if lim.max_risk_per_trade > lim.max_daily_loss:
            raise ConfigError("max_risk_per_trade cannot exceed max_daily_loss")
        s = self.strategy
        if s.ema_fast >= s.ema_slow:
            raise ConfigError("strategy.ema_fast must be shorter than ema_slow")
        if s.reward_risk <= 0 or s.stop_atr_multiple <= 0:
            raise ConfigError("strategy reward_risk and stop_atr_multiple must be positive")
        self.watchlist = sorted({w.strip().upper() for w in self.watchlist if w and w.strip()})
        return self

    # ── (de)serialisation ────────────────────────────────────────────────
    def to_json(self) -> str:
        d = asdict(self)
        d["mode"] = self.mode.value
        return json.dumps(d)

    @classmethod
    def from_json(cls, raw: str) -> "TradingConfig":
        d = json.loads(raw)
        cfg = cls(
            mode=Mode(d.get("mode", "ANALYSIS")),
            product=d.get("product", "INTRADAY"),
            watchlist=list(d.get("watchlist", [])),
            limits=RiskLimits(**d.get("limits", {})),
            session=MarketSession(**d.get("session", {})),
            strategy=StrategyParams(**d.get("strategy", {})),
        )
        return cfg.validate()
