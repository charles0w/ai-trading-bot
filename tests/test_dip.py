"""The SPY dip test: its rule, every way a pass can go wrong, and whole seasons of bad luck."""
from __future__ import annotations

import json
import os
import random
import subprocess
import sys
from bisect import bisect_left, bisect_right
from collections import Counter
from dataclasses import replace
from datetime import date, datetime, time, timedelta, timezone
from functools import cache
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from atb import dip
from atb.dip import START, DipTrader, finished_bars, rule
from atb.paper import LIVE, TradeLog, WouldTrade
from test_paper import Exchange, call
from trader_core.broker.base import DailyBar, OrderResult, PositionSnapshot
from trader_core.execution import risk

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
NEW_YORK = ZoneInfo("America/New_York")
SESSIONS = [d for d in (date(2025, 6, 2) + timedelta(days=i) for i in range(1100)) if d.weekday() < 5 and d not in risk.US_MARKET_HOLIDAYS]
ID = "2027-01-22"                                       # the signal: SPY falls on Friday, January 22
MON, TUE, WED, THU, FRI = (datetime(2027, 1, d, 16, tzinfo=timezone.utc) for d in (25, 26, 27, 28, 29))      # 11:00 in New York


class Market(Exchange):
    """SPY rises 50 cents a day. `moves` adds a fall or a jump to single days. The last bar is today's, unfinished."""
    now, moves, price, partial, fate = MON, {date(2027, 1, 22): -10, date(2027, 1, 27): 20}, 700.0, 1.0, "filled"
    fate_at_close = "accepted"                          # an order for the closing auction waits for it (see test_bonds.py)

    def daily_bars(self, symbol, start):
        today, level, bars = self.now.astimezone(NEW_YORK).date(), 600.0, []
        for d in SESSIONS:
            level += 0.5 + self.moves.get(d, 0)
            if start.date() <= d <= today:
                bars.append(DailyBar(d, level - 0.2, self.partial if d == today else level))
        return bars

    def recent_orders(self, prefix, since, symbol=None):
        found = super().recent_orders(prefix, since)
        return [o for o in found if o.symbol == symbol and o.submitted_at > since] if symbol else found

    def by_hand(self, now, side, quantity):
        """The owner trades SPY himself, in the dashboard."""
        self.now = now
        self.place_share_order("SPY", side, quantity, f"hand-{now}")
        self.sent.pop()

    def place_share_order(self, symbol, side, quantity, client_order_id, at_close=False):
        assert client_order_id not in self.orders, "broker rejects a repeated client id"
        fate = self.fate_at_close if at_close else self.fate
        self.sent.append((side, symbol, quantity, client_order_id, "at the close")[:4 + at_close])
        if fate == "refused":
            raise ValueError("refused, and nothing is kept of it")
        got = {"filled": quantity, "partial": 4}.get(fate, 0)
        self.orders[client_order_id] = o = OrderResult(
            f"o{len(self.sent)}", "canceled" if fate == "partial" else fate, got, self.price if got else None,
            symbol=symbol, side=side, client_order_id=client_order_id, submitted_at=self.now,
            filled_at=self.now if fate == "filled" else None)
        left = (self.held[symbol].quantity if symbol in self.held else 0) + (got if side == "buy" else -got)
        assert left >= 0, "that would be a short position"
        self.held[symbol] = PositionSnapshot(symbol, left, 1.0, 1.0)
        if not left:
            del self.held[symbol]
        if self.die_after_send:
            self.die_after_send, error = False, self.die_after_send
            raise error
        return o


@pytest.fixture
def world(tmp_path):
    class World:
        ex, log, out = Market(), TradeLog(tmp_path / "dips.jsonl"), []

        def go(self, now=MON):
            self.ex.now = now
            t = DipTrader(self.ex, self.log, now=now, say=self.out.append)          # a new machine every time
            try:
                t.run()
            finally:
                self.rows, self.errors = self.log.load(), t.errors
            return self.rows[-1] if self.rows else None

        def sides(self): return [s[0] for s in self.ex.sent]
    w = World()
    w.ex.held["COP"] = PositionSnapshot("COP", 100, 125.0, 126.0)                   # not the bot's
    yield w
    assert w.ex.held["COP"].quantity == 100 and {s[1] for s in w.ex.sent} <= {"SPY"}


# ---- the rule ----

def research_rule(c, low=10):
    """rsi2() from the research that chose this rule, word for word but for the other funds."""
    np, pd = pytest.importorskip("numpy"), pytest.importorskip("pandas")
    c = pd.Series(c)
    ch = c.diff()
    a = {"alpha": 1 / 2, "adjust": False}
    up, dn = ch.clip(lower=0).ewm(**a).mean(), (-ch.clip(upper=0)).ewm(**a).mean()
    rsi = 100 - 100 / (1 + up / dn.replace(0, np.nan))
    rsi = rsi.fillna(100)
    long_, short_ = c.rolling(200).mean(), c.rolling(5).mean()
    on, state = np.full(len(c), np.nan), 0.0
    for t in range(200, len(c)):
        new = 1.0 if state == 0 and rsi.iloc[t] < low and c.iloc[t] > long_.iloc[t] else 0.0 if state == 1 and c.iloc[t] > short_.iloc[t] else state
        if new != state or t == 200:
            on[t] = new
        state = new
    return [t for t in range(200, len(c)) if on[t] == 1], [t for t in range(201, len(c)) if on[t] == 0]


def prices(seed: int, n: int) -> list[DailyBar]:
    """Made up, but it moves like SPY: 1% a day, a little upwards, and a fall is often half taken back."""
    r, close, last, bars = random.Random(seed), 500.0, 0.0, []
    for i in range(n):
        opens = close * (1 + r.gauss(0, 0.003))
        last = r.gauss(0.0007, 0.01) - 0.2 * last
        close = round(close * (1 + last), 2)
        bars.append(DailyBar(SESSIONS[0] + timedelta(days=i), round(opens, 2), close))
    return bars


@pytest.mark.parametrize("seed", range(5))
def test_the_rule_is_the_one_the_research_tested(seed):
    bars = prices(seed, 1500)
    day = {b.day: i for i, b in enumerate(bars)}
    turned_on, bounces = rule(bars)
    off = [next((b for b in bounces if b > d), None) for d in turned_on]
    on_research, off_research = research_rule([b.close for b in bars])
    known = day[bounces[0]]                             # before its first bounce the bot does not know if it is in or out
    assert len(turned_on) > 20 and known < 210
    assert [day[d] for d in turned_on] == [t for t in on_research if t > known]
    assert [day[d] for d in off if d] == [t for t in off_research if t > known]
    # The bot sees a window that moves on every day. It must find the same signals, wherever the window begins.
    for start in range(1, 900, 7):
        seen, bounces = rule(bars[start:start + 480])
        assert seen == [d for d in turned_on if bounces[0] < d <= bars[start + 479].day]


def test_in_or_out_is_said_in_words(world):
    for now, word in ((MON - timedelta(days=3), "out"), (MON, "in"), (WED, "in"), (THU, "out")):
        world.ex.now = now
        assert dip.describe(finished_bars(world.ex, now)).endswith(f"the rule is {word}")


# ---- a full life ----

