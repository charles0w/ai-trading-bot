"""A third paper test: buy long Treasury bonds shortly before the month ends, sell on its last day.

The rule (X2 in the research, batch 11, fixed on January 2, 2027). T is the last session of a calendar month:
  buy   in session T-4, decided at the close of T-5
  sell  at the close of session T
Every month, whatever the price. Bond indexes change at month end, and funds that follow them have to buy.

The engine is the one of atb/dip.py. Only the days are different, and the sale: it waits for the closing auction.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta

from atb.dip import NEW_YORK, DipTrader, finished_bars
from trader_core.broker.base import DailyBar
from trader_core.execution.risk import US_MARKET_HOLIDAYS

SYMBOL = "TLT"
START = date(2027, 1, 22)        # the first signal that counts: bought January 25, sold January 29
# New York time. Alpaca takes orders for the close until 15:50. (No month ends on a half day before November 2030.)
TOO_LATE = time(15, 45)


def month_sessions(day: date) -> list[date]:
    """All sessions of this day's month, also those still to come."""
    if not any(d.year == day.year and d.month == 12 for d in US_MARKET_HOLIDAYS):       # Christmas is a year's last one
        raise ValueError(f"cannot tell the last session of {day:%B %Y}: the market holidays of {day.year} are missing. "
                         "Add them in trader_core/execution/risk.py")
    first = day.replace(day=1)
    month = [d for d in (first + timedelta(days=i) for i in range(31)) if d.month == day.month]
    return [d for d in month if d.weekday() < 5 and d not in US_MARKET_HOLIDAYS]


def rule(bars: list[DailyBar]) -> tuple[list[date], list[date]]:
    """(the closes of T-5, the closes at which the rule is out: all but T-5 to T-2)"""
    days = [b.day for b in bars if b.day >= START]              # the prices begin before the list of holidays does
    return [d for d in days if d == month_sessions(d)[-6]], [d for d in days if d not in month_sessions(d)[-6:-2]]


class BondTrader(DipTrader):
    symbol, name, start, switch = SYMBOL, "bond test", START, "ATB_BONDS"
    ledger, buy_id, sell_id = "data/bond_trades.jsonl", "atb-bond-buy-", "atb-bond-sell-"
    sells_at = "close"

    @staticmethod
    def read(broker, now: datetime):
        bars = finished_bars(broker, now, SYMBOL)
        return bars, rule(bars)

    def _send_sale(self, row: dict, quantity: int, order_id: str) -> None:
        """The closing auction gets one try. If anything goes wrong with it, the next pass sells at once."""
        now = self.now.astimezone(NEW_YORK)
        last = month_sessions(date.fromisoformat(row["signal_date"]))[-1]
        if now.date() != last or now.time() >= TOO_LATE or "tried_close" in row:
            super()._send_sale(row, quantity, order_id)
            return
        row["tried_close"] = True                       # an order Alpaca refuses leaves no trace there
        self.broker.place_share_order(SYMBOL, "sell", quantity, order_id, at_close=True)
        self.say(f"  selling {quantity} x {SYMBOL} at today's close")
