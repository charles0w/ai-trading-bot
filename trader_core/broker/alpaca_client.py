"""Alpaca paper trading broker.

Uses alpaca-py. Options trading must be enabled on the paper account
(Account Settings -> Options Trading). Long calls/puts require options
**Level 2** on Alpaca (Level 1 is only covered calls / cash-secured puts);
that Level-2 long-premium surface is what this system trades.

Notes:
  - Alpaca uses OCC-style symbols: SPY240517C00580000
    (root + YYMMDD + C/P + strike*1000, zero-padded to 8 digits)
  - For paper accounts the base URL is automatically chosen by alpaca-py
    when paper=True.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta, timezone
from functools import partial
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from .base import Broker, DailyBar, OptionContract, OrderResult, PositionSnapshot

if TYPE_CHECKING:
    from alpaca.trading.client import TradingClient  # noqa: F401

log = logging.getLogger(__name__)


def make_occ_symbol(underlying: str, expiry: date, option_type: str, strike: float) -> str:
    """Build an OCC option symbol. e.g. SPY240517C00580000."""
    ot = "C" if option_type.lower().startswith("c") else "P"
    strike_int = int(round(strike * 1000))
    return f"{underlying.upper()}{expiry.strftime('%y%m%d')}{ot}{strike_int:08d}"


def _status(value) -> str:
    """"filled", "canceled", ... from alpaca-py's enum.

    str(OrderStatus.FILLED) is "OrderStatus.FILLED", so comparing str(order.status).lower()
    with "filled" never matched: a filled order looked unfilled and was forgotten."""
    return str(getattr(value, "value", value)).lower()


def _standard(c, underlying: str) -> bool:
    """False for contracts a split or merger adjusted (root AAPL1, or not 100 shares)."""
    return (getattr(c, "root_symbol", None) in (None, underlying.upper().replace(".", ""))
            and str(getattr(c, "size", None) or "100") == "100")


TIMEOUT_S = 30


def _impatient(client):
    """alpaca-py waits forever for a server that accepts a call and never answers. An order whose
    answer we gave up on is looked up by our own id on the next pass, like any lost reply."""
    client._session.request = partial(client._session.request, timeout=TIMEOUT_S)
    return client


class AlpacaBroker(Broker):
    name = "alpaca_paper"

    def __init__(self, api_key: str, api_secret: str, paper: bool = True):
        try:
            from alpaca.trading.client import TradingClient
            from alpaca.data.historical.option import OptionHistoricalDataClient
            from alpaca.trading.requests import GetOptionContractsRequest
        except ImportError as e:
            raise RuntimeError(
                "alpaca-py is not installed. `pip install alpaca-py`"
            ) from e

        self._trading = _impatient(TradingClient(api_key, api_secret, paper=paper))
        self._option_data = _impatient(OptionHistoricalDataClient(api_key, api_secret))
        self._GetOptionContractsRequest = GetOptionContractsRequest
        self._keys, self._stock_data = (api_key, api_secret), None

    # --- account --------------------------------------------------------

    def buying_power_usd(self) -> float:
        acct = self._trading.get_account()
        # Options BP is typically tracked separately on real accounts;
        # for paper Alpaca returns regular cash bp.
        return float(acct.options_buying_power or acct.buying_power or 0)

    # --- contracts ------------------------------------------------------

    def find_option_contract(
        self, underlying: str, expiry: date, strike: float, option_type: str
    ) -> OptionContract | None:
        from alpaca.trading.enums import AssetStatus, ContractType

        req = self._GetOptionContractsRequest(
            underlying_symbols=[underlying.upper()],
            expiration_date=expiry,
            strike_price_gte=str(strike - 0.01),
            strike_price_lte=str(strike + 0.01),
            type=ContractType.CALL if option_type == "call" else ContractType.PUT,
            status=AssetStatus.ACTIVE,
            limit=10,
        )
        resp = self._trading.get_option_contracts(req)      # a failure is raised, never "no contract"

        contracts = [c for c in (getattr(resp, "option_contracts", []) or []) if _standard(c, underlying)]
        if not contracts:
            log.warning("No contract found for %s %s %s %s",
                        underlying, expiry, strike, option_type)
            return None

        # exact strike match if available
        exact = [c for c in contracts if float(c.strike_price) == strike]
        chosen = exact[0] if exact else contracts[0]

        bid, ask = self.get_option_quote(chosen.symbol)
        oi = getattr(chosen, "open_interest", None)
        return OptionContract(
            occ_symbol=chosen.symbol,
            underlying=underlying.upper(),
            option_type=option_type,
            strike=float(chosen.strike_price),
            expiry=expiry,
            last=(bid + ask) / 2 if bid and ask else ask,
            bid=bid,
            ask=ask,
            open_interest=int(float(oi)) if oi not in (None, "") else None,
        )

    def list_option_contracts(
        self, underlying, *, expiration_gte, expiration_lte, option_type,
        strike_gte=None, strike_lte=None, limit=200,
    ):
        from alpaca.trading.enums import AssetStatus, ContractType
        kwargs = dict(
            underlying_symbols=[underlying.upper()],
            expiration_date_gte=expiration_gte,
            expiration_date_lte=expiration_lte,
            type=ContractType.CALL if option_type == "call" else ContractType.PUT,
            status=AssetStatus.ACTIVE,
            limit=limit,
        )
        if strike_gte is not None:
            kwargs["strike_price_gte"] = str(strike_gte)
        if strike_lte is not None:
            kwargs["strike_price_lte"] = str(strike_lte)
        resp = self._trading.get_option_contracts(self._GetOptionContractsRequest(**kwargs))
        out = []
        for c in (getattr(resp, "option_contracts", []) or []):
            if not _standard(c, underlying):
                continue
            exp = c.expiration_date
            if isinstance(exp, str):
                exp = date.fromisoformat(exp)
            out.append(OptionContract(
                occ_symbol=c.symbol, underlying=underlying.upper(),
                option_type=option_type, strike=float(c.strike_price), expiry=exp,
            ))
        return out

    def get_option_quote(self, occ_symbol: str) -> tuple[float | None, float | None]:
        """(bid, ask); None for a side nobody is quoting. A failed request is raised: an outage
        must not look like an option nobody wants."""
        from alpaca.data.requests import OptionLatestQuoteRequest
        req = OptionLatestQuoteRequest(symbol_or_symbols=[occ_symbol])
        q = self._option_data.get_option_latest_quote(req).get(occ_symbol)
        if not q:
            return None, None
        return (float(q.bid_price) if q.bid_price else None, float(q.ask_price) if q.ask_price else None)

    def get_option_mark(self, occ_symbol: str) -> float | None:
        bid, ask = self.get_option_quote(occ_symbol)
        return (bid + ask) / 2 if bid and ask else ask

    def options_level(self) -> int:
        """2 or higher is needed to buy calls and puts."""
        return int(self._trading.get_account().options_trading_level or 0)

    def market_is_open(self) -> bool:
        return bool(self._trading.get_clock().is_open)      # knows holidays and half days

    def _stocks(self):
        if self._stock_data is None:
            from alpaca.data.historical.stock import StockHistoricalDataClient
            self._stock_data = _impatient(StockHistoricalDataClient(*self._keys))
        return self._stock_data

    def underlying_price(self, symbol: str) -> float | None:
        try:
            from alpaca.data.requests import StockLatestTradeRequest
            t = self._stocks().get_stock_latest_trade(StockLatestTradeRequest(symbol_or_symbols=[symbol]))
            return float(t[symbol].price)
        except Exception:
            log.exception("underlying_price failed for %s", symbol)
            return None

    def daily_bars(self, symbol: str, start: datetime) -> list[DailyBar]:
        """Opens and closes per session, oldest first, adjusted for splits but not for dividends. While the
        market is open the last bar is today's, and its close is only the price of a moment ago.
        A failed request is raised."""
        from alpaca.data.enums import Adjustment, DataFeed
        from alpaca.data.requests import StockBarsRequest
        from alpaca.data.timeframe import TimeFrame
        req = StockBarsRequest(
            symbol_or_symbols=[symbol], timeframe=TimeFrame.Day, start=start, adjustment=Adjustment.SPLIT,
            # SIP = all exchanges together, so these are the official opens and closes. IEX, the other free
            # feed, is one small exchange, and its last trade can be minutes old and cents away.
            # A free account is refused SIP prices of the last 15 minutes, so ask for what is older.
            feed=DataFeed.SIP, end=datetime.now(timezone.utc) - timedelta(minutes=16),
        )
        bars = self._stocks().get_stock_bars(req).data.get(symbol, [])
        new_york = ZoneInfo("America/New_York")                 # a daily bar is stamped midnight there
        return [DailyBar(b.timestamp.astimezone(new_york).date(), float(b.open), float(b.close)) for b in bars]

    # --- orders ---------------------------------------------------------

    def place_order(
        self,
        contract: OptionContract,
        side: str,
        quantity: int,
        order_type: str,
        limit_price: float | None = None,
        time_in_force: str = "day",
        client_order_id: str | None = None,
    ) -> OrderResult:
        from alpaca.trading.requests import LimitOrderRequest, MarketOrderRequest
        from alpaca.trading.enums import OrderSide, PositionIntent, TimeInForce

        side_enum = OrderSide.BUY if side == "buy" else OrderSide.SELL
        # This system only ever buys options and sells what it bought. Saying so makes Alpaca
        # reject a stray second sell instead of opening a short position.
        intent = PositionIntent.BUY_TO_OPEN if side == "buy" else PositionIntent.SELL_TO_CLOSE
        tif = {
            "day": TimeInForce.DAY,
            "gtc": TimeInForce.GTC,
            "opg": TimeInForce.OPG,
        }.get(time_in_force.lower(), TimeInForce.DAY)

        if order_type == "limit":
            if limit_price is None:
                raise ValueError("limit_price required for limit order")
            req = LimitOrderRequest(
                symbol=contract.occ_symbol,
                qty=quantity,
                side=side_enum,
                time_in_force=tif,
                limit_price=round(limit_price, 2),
                client_order_id=client_order_id,
                position_intent=intent,
            )
        else:
            req = MarketOrderRequest(
                symbol=contract.occ_symbol,
                qty=quantity,
                side=side_enum,
                time_in_force=tif,
                client_order_id=client_order_id,
                position_intent=intent,
            )

        return self._order_result(self._trading.submit_order(req))

    def place_share_order(self, symbol: str, side: str, quantity: int, client_order_id: str, at_close: bool = False) -> OrderResult:
        """A market order for whole shares, good for today. at_close: it waits for the closing auction. Nothing
        here stops a sale of more than we hold: position_intent is for options only, so the caller has to check."""
        from alpaca.trading.enums import OrderSide, TimeInForce
        from alpaca.trading.requests import MarketOrderRequest
        return self._order_result(self._trading.submit_order(MarketOrderRequest(
            symbol=symbol, qty=quantity, side=OrderSide.BUY if side == "buy" else OrderSide.SELL,
            time_in_force=TimeInForce.CLS if at_close else TimeInForce.DAY, client_order_id=client_order_id)))

    @staticmethod
    def _order_result(order) -> OrderResult:
        return OrderResult(
            broker_order_id=str(order.id),
            status=_status(order.status),
            filled_qty=int(float(order.filled_qty or 0)),
            avg_fill_price=float(order.filled_avg_price) if order.filled_avg_price else None,
            raw={"status": str(order.status)},
            symbol=getattr(order, "symbol", None), client_order_id=getattr(order, "client_order_id", None),
            replaced_by=str(order.replaced_by) if getattr(order, "replaced_by", None) else None,
            side=_status(order.side) if getattr(order, "side", None) else None,
            submitted_at=getattr(order, "submitted_at", None), filled_at=getattr(order, "filled_at", None),
        )

    def recent_orders(self, prefix: str, since, symbol: str | None = None) -> list[OrderResult]:
        from alpaca.trading.enums import QueryOrderStatus
        from alpaca.trading.requests import GetOrdersRequest
        found = self._trading.get_orders(GetOrdersRequest(
            status=QueryOrderStatus.ALL, after=since, limit=500, symbols=[symbol] if symbol else None))
        return [self._order_result(o) for o in found if (o.client_order_id or "").startswith(prefix)]

    def get_order(self, broker_order_id: str) -> OrderResult:
        return self._order_result(self._trading.get_order_by_id(broker_order_id))

    def find_order_by_client_id(self, client_order_id: str) -> OrderResult | None:
        """The order we already sent under this id, or None. Any other failure is raised:
        "could not check" must never be read as "not sent"."""
        from alpaca.common.exceptions import APIError
        try:
            return self._order_result(self._trading.get_order_by_client_id(client_order_id))
        except APIError as e:
            if getattr(e, "status_code", None) == 404:
                return None
            raise

    def cancel_order(self, broker_order_id: str) -> None:
        try:
            self._trading.cancel_order_by_id(broker_order_id)
        except Exception:
            log.exception("cancel_order failed for %s", broker_order_id)

    def get_position(self, occ_symbol: str) -> PositionSnapshot | None:
        try:
            pos = self._trading.get_open_position(occ_symbol)
        except Exception:
            return None
        return self._snapshot(pos, occ_symbol=occ_symbol)

    def list_positions(self) -> list[PositionSnapshot]:
        """Every open position on the account. Alpaca is the position-keeper of
        record; the local SQLite store only mirrors what this machine placed, so
        reporting reads this instead."""
        positions = self._trading.get_all_positions()
        return [self._snapshot(p) for p in positions]

    @staticmethod
    def _snapshot(pos, *, occ_symbol: str | None = None) -> PositionSnapshot:
        return PositionSnapshot(
            occ_symbol=occ_symbol or str(pos.symbol),
            quantity=int(float(pos.qty)),       # a fractional share elsewhere in the account must not crash us
            entry_price=float(pos.avg_entry_price),
            mark_price=float(pos.current_price) if pos.current_price else None,
        )
