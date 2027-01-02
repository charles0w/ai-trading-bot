"""Abstract broker interface so we can swap in real brokers later."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import date, datetime
from typing import NamedTuple


@dataclass
class OptionContract:
    occ_symbol: str             # e.g. SPY240517C00580000
    underlying: str
    option_type: str            # "call" | "put"
    strike: float
    expiry: date
    bid: float | None = None
    ask: float | None = None
    last: float | None = None
    open_interest: int | None = None

    @property
    def spread_pct(self) -> float | None:
        """Bid-ask spread as % of mid. None unless both sides are really quoted."""
        if not self.bid or not self.ask or self.ask < self.bid:
            return None
        return (self.ask - self.bid) / ((self.ask + self.bid) / 2) * 100

    @property
    def mid(self) -> float | None:
        if self.bid is None or self.ask is None:
            return self.last
        return (self.bid + self.ask) / 2


@dataclass
class OrderResult:
    broker_order_id: str
    status: str                 # "pending" | "filled" | "partial" | "canceled" | "rejected"
    filled_qty: int = 0
    avg_fill_price: float | None = None
    raw: dict | None = None
    symbol: str | None = None
    client_order_id: str | None = None
    replaced_by: str | None = None
    side: str | None = None                 # "buy" | "sell"
    submitted_at: datetime | None = None
    filled_at: datetime | None = None       # empty if only a part filled before the order ended


class DailyBar(NamedTuple):
    day: date
    open: float
    close: float


@dataclass
class PositionSnapshot:
    occ_symbol: str
    quantity: int
    entry_price: float
    mark_price: float | None


class Broker(ABC):
    name: str

    @abstractmethod
    def buying_power_usd(self) -> float: ...

    @abstractmethod
    def find_option_contract(
        self, underlying: str, expiry: date, strike: float, option_type: str
    ) -> OptionContract | None: ...

    @abstractmethod
    def place_order(
        self,
        contract: OptionContract,
        side: str,                     # "buy" | "sell"
        quantity: int,
        order_type: str,               # "market" | "limit"
        limit_price: float | None = None,
        time_in_force: str = "day",
        client_order_id: str | None = None,
    ) -> OrderResult: ...

    @abstractmethod
    def get_order(self, broker_order_id: str) -> OrderResult: ...

    @abstractmethod
    def cancel_order(self, broker_order_id: str) -> None: ...

    @abstractmethod
    def get_position(self, occ_symbol: str) -> PositionSnapshot | None: ...

    @abstractmethod
    def list_positions(self) -> list[PositionSnapshot]: ...

    @abstractmethod
    def get_option_mark(self, occ_symbol: str) -> float | None: ...

    @abstractmethod
    def list_option_contracts(
        self,
        underlying: str,
        *,
        expiration_gte: date,
        expiration_lte: date,
        option_type: str,
        strike_gte: float | None = None,
        strike_lte: float | None = None,
        limit: int = 200,
    ) -> list[OptionContract]: ...

    # --- used by atb/paper.py; optional for other brokers ----------------

    def market_is_open(self) -> bool:
        raise NotImplementedError

    def underlying_price(self, symbol: str) -> float | None:
        return None

    def find_order_by_client_id(self, client_order_id: str) -> OrderResult | None:
        raise NotImplementedError

    def recent_orders(self, prefix: str, since, symbol: str | None = None) -> list[OrderResult]:
        raise NotImplementedError

    # --- used by atb/dip.py and atb/bonds.py: shares, not options ----------

    def daily_bars(self, symbol: str, start: datetime) -> list[DailyBar]:
        raise NotImplementedError

    def place_share_order(self, symbol: str, side: str, quantity: int, client_order_id: str, at_close: bool = False) -> OrderResult:
        raise NotImplementedError
