"""
Broker interface. PaperBroker implements it now; the Angel One SmartAPI
adapter (Phase 3) will implement the same methods, so the engine and risk code
never know which one they are talking to — except through `is_paper`.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Optional

from ..models import AccountState, Order, OrderRequest, Quote


class BrokerError(Exception):
    """Any broker-side failure."""


class BrokerUnavailable(BrokerError):
    """Network error / timeout / 5xx. The request's outcome is UNKNOWN: the
    order may or may not exist at the broker. Never blindly retry."""


class OrderRejected(BrokerError):
    """The broker definitively refused the order. Nothing was placed."""


class Broker(ABC):
    is_paper: bool = False

    @abstractmethod
    def place_order(self, req: OrderRequest) -> str:
        """Return the broker order id. `req.tag` must be sent with the order so
        find_order_by_tag can reconcile an UNKNOWN outcome later."""

    @abstractmethod
    def modify_order(self, broker_order_id: str, *, qty: Optional[int] = None,
                     price: Optional[float] = None, trigger_price: Optional[float] = None) -> None: ...

    @abstractmethod
    def cancel_order(self, broker_order_id: str) -> None: ...

    @abstractmethod
    def get_order(self, broker_order_id: str) -> Order: ...

    @abstractmethod
    def find_order_by_tag(self, tag: str) -> Optional[Order]:
        """Search today's order book. None means the book was read successfully
        and no such order exists; an exception means we still do not know."""

    @abstractmethod
    def order_book(self) -> list[Order]: ...

    @abstractmethod
    def trade_book(self) -> list[dict]: ...

    @abstractmethod
    def positions(self) -> dict[str, int]:
        """Net open quantity per symbol, as the broker sees it."""

    @abstractmethod
    def holdings(self) -> dict[str, int]: ...

    @abstractmethod
    def funds(self) -> AccountState: ...

    @abstractmethod
    def quote(self, symbol: str) -> Quote: ...
