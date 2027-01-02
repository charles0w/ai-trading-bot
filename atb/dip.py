"""A second paper test, apart from the option trades: buy SPY shares after a two-day dip, sell on the bounce.

The rule (T5 in the research, fixed on January 1, 2027). Decided at a session's close, traded in the next session:
  buy   when the 2-day RSI is below 10 and the close is above the average of the last 200 closes
  sell  when the close is above the average of the last 5 closes
RSI compares recent rises with recent falls: 0 is only falls, 100 is only rises.

It runs on the same throwaway machines as atb/paper.py, so it remembers nothing. Each pass works out every
signal again from the daily prices. Each order's id is made from the date of its signal, so the broker can
say what we already did. If data/dip_trades.jsonl is lost, the trades and misses of about the last year come
back that way (as far as the prices we ask for reach). Older ones are then only in git.

atb/bonds.py gives the same engine another rule: bonds at the end of the month.

A trade's life:  entering -> open -> exiting -> closed      (or entering -> not_filled, or only missed)
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from atb.paper import DEAD_ORDER, LIVE, PaperTrader, TradeLog, WouldTrade
from trader_core.broker.base import DailyBar
from trader_core.execution.risk import US_MARKET_HOLIDAYS, is_paused

SYMBOL = "SPY"
LEDGER = "data/dip_trades.jsonl"
DOLLARS = 10_000                 # size of one trade
START = date(2027, 1, 4)         # the test begins here: older signals are history, not misses
USUAL_DAY_PCT = 0.043            # what SPY makes per session, open to open, while above its 200-day average (1996-2026)
RSI_BELOW, TREND_DAYS, BOUNCE_DAYS = 10, 200, 5
HISTORY_DAYS, MIN_BARS = 700, 300
BUY, SELL = "atb-dip-buy-", "atb-dip-sell-"
NEW_YORK = ZoneInfo("America/New_York")


def finished_bars(broker, now: datetime, symbol: str = SYMBOL) -> list[DailyBar]:
    """The fund's daily prices up to the last session that has ended. Old or too few prices are an error:
    no trade is better than a trade on the wrong day."""
    today = now.astimezone(NEW_YORK).date()
    bars = [b for b in broker.daily_bars(symbol, now - timedelta(days=HISTORY_DAYS)) if b.day < today]
    last = today - timedelta(days=1)
    while last.weekday() >= 5 or last in US_MARKET_HOLIDAYS:
        last -= timedelta(days=1)
    if len(bars) < MIN_BARS or bars[-1].day != last:
        raise ValueError(f"need {MIN_BARS} or more daily prices, up to {last}. Got {len(bars)}, up to {bars[-1].day if bars else 'never'}. "
                         f"If {last} was a holiday, add it in trader_core/execution/risk.py")
    return bars


def rule(bars: list[DailyBar]) -> tuple[list[date], list[date]]:
    """(the closes at which the rule turned on, the closes above the 5-day average).
    Once on, it turns off at the next close of the second kind."""
    closes = [b.close for b in bars]
    turned_on, bounces, up, down = [], [], 0.0, 0.0
    # None = not known yet. The prices may begin in the middle of a trade, and taking that for a new
    # signal would count a miss that never was.
    inside = None
    for i in range(1, len(bars)):
        change = closes[i] - closes[i - 1]
        up, down = (up + max(change, 0)) / 2, (down + max(-change, 0)) / 2      # Wilder's smoothing for 2 days
        if i < TREND_DAYS:
            continue
        average = lambda n: sum(closes[i - n + 1:i + 1]) / n  # noqa: B023, E731
        bounce = closes[i] > average(BOUNCE_DAYS)
        if bounce:
            bounces.append(bars[i].day)
        if inside is False and 100 * up < RSI_BELOW * (up + down) and closes[i] > average(TREND_DAYS):
            inside = True
            turned_on.append(bars[i].day)
        elif bounce:
            inside = False
    return turned_on, bounces


def describe(bars: list[DailyBar], found=None) -> str:
    turned_on, outs = found or rule(bars)
    inside = turned_on and not any(d > turned_on[-1] for d in outs)
    return f"{len(bars)} daily closes, the newest {bars[-1].close:.2f} on {bars[-1].day}, the rule is {'in' if inside else 'out'}"


def load(log: TradeLog) -> list[dict]:
    """Our trades. docs/fund-rules.md tells people to edit this file by hand, so a broken one must say so."""
    try:
        return [{"id": r["id"], "signal_date": r["signal_date"], "status": r["status"], **r} for r in log.load()]
    except (ValueError, KeyError, TypeError) as e:
        raise ValueError(f"{log.path} is damaged. Repair it, or take the last good version from git. {type(e).__name__}: {e}") from e


class DipTrader:
    """The engine, with the rule above. What another rule has to replace comes first."""
    symbol, name, start, switch = SYMBOL, "dip test", START, "ATB_DIP"
    ledger, buy_id, sell_id = LEDGER, BUY, SELL
    sells_at = "open"                                                   # the official price at which the rule sells

    @staticmethod
    def read(broker, now: datetime):
        """(prices, (the closes at which the rule turned on, the closes at which it is out))"""
        bars = finished_bars(broker, now)
        return bars, rule(bars)

    def _send_sale(self, row: dict, quantity: int, order_id: str) -> None:
        self.broker.place_share_order(self.symbol, "sell", quantity, order_id)

    _order, _stamp = PaperTrader._order, PaperTrader._stamp             # the option trader's own two helpers

    def __init__(self, broker, log: TradeLog, *, now: datetime | None = None, say=print):
        self.broker, self.log, self.say = broker, log, say
        self.now = now or datetime.now(timezone.utc)
        self.rows = load(log)
        self.errors: list[str] = []

    def run(self, *, wait=lambda: None) -> None:
        try:
            self._pass(wait)
        except WouldTrade as e:
            self.say(f"  {e}")
        except Exception as e:
            self._alarm(f"{type(e).__name__}: {str(e)[:160]}")
        self._save()

    def _pass(self, wait) -> None:
        may_buy = True
        try:
            self._find_lost_buys()
        except Exception as e:                          # as in atb/paper.py: buying needs this list, selling does not
            may_buy = False
            self._alarm(f"could not look for lost buys, so not buying: {type(e).__name__}: {str(e)[:120]}")
        self._settle()                                  # needs no prices, so bad prices cannot stop it
        bars, found = self.read(self.broker, self.now)
        self.say(f"  {self.symbol} {self.name}: {describe(bars, found)}")
        turned_on, outs = found
        turned_on = [d for d in turned_on if d >= self.start]
        self._look_up(map(str, turned_on), newest=str(bars[-1].day))
        self._settle()
        self._note_rule(bars, outs)
        for row in self.rows:
            if row["status"] == "open":
                self._sell(row, outs)
            elif row["status"] == "exiting":
                self.say(f"  waiting for the sale of {row['qty']} x {self.symbol}")
        self._wait_for("exiting", wait)
        if may_buy and turned_on and turned_on[-1] == bars[-1].day:
            self._buy(bars[-1])
            self._wait_for("entering", wait)

    def _alarm(self, text: str) -> None:
        text = f"{self.symbol} {self.name}: {text}"
        if text not in self.errors:                     # a pass settles the same order more than once
            self.errors.append(text)

    def _save(self) -> None:
        if self.rows:
            self.log.save(sorted(self.rows, key=lambda r: r["signal_date"]))

    def _when(self, o) -> str:
        return (o.filled_at or o.submitted_at or self.now).isoformat(timespec="seconds")

    def _over(self, o) -> bool:
        """Nothing more will happen to this order, and we know at what price it traded."""
        over = (o.status == "filled" or o.status in DEAD_ORDER) and bool(o.avg_fill_price or not o.filled_qty)
        if not over and o.submitted_at and o.submitted_at.date() < self.now.date():
            # It was good for one day. Alpaca sometimes leaves one hanging, and then nothing here goes on.
            self._alarm(f"the {o.side} order of {o.submitted_at:%Y-%m-%d} is still not over ({o.status}). "
                        "If it stays like this, cancel it in Alpaca's dashboard")
        return over

    def _add(self, signal: str, status: str, **more) -> None:
        self.rows.append({"id": self.buy_id + signal, "signal_date": signal, "status": status, **more})
        self._save()

    def _wait_for(self, status: str, wait) -> None:
        """A market order fills at once. If this one takes longer, the next pass writes it down."""
        if any(r["status"] == status for r in self.rows):
            wait()
            self._settle()

    def _held(self) -> int:
        return sum(p.quantity for p in self.broker.list_positions() if p.occ_symbol == self.symbol)

    def _adopt(self, signal: str, order) -> None:
        self.rows = [r for r in self.rows if r["signal_date"] != signal]        # it may be there as missed
        self._add(signal, "entering", entry_order_id=order.broker_order_id, submitted_at=signal, recovered=True)
        self._alarm(f"bought on the signal of {signal} but never wrote it down; recovered")

    def _find_lost_buys(self) -> None:
        """Also finds a buy whose signal is gone, because a price was corrected later."""
        known = {r["id"]: r["status"] for r in self.rows}
        for o in self.broker.recent_orders(self.buy_id, self.now - timedelta(days=45), self.symbol):
            status = known.get(o.client_order_id)
            if status is None or (o.filled_qty and status in ("missed", "not_filled")):
                self._adopt(o.client_order_id.removeprefix(self.buy_id), o)

    def _look_up(self, turned_on, newest: str) -> None:
        """Every signal since the start must be in the ledger: as a trade, or as one we missed."""
        known = {r["signal_date"] for r in self.rows}
        for signal in (x for x in turned_on if x not in known):
            if o := self._order(self.buy_id + signal):
                self._adopt(signal, o)
            elif signal != newest:                      # its session is over. Joining late would be another rule
                self._add(signal, "missed")
                self.say(f"  missed the {self.symbol} signal of {signal}")

    def _settle(self) -> None:
        for row in self.rows:
            if row["status"] == "entering":
                self._settle_buy(row)
            elif row["status"] == "exiting":
                self._settle_sells(row)
        self._save()

    def _settle_buy(self, row: dict) -> None:
        o = self._order(row["id"])
        if o is None:
            if row["submitted_at"][:10] < self._stamp()[:10]:                   # not today's: it may just be slow to appear
                row.update(status="not_filled")
                self._alarm("the broker has no record of the buy (account reset?)")
        elif self._over(o) and o.filled_qty:
            row.update(status="open", qty=o.filled_qty, entry_price=o.avg_fill_price, entry_at=self._when(o))
            self.say(f"  bought  {o.filled_qty} x {self.symbol} at ${o.avg_fill_price:.2f}")
        elif self._over(o):
            row.update(status="not_filled")
            self._alarm(f"the buy was {o.status}. This signal will not be tried again")

    def _settle_sells(self, row: dict) -> tuple[int, list]:
        """Goes through every sell ever sent for this buy, so a lost reply cannot make us sell twice.
        Returns (shares still to sell, those sells)."""
        sells = []
        while o := self._order(f"{self.sell_id}{row['signal_date']}-{len(sells) + 1}"):
            sells.append(o)
        left = row["qty"] - sum(o.filled_qty for o in sells)
        if not all(map(self._over, sells)):
            row.update(status="exiting")
        elif left <= 0:
            self._close(row, sells)
        elif row["status"] == "exiting":
            row.update(status="open")                   # still held: the next step tries again
            self._alarm(f"{left} shares still to sell (last order: {sells[-1].status if sells else 'unknown to the broker'}), will retry")
        return left, sells

    def _close(self, row: dict, sells: list) -> None:
        """Nothing sold = the shares left without us. We do not know the result and do not invent one."""
        sells = [o for o in sells if o.filled_qty]
        row.update(status="closed", exit_price=None, exit_at=self._stamp(), result_pct=None)
        row.pop("missing_since", None)
        if sells:
            price = sum(o.filled_qty * o.avg_fill_price for o in sells) / sum(o.filled_qty for o in sells)
            row.update(exit_price=round(price, 4), exit_at=self._when(sells[-1]), exit_order_id=sells[-1].broker_order_id,
                       result_pct=round(100 * (price / row["entry_price"] - 1), 3))
        self.say(f"  closed  {row['qty']} x {self.symbol}: " + (f"{row['result_pct']:+.2f}%" if sells else "result unknown"))

    def _not_ours(self, row: dict, sells: list) -> str | None:
        """Why the fund's shares in the account may be somebody else's. None = nothing speaks for that."""
        if self._order(row["id"]) is None:
            return "the broker has no record of our buy (account reset?)"
        known = {o.broker_order_id for o in sells}      # ours too, if somebody edited it in the dashboard: that changes its id
        for o in self.broker.recent_orders("", datetime.fromisoformat(row["entry_at"]), self.symbol):
            if o.side == "sell" and o.filled_qty and o.broker_order_id not in known and not o.client_order_id.startswith(self.sell_id):
                return f"{self.symbol} was sold by hand since we bought"
        return None

    def _sell(self, row: dict, outs: list[date]) -> None:
        if not any(str(d) > row["signal_date"] for d in outs):
            self.say(f"  hold    {row['qty']} x {self.symbol}")
            return
        left, sells = self._settle_sells(row)           # an earlier pass may have sold them and lost the reply
        if row["status"] != "open":
            return
        held, today = self._held(), self._stamp()[:10]
        if held < 1:                                    # gone, and not by us. Believed only if another day says so too
            if row.get("missing_since", today) != today:
                self._close(row, sells)
                self._alarm(f"{left} {self.symbol} shares left the account and we do not know their price")
            elif "missing_since" not in row:
                row["missing_since"] = today
                self._alarm(f"the {self.symbol} shares are not in the account; checking again next session")
            return
        row.pop("missing_since", None)
        # Exactly our number = only ours are here, so the usual sale does not depend on one more answer.
        if held != left and (why := self._not_ours(row, sells)):
            self._alarm(f"not selling {self.symbol}: {why}. Sell our {left} yourself if they are still there, then set the status "
                        f'of {row["signal_date"]} to "closed" in {self.ledger}')
            return
        if held < left:
            self._alarm(f"the account holds {held} {self.symbol} shares, not {left}. Selling those")
        self._send_sale(row, min(left, held), f"{self.sell_id}{row['signal_date']}-{len(sells) + 1}")
        row.update(status="exiting")
        self._save()

    def _buy(self, newest: DailyBar) -> None:
        signal = str(newest.day)
        if any(r["signal_date"] == signal or r["status"] in LIVE for r in self.rows):
            return                                      # done already, or the last trade is not over yet
        if is_paused() or not self.broker.market_is_open():     # closed during this pass: the order would wait for tomorrow
            self.say(f"  not buying {self.symbol}: paused, or the market has just closed")
            return
        if self._held() < 0:
            self._alarm(f"the account is short {self.symbol}. Buying would close that position, and it is not ours")
            return
        quantity = max(1, int(DOLLARS / newest.close))
        o = self.broker.place_share_order(self.symbol, "buy", quantity, self.buy_id + signal)
        self._add(signal, "entering", qty=quantity, entry_order_id=o.broker_order_id, submitted_at=self._stamp())

    def _note_rule(self, bars: list[DailyBar], outs: list[date]) -> None:
        """The official prices the rule trades at, also for signals we missed. We trade up to hours later, so
        this shows what being late costs. The price at which the rule sells is known one session after it."""
        for row in self.rows:
            signal = date.fromisoformat(row["signal_date"])
            if "rule_pct" in row or signal < bars[TREND_DAYS].day:
                continue
            off = next((d for d in outs if d > signal), None)
            row["rule_entry"], row["rule_exit"] = (next((getattr(b, price) for b in bars if d and b.day > d), None)
                                                   for d, price in ((signal, "open"), (off, self.sells_at)))
            if row["rule_exit"]:
                row["rule_pct"] = round(100 * (row["rule_exit"] / row["rule_entry"] - 1), 3)