def test_buys_the_dip_holds_and_sells_the_bounce(world):
    assert world.go(MON - timedelta(days=3)) is None and world.ex.sent == []        # Friday: it is still falling, nothing is decided
    row = world.go(MON)
    close = next(b.close for b in world.ex.daily_bars("SPY", MON - timedelta(days=9)) if str(b.day) == ID)
    assert (row["status"], row["entry_price"], row["qty"]) == ("open", 700.0, int(10_000 / close))
    assert world.ex.sent == [("buy", "SPY", row["qty"], f"atb-dip-buy-{ID}")]
    for now in (MON + timedelta(hours=1), TUE, WED):                                # Wednesday's jump counts once the session has ended
        assert world.go(now)["status"] == "open"
    world.ex.price = 714.0
    row = world.go(THU)
    assert (row["status"], row["exit_price"], row["result_pct"]) == ("closed", 714.0, 2.0) and "rule_pct" not in row
    assert world.ex.sent[1:] == [("sell", "SPY", row["qty"], f"atb-dip-sell-{ID}-1")]
    row = world.go(FRI)                                                             # now Thursday's official open is known too
    opens = {str(b.day): b.open for b in world.ex.daily_bars("SPY", MON - timedelta(days=9))}
    assert (row["rule_entry"], row["rule_exit"]) == (opens["2027-01-25"], opens["2027-01-28"])
    assert row["rule_pct"] == round(100 * (row["rule_exit"] / row["rule_entry"] - 1), 3)
    assert (row["entry_at"][:10], row["exit_at"][:10]) == ("2027-01-25", "2027-01-28")
    assert world.go(FRI + timedelta(hours=1)) == row and len(world.ex.sent) == 2 and world.errors == []


def test_one_share_if_a_share_costs_more_than_the_budget(world, monkeypatch):
    monkeypatch.setattr(dip, "DOLLARS", 500)
    assert world.go()["qty"] == 1


# ---- prices ----

def test_todays_unfinished_bar_is_not_a_close(world):
    world.ex.moves = {}
    for partial in (1.0, 9999.0):                                                   # a crash or a jump at noon decides nothing
        world.ex.partial = partial
        assert world.go(MON) is None and world.errors == []
    late = datetime(2027, 1, 26, 1, tzinfo=timezone.utc)                            # Monday 20:00 in New York, Tuesday in London
    world.ex.now = late
    assert finished_bars(world.ex, late)[-1].day == date(2027, 1, 22)


@pytest.mark.parametrize("cut", [lambda b: b[:-2], lambda b: b[-200:], lambda b: [], lambda b: b[:-20]])
def test_old_or_too_few_prices_stop_everything_and_raise_the_alarm(world, cut):
    world.go(MON)
    real = world.ex.daily_bars
    world.ex.daily_bars = lambda s, start: cut(real(s, start))
    assert world.go(THU)["status"] == "open" and "SPY dip test: ValueError: need 300" in world.errors[0]
    assert world.errors[0].endswith("trader_core/execution/risk.py")                # an unplanned holiday looks the same, so say where to add it
    world.ex.daily_bars = real
    assert world.go(THU)["status"] == "closed"


def test_a_holiday_or_a_weekend_is_not_a_gap(world):
    for now, last in ((datetime(2027, 1, 19, 16, tzinfo=timezone.utc), date(2027, 1, 15)), (MON, date(2027, 1, 22)),
                      (datetime(2027, 1, 23, 16, tzinfo=timezone.utc), date(2027, 1, 22))):
        world.ex.now = now
        assert finished_bars(world.ex, now)[-1].day == last


def test_a_buy_is_written_down_even_if_the_prices_are_gone(world):
    world.ex.fate = "accepted"
    assert world.go(MON)["status"] == "entering"
    o = world.ex.orders[f"atb-dip-buy-{ID}"]
    o.status, o.filled_qty, o.avg_fill_price = "filled", 14, 701.0
    world.ex.daily_bars = lambda *a: []
    assert (world.go(TUE)["status"], world.rows[0]["entry_price"]) == ("open", 701.0) and world.errors


# ---- too late ----

def test_a_missed_signal_is_counted_once_and_not_joined_late(world):
    for now in (TUE, TUE + timedelta(hours=1), THU, FRI):
        row = world.go(now)
        assert (row["status"], len(world.rows), world.ex.sent, world.errors) == ("missed", 1, [], [])
    assert row["rule_pct"] > 0                                                      # what it would have made


def test_a_signal_that_came_and_went_while_the_bot_was_off_is_counted_too(world):
    world.ex.moves = {**world.ex.moves, date(2027, 2, 10): -10}
    world.go(datetime(2027, 2, 11, 16, tzinfo=timezone.utc))
    assert [(r["signal_date"], r["status"]) for r in world.rows] == [(ID, "missed"), ("2027-02-10", "open")]


def test_signals_from_before_the_test_are_not_misses(world):
    world.ex.moves = {date(2026, 11, 5): -10, date(2026, 12, 31): -10}
    assert world.go(datetime(2027, 1, 4, 16, tzinfo=timezone.utc)) is None and world.ex.sent == []


def test_sells_however_late(world):
    world.go(MON)
    row = world.go(THU + timedelta(days=40))
    assert row["status"] == "closed" and row["rule_exit"] and world.sides() == ["buy", "sell"]


def test_after_a_very_long_break_no_opens_are_made_up(world):
    world.go(MON)
    row = world.go(datetime(2028, 5, 31, 16, tzinfo=timezone.utc))                  # the prices we ask for no longer reach back to the signal
    assert row["status"] == "closed" and "rule_pct" not in row


def test_an_old_trade_is_sold_before_the_next_one_is_bought(world):
    """No pass for two weeks. In that time the rule went out and, yesterday, in again."""
    world.go(MON)
    world.ex.moves = {**world.ex.moves, date(2027, 2, 10): -10}
    world.go(datetime(2027, 2, 11, 16, tzinfo=timezone.utc))
    assert [r["status"] for r in world.rows] == ["closed", "open"] and world.sides() == ["buy", "sell", "buy"]


def test_no_second_trade_while_the_first_is_still_being_sold(world):
    world.go(MON)
    world.ex.moves = {**world.ex.moves, date(2027, 2, 10): -10}
    world.ex.fate, now = "accepted", datetime(2027, 2, 11, 16, tzinfo=timezone.utc)
    assert world.go(now)["status"] == "exiting" and world.sides() == ["buy", "sell"]
    o = world.ex.orders[f"atb-dip-sell-{ID}-1"]
    o.status, o.filled_qty, o.avg_fill_price, world.ex.fate = "filled", world.rows[0]["qty"], 705.0, "filled"
    world.go(now + timedelta(hours=1))
    assert [r["status"] for r in world.rows] == ["closed", "open"]


# ---- lost replies, lost history, dead machines ----

@pytest.mark.parametrize("error", [ConnectionError("lost the reply"), KeyboardInterrupt()])        # the second one: the machine dies
@pytest.mark.parametrize("later", [timedelta(minutes=5), timedelta(days=1), timedelta(days=3)])
def test_a_buy_we_never_heard_back_about_is_found_and_not_repeated(world, error, later):
    world.ex.die_after_send = error
    try:
        world.go(MON)
        assert world.errors == ["SPY dip test: ConnectionError: lost the reply"]
    except KeyboardInterrupt:
        pass
    assert world.rows == [] and world.ex.held["SPY"].quantity > 0
    world.go(MON + later)
    assert "recovered" in world.errors[0] and world.sides()[:2] == (["buy", "sell"] if later.days == 3 else ["buy"])
    assert world.go(FRI)["status"] == "closed" and world.sides() == ["buy", "sell"] and "SPY" not in world.ex.held


