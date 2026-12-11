"""
Broker / exchange rules for retail API algos, as verified on 2026-11-02.

Sources (Angel One):
  * "What's Changing in Angel One's SmartAPI Access from April 1, 2026"
    (angelone.in news) — static IP mandatory for API order execution;
    MARKET and IOC orders prohibited for algorithmic trading; 10 orders/s
    per exchange segment before exchange registration is required; IP may
    be changed at most once per calendar week.
  * SmartAPI forum "Important Updates to SmartAPI in Compliance with SEBI
    Guidelines" (admin) — static IP applies to place/modify/cancel and GTT;
    up to 5 IPs per key; one API key per client-generated algo; session
    tokens expire at 00:00 every day.

This module encodes those rules so the engine enforces them in PAPER too —
paper results should not depend on an order type LIVE could never send.
It does not, and cannot, certify compliance: that is a check for the account
holder and the broker. Re-verify before Phase 9.
"""
from __future__ import annotations

from dataclasses import dataclass

from . import LIVE_TRADING_ENABLED
from .models import OrderRequest, OrderType

VERIFIED_ON = "2026-11-02"

PROHIBITED_ORDER_TYPES = {OrderType.MARKET, OrderType.STOPLOSS_MARKET}
PROHIBITED_DURATIONS = {"IOC"}
EXCHANGE_OPS_THRESHOLD = 10        # orders/s per segment before registration
OUR_MAX_ORDERS_PER_SECOND = 5      # self-imposed: half the threshold
STATIC_IP_ROUTES = ("placeOrder", "modifyOrder", "cancelOrder", "gtt")


class ComplianceError(ValueError):
    pass


def check_order(req: OrderRequest, duration: str = "DAY") -> None:
    if req.order_type in PROHIBITED_ORDER_TYPES:
        raise ComplianceError(f"{req.order_type.value} orders are not permitted for API algos.")
    if duration.upper() in PROHIBITED_DURATIONS:
        raise ComplianceError(f"{duration} orders are not permitted for API algos.")
    if req.order_type in (OrderType.LIMIT, OrderType.STOPLOSS_LIMIT) and not (req.price and req.price > 0):
        raise ComplianceError("Limit orders need a positive limit price.")
    if req.order_type is OrderType.STOPLOSS_LIMIT and not (req.trigger_price and req.trigger_price > 0):
        raise ComplianceError("Stop-loss limit orders need a trigger price.")
    if len(req.tag) > 20:
        raise ComplianceError("Order tag longer than 20 characters.")


@dataclass
class LiveChecklist:
    """Declarations the account holder must make before Phase 9. Every field
    defaults to False; nothing in the code sets them."""
    static_ip_registered: bool = False
    running_from_registered_ip: bool = False
    single_api_key_for_this_algo: bool = False
    under_exchange_ops_threshold: bool = False
    broker_confirmed_self_hosted_algo_allowed: bool = False
    all_mandatory_tests_passed: bool = False


def live_blockers(checklist: LiveChecklist | None = None) -> list[str]:
    c = checklist or LiveChecklist()
    out = []
    if not LIVE_TRADING_ENABLED:
        out.append("LIVE trading is disabled in this build.")
    for name, ok in vars(c).items():
        if not ok:
            out.append(f"Not confirmed: {name.replace('_', ' ')}.")
    return out