@pytest.mark.parametrize("error", [ConnectionError("lost the reply"), KeyboardInterrupt()])
def test_a_sell_we_never_heard_back_about_is_not_repeated(world, error):
    world.go(MON)
    world.ex.held["SPY"] = replace(world.ex.held["SPY"], quantity=50)               # 50 or so: some are somebody else's now
    world.ex.die_after_send, world.ex.price, left = error, 714.0, 50 - world.rows[0]["qty"]
    try:
        world.go(THU)
    except KeyboardInterrupt:
        pass
    assert world.rows[0]["status"] == "open"
    world.ex.price = 1.0
    assert (world.go(THU + timedelta(hours=1))["result_pct"], world.sides()) == (2.0, ["buy", "sell"])
    assert world.ex.held["SPY"].quantity == left


@pytest.mark.parametrize("lost_on,found_on,status", [(MON, TUE, "open"), (MON, FRI, "closed"), (THU, FRI, "closed"), (THU, THU + timedelta(days=200), "closed")])
def test_a_lost_ledger_is_rebuilt_from_the_broker(world, lost_on, found_on, status):
    world.go(MON)
    world.ex.price = 714.0
    world.go(THU) if lost_on == THU else None
    world.log.path.unlink()
    world.ex.price = 714.0 if status == "closed" else 1.0
    row = world.go(found_on)
    assert (row["status"], row["entry_price"], len(world.rows)) == (status, 700.0, 1) and world.errors
    assert row.get("result_pct") == (2.0 if status == "closed" else None)
    assert row["entry_at"][:10] == "2027-01-25" and (lost_on != THU or row["exit_at"][:10] == "2027-01-28")      # when it filled, not when we found it
    assert world.sides() == (["buy", "sell"] if status == "closed" else ["buy"])


def test_a_rebuilt_ledger_is_in_order_and_knows_its_misses_too(world):
    world.ex.moves = {**world.ex.moves, date(2027, 2, 10): -10}
    world.go(datetime(2027, 2, 11, 16, tzinfo=timezone.utc))
    world.log.path.unlink()
    world.go(datetime(2027, 2, 11, 17, tzinfo=timezone.utc))
    assert [(r["signal_date"], r["status"]) for r in world.rows] == [(ID, "missed"), ("2027-02-10", "open")]


def test_a_buy_that_shows_up_after_we_called_it_missed_becomes_a_trade(world):
    world.ex.die_after_send = ConnectionError("lost the reply")
    world.go(MON)
    with patch.object(world.ex, "find_order_by_client_id", lambda cid: None), patch.object(world.ex, "recent_orders", lambda *a: []):
        assert world.go(TUE)["status"] == "missed"
    assert world.go(WED)["status"] == "open" and len(world.rows) == 1 and world.sides() == ["buy"]


def test_a_lost_buy_is_sold_even_if_a_corrected_price_took_its_signal_away(world):
    world.go(MON)
    world.log.path.unlink()
    world.ex.moves = {}                                                             # no fall, no signal
    assert world.go(TUE)["status"] == "closed" and world.sides() == ["buy", "sell"]


def test_if_the_broker_cannot_say_what_we_bought_nothing_is_bought(world):
    def down(*a): raise ConnectionError("500")
    for method in ("recent_orders", "find_order_by_client_id", "list_positions", "market_is_open", "daily_bars"):
        with patch.object(world.ex, method, down):
            assert world.go(MON) is None and len(world.errors) == 1, method
    assert world.ex.sent == [] and world.go(MON)["status"] == "open"


def test_shares_are_sold_even_if_the_broker_cannot_list_our_orders(world):
    def down(*a): raise ConnectionError("500")
    world.go(MON)
    world.ex.recent_orders = down
    assert world.go(THU)["status"] == "closed" and "so not buying" in world.errors[0] and len(world.errors) == 1


def test_without_that_list_other_peoples_shares_come_first(world):
    """30 shares are somebody else's. Only the list can tell if ours are still among them, so the sale waits for it."""
    world.ex.by_hand(MON - timedelta(hours=1), "buy", 30)
    world.go(MON)
    with patch.object(world.ex, "recent_orders", lambda *a: (_ for _ in ()).throw(ConnectionError("500"))):
        assert world.go(THU)["status"] == "open" and world.errors
    assert world.go(THU + timedelta(hours=1))["status"] == "closed" and world.ex.held["SPY"].quantity == 30


def test_an_order_the_broker_is_slow_to_show_is_not_sent_again(world):
    real = world.ex.find_order_by_client_id
    world.ex.find_order_by_client_id = lambda cid: None
    assert world.go(MON)["status"] == "entering"
    assert world.go(MON + timedelta(minutes=5))["status"] == "entering" and world.sides() == ["buy"]
    world.ex.find_order_by_client_id = real
    assert world.go(MON + timedelta(hours=1))["status"] == "open" and world.errors == []


def test_an_account_reset_ends_the_trade(world):
    world.ex.fate = "accepted"
    world.go(MON)
    world.ex.orders, world.ex.fate = {}, "filled"
    assert world.go(TUE)["status"] == "not_filled" and "no record" in world.errors[0]
    world.go(TUE)
    assert world.errors == [] and world.sides() == ["buy"]


# ---- orders that do not fill ----

@pytest.mark.parametrize("fate", ["rejected", "canceled", "expired"])
def test_a_buy_that_does_not_fill_is_recorded_and_not_repeated(world, fate):
    world.ex.fate = fate
    assert world.go(MON)["status"] == "not_filled" and fate in world.errors[0]
    world.ex.fate = "filled"
    for now in (MON + timedelta(hours=1), TUE):
        assert world.go(now)["status"] == "not_filled" and world.errors == []
    assert world.sides() == ["buy"]


def test_a_buy_the_broker_refuses_outright_is_tried_again_in_the_same_session_only(world):
    real = world.ex.place_share_order
    world.ex.place_share_order = lambda *a: (_ for _ in ()).throw(ValueError("insufficient buying power"))
    assert world.go(MON) is None and "buying power" in world.errors[0]
    world.ex.place_share_order = real
    assert world.go(MON + timedelta(hours=1))["status"] == "open"


@pytest.mark.parametrize("fate", ["rejected", "canceled", "expired"])
def test_a_sell_that_does_not_fill_is_tried_again(world, fate):
    world.go(MON)
    world.ex.fate = fate
    assert world.go(THU)["status"] == "open" and "will retry" in world.errors[0]
    world.ex.fate = "filled"
    row = world.go(THU + timedelta(hours=1))
    assert row["status"] == "closed" and world.errors == []
    assert [s[3] for s in world.ex.sent[1:]] == [f"atb-dip-sell-{ID}-1", f"atb-dip-sell-{ID}-2"]


def test_half_a_fill_counts_and_the_rest_is_sold_next(world):
    world.ex.fate = "partial"                                                       # 4 shares, then the order is canceled
    assert (world.go(MON)["status"], world.rows[0]["qty"]) == ("open", 4)
    world.rows[0]["qty"] = 10                                                       # as if 10 had been bought
    world.ex.held["SPY"] = replace(world.ex.held["SPY"], quantity=10)
    world.log.save(world.rows)
    world.go(THU)
    world.ex.fate, world.ex.price = "filled", 800.0
    row = world.go(THU + timedelta(hours=1))
    assert [s[2] for s in world.ex.sent[1:]] == [10, 6] and "SPY" not in world.ex.held
    assert (row["status"], row["exit_price"]) == ("closed", (4 * 700 + 6 * 800) / 10)


def test_a_part_fill_is_dated_by_the_day_it_was_sent(world):
    """The rest expires in the evening, and such an order has no time of its fill."""
    world.ex.fate = "accepted"
    world.go(MON)
    o = world.ex.orders[f"atb-dip-buy-{ID}"]
    o.status, o.filled_qty, o.avg_fill_price = "expired", 4, 700.0
    row = world.go(TUE)
    assert (row["status"], row["qty"], row["entry_at"][:10]) == ("open", 4, "2027-01-25")


@pytest.mark.parametrize("side,sent,next_day", [("buy", MON, TUE), ("sell", THU, FRI)])
def test_an_order_that_hangs_for_days_raises_the_alarm(world, side, sent, next_day):
    """Alpaca sometimes leaves one unfinished. Until somebody cancels it, nothing is sold and nothing else is bought."""
    world.go(MON) if side == "sell" else None
    world.ex.fate = "pending_cancel"
    for now in (sent, sent + timedelta(hours=1)):
        assert world.go(now)["status"] in ("entering", "exiting") and world.errors == []       # the same day: be patient
    for now in (next_day, next_day + timedelta(hours=1)):
        world.go(now)
        assert len(world.errors) == 1 and f"the {side} order of {sent:%Y-%m-%d} is still not over (pending_cancel)" in world.errors[0]
    assert world.sides()[-1] == side and len(world.ex.sent) == (1 if side == "buy" else 2)
    world.ex.orders[world.ex.sent[-1][3]].status, world.ex.fate = "canceled", "filled"
    for hours in (2, 3):
        assert world.go(next_day + timedelta(hours=hours))["status"] == ("not_filled" if side == "buy" else "closed")
    assert world.errors == []


def test_a_fill_without_a_price_waits_for_the_price(world):
    real = world.ex.place_share_order

    def no_price_yet(*a): real(*a).avg_fill_price = None
    world.ex.place_share_order = lambda *a: no_price_yet(*a) or world.ex.orders[a[3]]
    assert world.go(MON)["status"] == "entering"
    world.ex.orders[f"atb-dip-buy-{ID}"].avg_fill_price = 700.0
    assert world.go(TUE)["status"] == "open"
    assert world.go(THU)["status"] == "exiting"
    world.ex.orders[f"atb-dip-sell-{ID}-1"].avg_fill_price = 707.0
    assert world.go(THU + timedelta(hours=1))["result_pct"] == 1.0 and world.sides() == ["buy", "sell"]


# ---- never somebody else's shares ----

def test_sells_only_what_it_bought(world):
    world.ex.held["SPY"] = PositionSnapshot("SPY", 30, 500.0, 700.0)
    qty = world.go(MON)["qty"]
    assert world.ex.held["SPY"].quantity == 30 + qty
    world.go(THU)
    assert world.ex.held["SPY"].quantity == 30 and world.ex.sent[-1][2] == qty


def test_sells_no_more_than_the_account_holds(world):
    world.go(MON)
    world.ex.held["SPY"] = replace(world.ex.held["SPY"], quantity=5)
    world.ex.price = 714.0
    world.go(THU)
    assert world.ex.sent[-1][2] == 5 and "holds 5 SPY shares" in world.errors[0]
    world.go(THU + timedelta(hours=1))
    row = world.go(FRI)                                                             # the others are really gone
    assert (row["status"], row["result_pct"]) == ("closed", 2.0) and "left the account" in world.errors[0] and world.sides() == ["buy", "sell"]


def test_after_ours_were_sold_by_hand_somebody_elses_are_left_alone(world):
    """Switched off, sold by hand as docs/fund-rules.md allows, and weeks later switched on again."""
    qty = world.go(MON)["qty"]
    world.ex.by_hand(TUE, "sell", qty)
    world.ex.by_hand(WED, "buy", 30)
    row = world.go(THU)
    assert row["status"] == "open" and "not selling SPY" in world.errors[0] and 'set the status of 2027-01-22 to "closed" in data/dip_trades.jsonl' in world.errors[0]
    world.log.path.unlink()                                                         # deleting the line does not help: the broker knows the buy
    assert world.go(THU + timedelta(hours=1))["status"] == "open" and "not selling SPY" in world.errors[-1]
    world.log.save([{**world.rows[0], "status": "closed"}])                         # what the alarm asks for
    world.go(FRI)
    assert world.errors == [] and world.sides() == ["buy"] and world.ex.held["SPY"].quantity == 30


def test_the_owner_may_trade_his_own_spy_shares_before_and_buy_more_during_a_trade(world):
    world.ex.by_hand(MON - timedelta(hours=2), "buy", 40)
    world.ex.by_hand(MON - timedelta(hours=1), "sell", 10)
    world.go(MON)
    world.ex.by_hand(TUE, "buy", 5)
    assert world.go(THU)["status"] == "closed" and world.errors == [] and world.ex.held["SPY"].quantity == 35


def test_our_own_sell_is_not_taken_for_somebody_elses_after_an_edit_in_the_dashboard(world):
    """An edited order gets a new id, which says nothing about us any more."""
    world.ex.by_hand(MON - timedelta(hours=1), "buy", 30)
    qty = world.go(MON)["qty"]
    world.ex.fate = "partial"                                                       # 4 shares, then it is canceled
    world.go(THU)
    ours = world.ex.orders[f"atb-dip-sell-{ID}-1"]
    world.ex.orders["edited"] = replace(ours, broker_order_id="edited", client_order_id="edited")
    ours.status, ours.filled_qty, ours.replaced_by, world.ex.fate = "replaced", 0, "edited", "filled"
    assert world.go(FRI)["status"] == "closed" and world.ex.sent[-1][2] == qty - 4 and world.ex.held["SPY"].quantity == 30


def test_shares_in_a_new_account_are_not_ours(world):
    """A paper account can be reset. Its old orders are gone then, and our history is not."""
    world.go(MON)
    world.ex.orders, world.ex.held = {}, {"COP": world.ex.held["COP"]}
    world.ex.by_hand(TUE, "buy", 30)
    assert world.go(THU)["status"] == "open" and "account reset?" in world.errors[0] and world.ex.held["SPY"].quantity == 30


@pytest.mark.parametrize("left", [0, -3])
def test_shares_that_vanished_get_no_invented_result(world, left):
    world.go(MON)
    world.ex.held["SPY"] = replace(world.ex.held["SPY"], quantity=left)
    assert world.go(THU)["status"] == "open" and "checking again" in world.errors[0]
    assert world.go(THU + timedelta(hours=1))["status"] == "open" and world.errors == []       # one alarm, not one an hour
    row = world.go(FRI)
    assert (row["status"], row["exit_price"], row["result_pct"]) == ("closed", None, None) and world.errors
    assert world.sides() == ["buy"]


def test_shares_missing_for_one_day_are_sold_when_they_are_back(world):
    world.go(MON)
    spy = world.ex.held.pop("SPY")
    world.go(THU)
    world.ex.held["SPY"] = spy
    row = world.go(FRI)
    assert row["status"] == "closed" and row["result_pct"] == 0.0 and "missing_since" not in row


def test_does_not_close_somebody_elses_short_position(world):
    world.ex.held["SPY"] = PositionSnapshot("SPY", -20, 700.0, 700.0)
    assert world.go(MON) is None and world.ex.sent == [] and "short" in world.errors[0]


# ---- stopping it ----

def test_the_pause_flag_stops_buys_but_not_sells(world):
    flag = risk.PAUSE_FLAG
    flag.touch()
    assert world.go(MON) is None and "paused" in world.out[-1] and world.errors == []
    flag.unlink()
    assert world.go(MON + timedelta(hours=1))["status"] == "open"                   # still Monday, so not too late
    flag.touch()
    assert world.go(THU)["status"] == "closed"


def test_does_not_buy_when_the_market_closed_during_the_pass(world):
    world.ex.is_open = False                                                        # the order would wait for Tuesday's open
    assert world.go(MON) is None and world.ex.sent == [] and world.errors == []


# ---- the hourly script ----

@pytest.fixture
def script(monkeypatch, tmp_path):
    import paper_trade as mod

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None): return ex.now
    ex, seen = Market(), {}
    monkeypatch.chdir(tmp_path)
    (tmp_path / "data").mkdir()
    (tmp_path / "data/predictions.jsonl").write_text(json.dumps(call(day=date.today().isoformat()).__dict__) + "\n")
    for k in ("ATB_ANALYST", "ATB_DIP"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("ATB_BONDS", "off")                                          # the bond test has its own tests: test_bonds.py
    for k in ("ALPACA_API_KEY", "ALPACA_SECRET_KEY"):
        monkeypatch.setenv(k, "x")
    monkeypatch.setattr(mod, "AlpacaBroker", lambda *a, **k: seen.update(k) or ex)
    monkeypatch.setattr(mod.time, "sleep", lambda s: None)
    monkeypatch.setattr("atb.paper.approve", lambda **k: (True, "ok"))              # the option trader runs on the real clock
    monkeypatch.setattr("atb.dip.datetime", Clock)

    def go(*args):
        monkeypatch.setattr(sys, "argv", ["paper_trade.py", *args])
        try:
            mod.main()
        except SystemExit as e:
            return e.code
    return SimpleNamespace(go=go, ex=ex, mod=mod, mp=monkeypatch, options=Path("data/paper_trades.jsonl"), dips=Path("data/dip_trades.jsonl"))


def no_clock(rows):
    """The option trader stamps its rows with the real time."""
    return [{k: v for k, v in r.items() if not k.endswith("_at")} for r in rows]


def test_the_dip_test_has_its_turn_after_the_option_trades_are_saved(script, capsys):
    at_the_time, real = [], script.ex.daily_bars
    script.ex.daily_bars = lambda *a: at_the_time.append(script.options.read_text()) or real(*a)
    assert script.go("--execute") is None
    assert at_the_time == [script.options.read_text()] and json.loads(at_the_time[0])["status"] == "open"
    assert json.loads(script.dips.read_text())["status"] == "open" and [s[1][:3] for s in script.ex.sent] == ["AAP", "SPY"]
    assert "the rule is in" in capsys.readouterr().out


@pytest.mark.parametrize("broken", ["daily_bars", "place_share_order", "ledger", "rule", "fate"])
def test_whatever_breaks_in_the_dip_test_the_option_trades_stay_the_same(script, capsys, broken):
    def down(*a, **k): raise ConnectionError("403")
    script.mp.setenv("ATB_DIP", "off")
    assert script.go("--execute") is None and not script.dips.exists()
    without, orders = TradeLog(script.options).load(), list(script.ex.sent)
    script.options.unlink()
    script.ex.orders, script.ex.held, script.ex.sent = {}, {}, []
    script.mp.setenv("ATB_DIP", "on")
    if broken == "ledger":
        script.dips.write_text('{"id": "half a li')
    elif broken == "rule":
        script.mp.setattr(dip, "rule", down)
    elif broken == "fate":
        script.ex.fate = "rejected"
    else:
        setattr(script.ex, broken, down)
    assert script.go("--execute") == 1                                              # red, but only after everything was saved
    assert "::error title=paper trade::SPY dip test: " in capsys.readouterr().out
    assert no_clock(TradeLog(script.options).load()) == no_clock(without) and [o for o in script.ex.sent if o[1] != "SPY"] == orders


def test_an_option_trader_that_stops_early_does_not_take_the_dip_test_with_it(script):
    script.mp.setattr(script.mod.PaperTrader, "run", lambda *a, **k: 1 / 0)
    assert script.go("--execute") == 1 and json.loads(script.dips.read_text())["status"] == "open"


@pytest.mark.parametrize("broken", ["note_prices", "daily_run_is_missing"])
def test_nor_does_an_error_in_what_comes_after_the_option_trades(script, capsys, broken):
    script.mp.setattr(script.mod.PaperTrader if broken == "note_prices" else script.mod, broken, lambda *a: 1 / 0)
    assert script.go("--execute") == 1 and json.loads(script.dips.read_text())["status"] == "open"
    assert "::error title=paper trade::ZeroDivisionError" in capsys.readouterr().out


@pytest.mark.parametrize("damage", ['{"id": "half a li', '"text"', '{"id": "x", "signal_date": "2027-01-22"}', "<<<<<<< HEAD"])
def test_a_damaged_history_is_named_and_does_not_matter_while_switched_off(script, capsys, damage):
    script.ex.held["COP"] = PositionSnapshot("COP", 100, 125.0, 126.0)
    script.dips.write_text(damage + "\n")
    assert script.go("--execute") == 1
    out = capsys.readouterr().out
    assert "data/dip_trades.jsonl is damaged. Repair it" in out and "100 x COP (not managed by the bot)" in out
    assert "SPY" not in [o[1] for o in script.ex.sent] and script.dips.read_text() == damage + "\n"
    script.mp.setenv("ATB_DIP", "off")
    assert script.go("--execute") is None


def test_a_dry_run_sends_and_saves_nothing(script, capsys):
    assert script.go() is None
    assert script.ex.sent == [] and not script.dips.exists() and not script.options.exists()
    said = capsys.readouterr().out
    script.go("--execute")
    qty = json.loads(script.dips.read_text())["qty"]
    assert f"dry run: would buy {qty} x SPY" in said
    before, script.ex.now = script.dips.read_text(), THU
    script.options.unlink()                                                         # so the warning can only be about SPY
    script.ex.orders = {k: o for k, o in script.ex.orders.items() if "-dip-" in k}
    script.go()
    out = capsys.readouterr().out
    assert f"dry run: would sell {qty} x SPY" in out and "nothing will sell them" in out
    assert script.dips.read_text() == before and [s[0] for s in script.ex.sent] == ["buy", "buy"]


@pytest.mark.parametrize("word", ["off", "OFF "])
def test_switched_off_it_asks_and_does_nothing_but_says_so_if_it_holds_shares(script, capsys, word):
    script.mp.setenv("ATB_DIP", word)
    script.ex.daily_bars = script.ex.place_share_order = None                       # a call would crash
    assert script.go("--execute") is None and not script.dips.exists() and "dip test" not in capsys.readouterr().out
    script.dips.write_text(json.dumps({"id": f"atb-dip-buy-{ID}", "signal_date": ID, "status": "open", "qty": 14}) + "\n")
    script.ex.now = THU
    assert script.go("--execute") is None and "ATB_DIP is off, so nothing will sell it. If you sold it by hand" in capsys.readouterr().out


@pytest.mark.parametrize("word,runs", [("", True), ("1", True), (" On", True), ("0", False), ("false", False), ("'off'", False), ("stop", False)])
def test_only_on_means_on(script, capsys, word, runs):
    """Somebody who types 0 wants it to stop. A word we do not know stops it too, and says so."""
    script.mp.setenv("ATB_DIP", word)
    script.go("--execute")
    assert script.dips.exists() == runs and ("::warning title=paper trade::ATB_DIP is " in capsys.readouterr().out) != runs


def test_the_account_list_says_whose_spy_shares_they_are(script, capsys):
    script.go("--execute")
    qty = json.loads(script.dips.read_text())["qty"]
    script.go("--check")
    out = capsys.readouterr().out
    assert out.count(f"{qty} x SPY (dip test)") == 2
    dips = TradeLog(script.dips).load()
    script.ex.held["SPY"] = PositionSnapshot("SPY", qty + 3, 1.0, 1.0)
    assert f"{qty + 3} x SPY (dip test {qty}, not managed by the bot 3)" in script.mod.holdings(script.ex, [], dips)
    script.ex.held["SPY"] = PositionSnapshot("SPY", -3, 1.0, 1.0)
    assert "-3 x SPY (not managed by the bot)" in script.mod.holdings(script.ex, [], dips)
    script.ex.held["SPY"] = PositionSnapshot("SPY", qty + 3, 1.0, 1.0)
    assert f"{qty + 3} x SPY (not managed by the bot)" in script.mod.holdings(script.ex, [])


def test_the_check_reads_the_prices_and_says_in_or_out(script, capsys):
    script.mp.setattr(script.mod, "datetime", dip.datetime)
    assert script.go("--check") is None
    out = capsys.readouterr().out
    assert "CHECK ok   SPY daily closes for the dip test: 4" in out and "on 2027-01-22, the rule is in" in out
    real = script.ex.daily_bars
    script.ex.daily_bars = lambda *a: real(*a)[:-3]
    code = script.go("--check")
    assert code.startswith("::error::The SPY dip test would not work yet") and "option trades are not affected" in code
    assert "CHECK FAIL SPY daily closes" in capsys.readouterr().out
    with patch.object(script.ex, "options_level", lambda: 1):
        assert script.go("--check").startswith("::error::Paper trading would not work yet: options level is 2 or higher, SPY daily closes")
    script.mp.setenv("ATB_DIP", "off")
    assert script.go("--check") is None and script.ex.sent == []                    # what is off cannot be broken


# ---- saving and reporting ----

@pytest.mark.skipif(os.name == "nt", reason="needs bash")
@pytest.mark.parametrize("files", [[], ["paper"], ["dip"], ["paper", "dip"], ["bond"], ["paper", "dip", "bond"]])
def test_the_workflow_saves_every_history(tmp_path, files):
    pytest.importorskip("yaml")
    from test_workflows import run, step
    (tmp_path / "data").mkdir()
    for f in files:
        (tmp_path / f"data/{f}_trades.jsonl").write_text("{}\n")
    code, out = run('git() { [ "$1" != diff ] && echo "git $*"; }\n' + step("paper-trade.yml", "Commit")["run"], tmp_path)
    assert code == 0 and ("git push" in out) == bool(files)
    assert [x for x in out.splitlines() if x.startswith("git add")] == [f"git add -f data/{f}_trades.jsonl" for f in files]


@pytest.mark.skipif(os.name == "nt", reason="needs bash")
@pytest.mark.parametrize("by_hand", [None, "predictions", "bond_trades", "dip_trades", "paper_trades"])
def test_a_history_edited_by_hand_during_a_pass_does_not_cost_the_other_one(tmp_path, by_hand):
    """With real git. Two changes to one line cannot be merged. The option trades must still be saved."""
    names = ("paper_trades", "dip_trades", "bond_trades")
    pytest.importorskip("yaml")
    from test_workflows import run, step

    def git(where, *a):
        return subprocess.run(["git", "-c", "user.name=a", "-c", "user.email=a@b", *a], cwd=tmp_path / where, check=True, capture_output=True, text=True).stdout

    def write(where, name, text):
        (tmp_path / where / "data").mkdir(exist_ok=True)
        (tmp_path / where / f"data/{name}.jsonl").write_text(text)
    git(".", "init", "-q", "--bare", "-b", "main", "origin")
    git(".", "clone", "-q", "origin", "owner")
    git("owner", "checkout", "-q", "-B", "main")
    for name in names:
        write("owner", name, "old\n")
    git("owner", "add", "-f", "data")
    git("owner", "commit", "-qm", "before")
    git("owner", "push", "-q", "origin", "main")
    git(".", "clone", "-q", "origin", "job")
    if by_hand:
        write("owner", by_hand, "by hand\n")
        git("owner", "add", "-f", "data")
        git("owner", "commit", "-qm", "by hand")
        git("owner", "push", "-q", "origin", "main")
    for name in names:
        write("job", name, "new\n")
    code, out = run("sleep() { :; }\n" + step("paper-trade.yml", "Commit")["run"], tmp_path / "job")
    lost = by_hand if by_hand in names else None
    assert code == bool(lost) and ("::error::Could not save" in out) == bool(lost)
    saved = {name: git("origin", "show", f"main:data/{name}.jsonl") for name in names}
    assert saved["paper_trades"] == ("by hand\n" if lost == "paper_trades" else "new\n")
    assert saved["dip_trades"] == {"dip_trades": "by hand\n", "paper_trades": "old\n"}.get(lost, "new\n")
    assert saved["bond_trades"] == {None: "new\n", "bond_trades": "by hand\n"}.get(lost, "old\n")        # asked from the broker again


def test_the_workflow_passes_the_switch_on():
    for name, file in (("ATB_DIP", "dip_trades"), ("ATB_BONDS", "bond_trades")):
        assert f"{name}: ${{{{ vars.{name} || 'on' }}}}" in (ROOT / ".github/workflows/paper-trade.yml").read_text()
        assert f"!/data/{file}.jsonl" in (ROOT / ".gitignore").read_text().splitlines()


def test_the_weekly_report_compares_us_with_the_rule_and_with_ordinary_days(monkeypatch, tmp_path):
    import weekly_eval as we
    monkeypatch.setattr(we, "DIPS", tmp_path / "d.jsonl")
    assert "0 trades closed, 0 missed" in we.dip_section() and "about 180 trades, some 20 years" in we.dip_section()
    trade = {"status": "closed", "result_pct": 1.0, "rule_pct": 1.2, "entry_at": "2027-01-25T16:00:00+00:00", "exit_at": "2027-01-28T15:00:00+00:00"}
    (tmp_path / "d.jsonl").write_text("".join(json.dumps(r) + "\n" for r in [
        trade, {**trade, "result_pct": -0.5, "rule_pct": -0.4, "exit_at": "2027-02-01T15:00:00+00:00"}, {**trade, "result_pct": None},
        {"status": "missed", "rule_pct": 9.0}, {"status": "not_filled"}, {"status": "open"}]))
    out = we.render(we.scorecard([]), "ok")
    assert "3 trades closed, 1 missed, 1 not filled, 1 open. Average per trade: +0.25% for us, +0.40% for the rule" in out
    assert "+0.17% for a normal stretch" in out and "1 closed trade(s) left out" in out         # 3 and 5 sessions of 0.043%


# ---- whole seasons of bad luck, like season_sim.py but small ----

# How often each thing goes wrong, every time it could. A season multiplies these by 0, 1, 2 or 4.
FAULTS = {
    "no answer": 0.01, "killed": 0.005, "request lost": 0.03, "reply lost": 0.08, "rejected": 0.05, "canceled": 0.05, "slow fill": 0.15,
    "edited by hand": 0.02, "slow to appear": 0.05, "price comes later": 0.05, "empty account": 0.03, "old prices": 0.03,
    "history lost": 0.1, "bot off": 0.02, "paused": 0.03,
}


PLAYED = 140                                            # sessions in one season


class Down(Exception): """No answer from the broker."""
class Killed(BaseException): """Not an Exception, so the bot cannot catch it: the machine is gone."""


class Season:
    """The fund, the broker and the account. What is stored here is the truth. What the bot is told may not be."""
    Trader, rule = DipTrader, staticmethod(rule)

    def __init__(self, seed: int):
        self.rng = r = random.Random(seed)
        self.rough, self.problems, self.count = r.choice([0, 1, 1, 2, 4]), [], Counter()
        self.bars = [b._replace(day=d) for b, d in zip(prices(seed, len(SESSIONS)), SESSIONS)]
        last = SESSIONS.index(self.Trader.start) + PLAYED - 20                  # from here it only rises, so every trade comes to its end
        self.bars[last:] = [DailyBar(d, 1000.0 + i, 1000.5 + i) for i, d in enumerate(SESSIONS[last:])]
        self.signals, self.outs = self.rule(self.bars)
        self.orders, self.pending, self.saved, self.sent = {}, [], [], []
        self.calm = not self.rough
        self.ours, self.theirs = Counter(), r.choice([0, 0, 7, 40])             # shares we hold per signal; somebody else's
        self.cash, self.lied_on = Counter(), date.min                           # what each trade has cost or made

    def bad(self, problem, detail=""): self.problems.append(f"{problem}: {detail} ({self.now:%Y-%m-%d %H:%M})")

    def chance(self, fault):
        hit = self.rng.random() < FAULTS[fault] * self.rough
        self.count[fault] += hit
        return hit

    def request(self):
        """Every request starts here: a few seconds pass, and things break."""
        self.now += timedelta(seconds=self.rng.uniform(0, 5))
        if self.chance("killed"):
            self.dead = True
            raise Killed
        if self.chance("no answer"):
            raise Down("502")

    # ---- the broker ----

    def daily_bars(self, symbol, start):
        self.request()
        today = self.now.astimezone(NEW_YORK).date()
        bars = self.bars[bisect_left(SESSIONS, start.date()):bisect_right(SESSIONS, today)]
        bars[-1] = bars[-1]._replace(close=self.rng.uniform(1, 2000))           # today is not over
        self.old_prices = self.chance("old prices")
        return bars[:-3] if self.old_prices else bars

    def market_is_open(self):
        self.request()
        return self.now < self.closes

    def list_positions(self):
        self.request()
        # The bot believes an empty account once two different days say so, so lies are kept 30 days apart.
        lie = (self.now.date() - self.lied_on).days not in range(1, 31) and self.chance("empty account")
        if lie:
            self.lied_on = self.now.date()
        held = 0 if lie else sum(self.ours.values()) + self.theirs
        return [PositionSnapshot("COP", 100, 125.0, 126.0)] + [PositionSnapshot(self.Trader.symbol, held, 1.0, 1.0)] * (held != 0)

    def answer(self, o):
        return replace(o, avg_fill_price=None) if o.raw["price_known"] and self.now < o.raw["price_known"] else replace(o)

    def find_order_by_client_id(self, cid):
        self.request()
        o = self.orders.get(cid)
        return None if o is None or (o.raw["hidden"] and self.now < o.raw["at"] + timedelta(minutes=10)) else self.answer(o)

    def recent_orders(self, prefix, since, symbol=None):
        self.request()
        return [self.answer(o) for c, o in self.orders.items() if c.startswith(prefix) and o.raw["at"] > since and o.symbol == symbol]

    def owner_trades(self):
        """Somebody else buys the fund, or sells his own. He sells none while we hold some: then nobody could say whose they were."""
        want, cid = self.rng.choice([0, 7, 40]), f"owner-{len(self.orders)}"
        if want > self.theirs or want < self.theirs and not sum(self.ours.values()):
            side = "buy" if want > self.theirs else "sell"
            self.orders[cid] = OrderResult(cid, "filled", abs(want - self.theirs), 1.0, symbol=self.Trader.symbol, client_order_id=cid, side=side, submitted_at=self.now,
                                           raw={"at": self.now, "side": side, "signal": None, "price_known": None, "hidden": False})
            self.theirs = want

    def get_order(self, oid):
        self.request()
        return self.answer(next(o for o in self.orders.values() if o.broker_order_id == oid))

    def place_share_order(self, symbol, side, quantity, cid, at_close=False):
        self.request()
        if self.chance("request lost"):
            raise Down("the order never arrived")
        if cid in self.orders:
            raise ValueError("client_order_id must be unique")
        signal, n = date.fromisoformat(cid.removeprefix(self.Trader.buy_id).removeprefix(self.Trader.sell_id)[:10]), len(self.orders)
        self.check_order(symbol, side, quantity, signal, at_close)
        o = OrderResult(f"order-{n}", "accepted", symbol=symbol, client_order_id=cid, raw={
            "at": self.now, "side": side, "signal": signal, "at_close": at_close, "left": quantity, "price_known": None, "hidden": self.chance("slow to appear"),
            "fate": next((f for f in ("rejected", "canceled", "slow fill") if self.chance(f)), "")}, side=side, submitted_at=self.now)
        self.orders[cid] = working = o
        self.sent.append(o)
        if self.chance("edited by hand"):
            working = self.orders[f"hand-{n}"] = replace(o, broker_order_id=f"hand-{n}", client_order_id=f"hand-{n}")
            o.status, o.replaced_by = "replaced", working.broker_order_id
        self.pending.append(working)
        if self.rng.random() < 0.7:
            self.work()
        if self.chance("reply lost"):
            self.dead = self.rng.random() < 0.5
            raise (Killed if self.dead else Down)("the order arrived, the answer did not")
        return self.answer(o)

    def work(self):
        """The exchange looks at every waiting order."""
        for o in list(self.pending) if self.now < self.closes else []:
            fate, some = o.raw["fate"], self.rng.randint(0, o.raw["left"] - 1)
            if fate in ("rejected", "canceled"):
                self.finish(o, fate, some if fate == "canceled" else 0)
            elif not o.raw["at_close"] and (fate != "slow fill" or self.rng.random() < 0.3):
                self.finish(o, "filled", o.raw["left"])

    def end_of_day(self):
        """The closing auction. What is still left then expires."""
        self.now = self.closes
        for o in [o for o in self.pending if o.raw["at"] < self.closes]:
            filled = o.raw["at_close"] and o.raw["fate"] != "slow fill"
            self.finish(o, *(("filled", o.raw["left"]) if filled else ("expired", 0)))

    def finish(self, o, status, shares):
        self.pending.remove(o)
        o.status, o.filled_qty = status, shares
        if shares:
            sign = 1 if o.raw["side"] == "buy" else -1
            o.avg_fill_price, o.filled_at = round(self.rng.uniform(400, 900), 2), self.now
            if self.now == self.closes:
                o.avg_fill_price = self.bars[SESSIONS.index(self.now.date())].close
            o.raw["price_known"] = self.now + timedelta(hours=self.rng.choice([1, 30])) if self.chance("price comes later") else None
            self.ours[o.raw["signal"]] += sign * shares
            self.cash[o.raw["signal"]] -= sign * shares * o.avg_fill_price

    # ---- what must never happen ----

    def check_order(self, symbol, side, quantity, signal, at_close):
        today = self.now.astimezone(NEW_YORK).date()
        before = SESSIONS[:SESSIONS.index(today)]
        waiting = [o for o in self.pending if o.raw["side"] == side]
        if symbol != self.Trader.symbol or quantity < 1:
            self.bad("wrong order", f"{side} {quantity} {symbol}")
        if self.old_prices:
            self.bad("traded on old prices")
        if side == "buy":
            if signal != before[-1] or signal not in self.signals:
                self.bad("bought on the wrong day", signal)
            if waiting or any(o.raw["side"] == "buy" and o.raw["signal"] == signal for o in self.orders.values()):
                self.bad("bought twice", signal)
            if sum(self.ours.values()) or self.pending:
                self.bad("two trades at once", signal)
            if self.paused:
                self.bad("bought while paused", signal)
            close = self.bars[len(before) - 1].close
            if not 10_000 - close < quantity * close <= 10_000:
                self.bad("wrong size", quantity)
        else:
            if waiting or quantity > self.ours[signal]:
                self.bad("sold shares that are not its own", f"{quantity} of {self.ours[signal]}, sent {today}")
            if not any(signal < d < today for d in self.outs):
                self.bad("sold too early", signal)

    def check_pass(self, bot, died):
        """Straight after a pass in which nothing went wrong: did it do what it had to?"""
        if bot.errors and self.calm and not any(o.status == "expired" for o in self.orders.values()):
            self.bad("an alarm without a reason", bot.errors)
        if died or bot.errors or self.old_prices or self.lied_on == self.now.date():
            return
        today = self.now.astimezone(NEW_YORK).date()
        newest = SESSIONS[SESSIONS.index(today) - 1]
        for signal, shares in self.ours.items():
            if shares and not self.pending and any(signal < d < today for d in self.outs) and not any(
                    o.raw["price_known"] and self.now < o.raw["price_known"] for o in self.orders.values()):
                self.bad("should have sold", signal)
        if newest in self.signals and newest >= self.Trader.start and not self.paused and not any(
                r["signal_date"] == str(newest) or r["status"] in LIVE for r in bot.rows) and self.now < self.closes:
            self.bad("should have bought", newest)

    def check_books(self):
        """At the end: every signal is in the ledger once, and every result equals the broker's cash."""
        rows = {date.fromisoformat(r["signal_date"]): r for r in self.saved}
        if len(rows) != len(self.saved) or sorted(rows) != [d for d in self.signals if d >= self.Trader.start]:
            self.bad("the ledger does not hold every signal once", sorted(rows))
        for signal, r in rows.items():
            bought = [o for o in self.orders.values() if o.raw["signal"] == signal and o.raw["side"] == "buy" and o.filled_qty]
            if self.ours[signal] or r["status"] in LIVE:
                self.bad("stuck", f"{r}, really {self.ours[signal]} shares")
            elif (r["status"] == "closed") != bool(bought):
                self.bad("not what happened", r)
            elif bought:
                paid = bought[0].avg_fill_price * bought[0].filled_qty
                if (r["entry_price"], r["qty"]) != (bought[0].avg_fill_price, bought[0].filled_qty) or abs((r["result_pct"] or 0) - 100 * self.cash[signal] / paid) > 0.01:
                    self.bad("wrong result", f"{r}, really {self.cash[signal] / paid}")
            if "rule_pct" not in r:
                self.bad("no official opens", r)


def play(seed: int, World=Season) -> Season:
    w = World(seed)
    r, off, first = w.rng, 0, SESSIONS.index(w.Trader.start)
    w.paused, w.now = False, datetime.now(timezone.utc)

    class Ledger(TradeLog):
        def load(self): return [dict(x) for x in w.saved]
        def save(self, rows): self.rows = self.rows if w.dead else [dict(x) for x in rows]     # a dead machine saves nothing
    # The same prices always give the same answer, so work it out once a day and not in every pass.
    once = cache(lambda start, end: rule([b for b in w.bars if start <= b.day <= end]))
    with (patch.object(risk, "PAUSE_FLAG", SimpleNamespace(exists=lambda: w.paused)),
          patch.object(dip, "rule", lambda bars: once(bars[0].day, bars[-1].day))):
        for i, day in enumerate(SESSIONS[first:first + PLAYED]):
            if i > PLAYED - 20:                                                        # quiet days without failures, to close everything
                w.rough = off = 0
            opens, w.closes = (datetime.combine(day, t, NEW_YORK).astimezone(timezone.utc) for t in (time(9, 30), time(16)))
            w.now, w.paused = opens, w.chance("paused")
            if r.random() < 0.05:
                w.owner_trades()
            off = off - 1 if off else r.randint(1, 12) * w.chance("bot off")
            times = [r.uniform(0, 23_390) for _ in range(r.randint(0, 3) if w.rough else 2)] + [23_395.0] * (r.random() < 0.1)
            for seconds in [] if off else sorted(times):
                w.now = max(w.now, opens + timedelta(seconds=seconds))
                w.work()
                if w.now >= w.closes:
                    break
                w.sent, w.dead, w.old_prices, log, died = [], False, False, Ledger("unused"), False
                log.rows = w.saved
                bot = w.Trader(w, log, now=w.now, say=lambda s: None)
                try:
                    bot.run(wait=w.work)
                except Killed:
                    died = True
                for e in bot.errors:
                    if "Error" in e and "unique" not in e and "need 300" not in e:
                        w.bad("a bug inside the bot", e)
                w.check_pass(bot, died)
                if not w.chance("history lost"):
                    w.saved = log.rows
            w.end_of_day()
    w.check_books()
    return w


SEASONS = 80


def test_the_records_match_the_truth_whatever_goes_wrong():
    happened, trades = Counter(), Counter()
    for seed in range(SEASONS):
        w = play(seed)
        assert not w.problems, f"season {seed}"
        happened += w.count
        trades += Counter(r["status"] for r in w.saved)
    # If one of these no longer happens, this test has stopped testing something.
    assert [x for x in FAULTS if not happened[x]] == [] and trades["closed"] > 100 and trades["missed"] > 50 and trades["not_filled"] > 5


REAL_SELL, REAL_CLOSE = DipTrader._sell, DipTrader._close


def _any_prices(broker, now):
    return [b for b in broker.daily_bars("SPY", now - timedelta(days=700)) if b.day < now.date()]


def _sells_without_asking(self, row):
    return row["qty"], [SimpleNamespace(broker_order_id=None)] * random.randint(1, 9_999)                        # so every sell gets a new id


# Break the bot on purpose. Each line: what the season must notice, and the piece of the bot to replace.
@pytest.mark.parametrize("problem,where,piece,broken", [
    ("bought on the wrong day", dip, "finished_bars", lambda broker, now: broker.daily_bars("SPY", now - timedelta(days=700))),
    ("traded on old prices", dip, "finished_bars", _any_prices),
    ("bought while paused", dip, "is_paused", lambda: False),
    ("wrong size", dip, "DOLLARS", 20_000),
    ("should have bought", DipTrader, "_buy", lambda self, newest: None),
    ("sold too early", DipTrader, "_sell", lambda self, row, bounces: REAL_SELL(self, row, [date.max])),
    ("should have sold", DipTrader, "_sell", lambda self, row, bounces: None),
    ("sold shares that are not its own", DipTrader, "_settle_sells", _sells_without_asking),
    ("stuck", DipTrader, "_over", lambda self, o: False),
    ("stuck", DipTrader, "_order", lambda self, cid: self.broker.find_order_by_client_id(cid)),      # does not follow an edited order
    ("wrong result", DipTrader, "_close", lambda self, row, sells: REAL_CLOSE(self, row, sells[:1])),
    ("stuck", DipTrader, "_settle_buy", lambda self, row: row.update(status="not_filled")),
    ("the ledger does not hold every signal once", DipTrader, "_look_up", lambda self, turned_on, newest: None),
    ("no official opens", DipTrader, "_note_rule", lambda self, bars, bounces: None),
    ("an alarm without a reason", DipTrader, "_settle", lambda self: self._alarm("boo")),
])
def test_a_broken_bot_is_noticed(monkeypatch, problem, where, piece, broken):
    monkeypatch.setattr(where, piece, broken)
    assert any(p.startswith(problem) for seed in range(SEASONS) for p in play(seed).problems)
