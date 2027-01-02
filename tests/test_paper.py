"""Paper trader: the whole life of a trade, each pass on a fresh 'machine' that only has the ledger."""
from __future__ import annotations

import json
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from atb.eval.predictions import Prediction
from atb.paper import PaperTrader, TradeLog, WouldTrade, sessions_since, summarize
from trader_core.broker.base import OptionContract, OrderResult, PositionSnapshot

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
MON = datetime(2027, 1, 25, 16, 0, tzinfo=timezone.utc)          # Monday 11:00 in New York


class Exchange:
    """Just enough of a broker: marketable orders fill, client ids are unique, positions persist."""

    def __init__(self, bid=4.90, ask=5.00, oi=500, fills=True):
        self.bid, self.ask, self.oi, self.fills = bid, ask, oi, fills
        self.orders, self.held, self.sent, self.is_open, self.spot = {}, {}, [], True, 200.0
        self.die_after_send = False

    def buying_power_usd(self): return 100_000.0
    def underlying_price(self, s): return self.spot
    def options_level(self): return 3
    def market_is_open(self): return self.is_open
    def get_option_quote(self, occ): return self.bid, self.ask
    def list_positions(self): return list(self.held.values())
    def find_order_by_client_id(self, cid): return self.orders.get(cid)
    def recent_orders(self, prefix, since): return [o for c, o in self.orders.items() if c.startswith(prefix)]
    def get_order(self, oid): return next(o for o in self.orders.values() if o.broker_order_id == oid)

    def list_option_contracts(self, u, *, expiration_gte, expiration_lte, option_type, **k):
        days = [expiration_gte + timedelta(days=i) for i in range((expiration_lte - expiration_gte).days + 1)]
        return [self.find_option_contract(u, d, k, option_type) for d in days if d.weekday() == 4 for k in (200.0, 205.0)]

    def find_option_contract(self, u, expiry, strike, option_type):
        return OptionContract(f"{u}{expiry:%y%m%d}{option_type[0].upper()}{int(strike * 1000):08d}", u, option_type, strike, expiry,
                              bid=self.bid, ask=self.ask, open_interest=self.oi)

    def place_order(self, *, contract, side, quantity, order_type, limit_price=None, client_order_id=None, **k):
        assert client_order_id not in self.orders, "broker rejects a repeated client id"
        occ = contract.occ_symbol
        self.sent.append((side, occ, order_type, limit_price))
        price = self.ask if side == "buy" else self.bid
        o = OrderResult(f"o{len(self.sent)}", "filled" if self.fills else "accepted",
                        quantity if self.fills else 0, price if self.fills else None, symbol=occ, client_order_id=client_order_id)
        self.orders[client_order_id] = o
        if self.fills:
            if side == "buy":
                self.held[occ] = PositionSnapshot(occ, quantity, price, price)
            else:
                assert occ in self.held, "sold something we do not hold"
                del self.held[occ]
        if self.die_after_send:
            self.die_after_send = False
            raise ConnectionError("lost the reply")
        return o


def call(symbol="AAPL", day="2027-01-22", p=0.60, comp="ml", direction="up"):
    return Prediction(id=f"{day}-{symbol}-{comp}", date=day, symbol=symbol, direction=direction,
                      horizon_days=5, entry_ref=200.0, conviction=p, meta={"component": comp})


@pytest.fixture
def world(tmp_path):
    class World:
        ex, log, out = Exchange(), TradeLog(tmp_path / "trades.jsonl"), []

        def go(self, preds=(), now=MON, mode="ml"):
            t = PaperTrader(self.ex, self.log, mode=mode, now=now, say=self.out.append)   # new machine every time
            t.run(list(preds))
            t.note_prices()
            self.trades, self.errors = self.log.load(), t.errors
            return self.trades
    return World()


# ---- a full life ----

def test_buys_holds_then_takes_profit(world):
    t = world.go([call()])[0]
    assert (t["status"], t["entry_price"], t["qty"], t["direction"]) == ("open", 5.00, 1, "up")
    assert world.ex.sent == [("buy", t["occ_symbol"], "limit", 5.00)]           # at the ask, so the spread is paid

    world.ex.bid, world.ex.ask = 5.90, 6.10
    assert world.go(now=MON + timedelta(days=1))[0]["status"] == "open"         # +20%: keep holding

    world.ex.bid, world.ex.ask = 7.90, 8.10
    t = world.go(now=MON + timedelta(days=2))[0]
    assert (t["status"], t["exit_reason"], t["pnl_usd"], t["pnl_pct"]) == ("closed", "take_profit", 290.0, 58.0)
    assert (t["last_bid"], t["last_ask"]) == (7.90, 8.10)                       # what the sale cost can be worked out later
    assert world.ex.held == {} and world.errors == []


@pytest.mark.parametrize("bid,ask,days,reason", [(3.3, 3.5, 1, "stop_loss"), (4.9, 5.1, 25, "max_hold")])
def test_other_exits(world, bid, ask, days, reason):
    world.go([call()])
    world.ex.bid, world.ex.ask = bid, ask
    assert world.go(now=MON + timedelta(days=days))[0]["exit_reason"] == reason


def test_down_call_buys_a_put(world):
    assert "P00200000" in world.go([call(direction="down")])[0]["occ_symbol"]


# ---- never twice ----

def test_repeat_passes_and_repeat_calls_make_one_trade(world):
    world.go([call(), call(day="2027-01-25", p=0.58)])
    world.go([call(), call(day="2027-01-25", p=0.58)], now=MON + timedelta(hours=1))
    assert len(world.ex.sent) == 1


def test_no_new_trade_on_the_same_report_after_closing(world):
    world.go([call()])
    world.ex.bid, world.ex.ask = 7.9, 8.1
    world.go([call()], now=MON + timedelta(hours=1))
    world.go([call(day="2027-01-25")], now=MON + timedelta(hours=2))
    assert [s[0] for s in world.ex.sent] == ["buy", "sell"]


def test_reply_lost_after_buying_is_recovered(world):
    """The position now exists, which must not make the bot think the stock is somebody else's."""
    world.ex.die_after_send = True
    assert world.go([call()]) == [] and world.errors and world.ex.held          # bought, but we never heard back
    t = world.go([call()], now=MON + timedelta(hours=1))[0]
    assert (t["status"], t["entry_price"], t["recovered"]) == ("open", 5.0, True) and world.errors
    world.ex.bid, world.ex.ask = 7.9, 8.1
    assert world.go(now=MON + timedelta(days=1))[0]["pnl_usd"] == 290.0          # and it is managed like any other
    assert [s[0] for s in world.ex.sent] == ["buy", "sell"]


def test_history_lost_after_buying_is_rebuilt_from_the_real_order(world):
    world.ex.fills = False
    bought = world.go([call()])[0]["occ_symbol"]
    world.log.path.unlink()                                                     # the push to GitHub failed
    world.ex.spot = 206.0                                                       # today we would pick the 205 strike
    t = world.go([call(day="2027-01-25")], now=MON + timedelta(hours=1))
    assert len(t) == 1 and t[0]["occ_symbol"] == bought and len(world.ex.sent) == 1


def test_reply_lost_after_selling_keeps_the_result(world):
    world.go([call()])
    world.ex.bid, world.ex.ask, world.ex.die_after_send = 7.9, 8.1, True
    assert world.go(now=MON + timedelta(days=1))[0]["status"] == "open" and world.errors
    t = world.go(now=MON + timedelta(days=1, hours=1))[0]
    assert (t["status"], t["exit_reason"], t["pnl_usd"]) == ("closed", "take_profit", 290.0)
    assert [s[0] for s in world.ex.sent].count("sell") == 1                     # a second sell would open a short


def test_history_lost_after_selling_keeps_the_result(world):
    world.go([call()])
    before = world.log.path.read_text()
    world.ex.bid, world.ex.ask = 3.3, 3.5
    world.go(now=MON + timedelta(days=1))
    world.log.path.write_text(before)
    t = world.go(now=MON + timedelta(days=1, hours=1))[0]
    assert (t["status"], t["pnl_usd"], t["exit_reason"]) == ("closed", -170.0, "recovered") and len(world.ex.sent) == 2


def test_cooldown_lasts_until_the_next_report(world):
    world.go([call()])
    world.ex.bid, world.ex.ask = 3.3, 3.5
    world.go(now=MON + timedelta(days=1))
    world.ex.bid, world.ex.ask = 4.9, 5.0
    world.go([call(day="2027-01-26")], now=MON + timedelta(days=2))
    assert [s[0] for s in world.ex.sent] == ["buy", "sell"] and world.errors == []
    world.go([call(day="2027-04-22")], now=datetime(2027, 4, 23, 16, tzinfo=timezone.utc))
    assert [s[0] for s in world.ex.sent] == ["buy", "sell", "buy"]


def test_stock_already_held_by_another_bot_is_left_alone(world):
    world.ex.held["AAPL270219P00190000"] = PositionSnapshot("AAPL270219P00190000", 3, 2.0, 2.0)
    assert world.go([call()]) == [] and world.ex.sent == []
    assert "AAPL270219P00190000" in world.ex.held


# ---- what it refuses ----

@pytest.mark.parametrize("setup,why", [
    (dict(bid=4.0, ask=5.0), "spread_too_wide (22%)"), (dict(oi=12), "open_interest_too_low (12)"),
    (dict(oi=None), "open interest unknown"), (dict(bid=None), "no two-sided quote"), (dict(bid=59.0, ask=60.0), "premium_too_high"),
])
def test_bad_options_are_refused_with_the_reason(world, setup, why):
    for k, v in setup.items():
        setattr(world.ex, k, v)
    assert world.go([call()]) == []
    assert why in world.out[-1]


def test_weak_stale_and_wrong_layer_calls_do_not_trade(world):
    world.go([call(p=0.54), call("MSFT", day="2027-01-21"), call("NVDA", comp="llm"), call("AMD", comp="combined")])
    assert world.ex.sent == []


def test_with_the_ai_on_only_agreement_trades(world):
    world.go([call("NVDA", p=0.9), call("AMD", p=0.55, comp="combined")], mode="combined")
    assert [t["symbol"] for t in world.trades] == ["AMD"]


def test_friday_call_trades_monday_even_over_a_holiday():
    assert sessions_since(date(2027, 1, 22), date(2027, 1, 25)) == 1
    assert sessions_since(date(2027, 1, 15), date(2027, 1, 19)) == 1            # Martin Luther King Jr. Day between
    assert sessions_since(date(2027, 1, 21), date(2027, 1, 25)) == 2


# ---- when things go wrong ----

def test_unfilled_order_is_recorded_and_retried_next_day_only(world):
    world.ex.fills = False
    assert world.go([call(day="2027-01-25")])[0]["status"] == "entering"
    next(iter(world.ex.orders.values())).status = "expired"
    world.go([call(day="2027-01-25")], now=MON + timedelta(hours=2))
    assert world.trades[0]["status"] == "not_filled" and len(world.ex.sent) == 1
    assert "tried today" in world.out[-1] and world.errors == []
    world.ex.fills = True
    world.go([call(day="2027-01-25")], now=MON + timedelta(days=1))
    assert [t["status"] for t in world.trades] == ["not_filled", "open"]


def test_rejected_sell_goes_back_to_open_and_is_tried_again(world):
    world.go([call()])
    world.ex.bid, world.ex.ask, real = 7.9, 8.1, world.ex.place_order
    world.ex.place_order = lambda **k: world.ex.orders.setdefault(k["client_order_id"], OrderResult("bad", "rejected"))
    assert world.go(now=MON + timedelta(days=1))[0]["status"] == "open" and world.errors
    world.ex.place_order = real
    assert world.go(now=MON + timedelta(days=1, hours=1))[0]["status"] == "closed"


def test_a_position_missing_once_is_not_written_off(world):
    world.go([call()])
    held, world.ex.held = world.ex.held, {}
    assert world.go(now=MON + timedelta(days=1))[0]["status"] == "open" and world.errors
    assert world.go(now=MON + timedelta(days=1, hours=1))[0]["status"] == "open" and world.errors == []      # one alarm, not one an hour
    world.ex.held = held
    t = world.go(now=MON + timedelta(days=2))[0]
    assert t["status"] == "open" and "missing_since" not in t and world.errors == []


def test_a_position_that_vanished_gets_no_invented_result(world):
    world.go([call()])
    world.ex.held = {}
    world.go(now=MON + timedelta(days=1))
    t = world.go(now=MON + timedelta(days=2))[0]
    assert (t["status"], t["pnl_usd"]) == ("closed", None) and world.errors
    assert summarize(world.trades)["closed"] == 0 and summarize(world.trades)["no_result"] == 1


@pytest.mark.parametrize("last_bid,shares,pnl", [(None, None, -500.0), (None, "AAPL", None), (None, "AAPL270618P00150000", -500.0), (4.9, None, None)])
def test_expiry_counts_a_total_loss_but_never_guesses(world, last_bid, shares, pnl):
    expiry = datetime.fromisoformat(world.go([call()])[0]["expiry"] + "T16:00:00+00:00")
    world.ex.bid, world.ex.ask = last_bid, 5.1 if last_bid else 0.05
    world.ex.place_order = lambda **k: (_ for _ in ()).throw(ConnectionError("cannot sell"))
    t = world.go(now=expiry - timedelta(days=1))[0]
    assert bool(world.errors) == bool(last_bid)                                 # with no bid it does not even try to sell
    assert t["status"] == "open" and summarize([t])["open_pnl_usd"] == round(((last_bid or 0) - 5) * 100, 2)     # in plain sight
    world.ex.held = {shares: PositionSnapshot(shares, 100, 200.0, 200.0)} if shares else {}     # an option is not shares
    t = world.go(now=expiry + timedelta(days=3))[0]
    assert (t["status"], t["exit_reason"], t["pnl_usd"]) == ("closed", "expired", pnl)


@pytest.mark.parametrize("bid,ask", [(0.10, 6.00), (1.00, 20.00), (0.10, None), (2.80, 4.00)])
def test_one_wild_quote_does_not_force_a_sale(world, bid, ask):
    world.go([call()])
    world.ex.bid, world.ex.ask = bid, ask                                       # midpoint says -39% / +110%; the bid says ruin
    assert world.go(now=MON + timedelta(days=1))[0]["status"] == "open"
    expiry = datetime.fromisoformat(world.trades[0]["expiry"] + "T16:00:00+00:00")
    assert world.go(now=expiry - timedelta(days=4))[0]["status"] == "closed"    # but time does run out


def test_a_wide_quote_does_not_block_the_25_day_limit(world):
    start = datetime(2027, 2, 9, 16, tzinfo=timezone.utc)                       # expires Mar 19, so day 25 is not near expiry
    world.go([call(day="2027-02-08")], now=start)
    world.ex.bid, world.ex.ask = 3.3, 4.6                                       # bid says stop, ask says hold, the calendar says sell
    assert world.go(now=start + timedelta(days=24))[0]["status"] == "open"
    assert world.go(now=start + timedelta(days=25))[0]["exit_reason"] == "max_hold"


def test_an_ordinary_spread_across_the_stop_still_sells(world):
    world.go([call()])
    world.ex.bid, world.ex.ask = 3.40, 3.58
    assert world.go(now=MON + timedelta(days=1))[0]["exit_reason"] == "stop_loss"


@pytest.mark.parametrize("left,status", [(6, "open"), (5, "closed")])
def test_sells_five_days_before_expiry(world, left, status):
    expiry = datetime.fromisoformat(world.go([call(day="2027-02-08")], now=datetime(2027, 2, 9, 16, tzinfo=timezone.utc))[0]["expiry"] + "T16:00:00+00:00")
    world.trades[0]["entry_at"] = (expiry - timedelta(days=10)).isoformat()      # so the 25-day limit is not what sells it
    world.log.save(world.trades)
    assert world.go(now=expiry - timedelta(days=left))[0]["status"] == status


def test_a_wide_quote_that_is_bad_from_both_sides_still_sells(world):
    world.go([call()])
    world.ex.bid, world.ex.ask = 0.50, 1.00
    assert world.go(now=MON + timedelta(days=1))[0]["exit_reason"] == "stop_loss"


def test_fill_reported_before_its_price_waits_for_the_price(world):
    world.go([call()])
    world.log.path.unlink()
    o = next(iter(world.ex.orders.values()))
    o.avg_fill_price = None
    assert world.go(now=MON + timedelta(hours=1))[0]["status"] == "entering"
    o.avg_fill_price = 5.0
    assert world.go(now=MON + timedelta(hours=2))[0]["entry_price"] == 5.0


def test_sale_reported_before_its_price_waits_for_the_price(world):
    world.go([call()])
    world.ex.bid, world.ex.ask, real = 7.9, 8.1, world.ex.place_order

    def no_price_yet(**k):
        o = real(**k)
        o.avg_fill_price = None
        return o
    world.ex.place_order = no_price_yet
    assert world.go(now=MON + timedelta(days=1))[0]["status"] == "exiting"
    list(world.ex.orders.values())[-1].avg_fill_price = 7.9
    assert world.go(now=MON + timedelta(days=1, hours=1))[0]["pnl_usd"] == 290.0


def test_a_sale_the_broker_is_slow_to_show_is_not_forgotten(world):
    world.go([call()])
    world.ex.bid, world.ex.ask = 7.9, 8.1
    world.ex.find_order_by_client_id = lambda cid: None if "-sell-" in cid else world.ex.orders.get(cid)
    assert world.go(now=MON + timedelta(days=1))[0]["status"] == "open" and world.errors
    del world.ex.find_order_by_client_id
    assert world.go(now=MON + timedelta(days=1, hours=1))[0]["pnl_usd"] == 290.0


def test_cannot_list_orders_still_sells_but_does_not_buy(world):
    world.go([call()])

    def down(*a): raise ConnectionError("500")
    world.ex.bid, world.ex.ask, world.ex.recent_orders = 3.3, 3.5, down
    assert world.go([call("MSFT", day="2027-01-25")], now=MON + timedelta(days=1))[0]["status"] == "closed"
    assert "lost buys" in world.errors[0] and [s[0] for s in world.ex.sent] == ["buy", "sell"]


def test_lost_put_is_found_weeks_later_and_sold_in_the_same_pass(world):
    asked, real = [], world.ex.recent_orders
    world.ex.recent_orders = lambda p, since: asked.append(since) or real(p, since)
    world.go([call(direction="down")])
    world.log.path.unlink()
    world.ex.bid, world.ex.ask = 3.3, 3.5
    t = world.go(now=MON + timedelta(days=20))[0]
    assert (t["direction"], t["status"]) == ("down", "closed") and asked[-1] <= MON - timedelta(days=20)


def test_an_order_edited_in_the_dashboard_is_followed(world):
    world.ex.fills = False
    occ = world.go([call()])[0]["occ_symbol"]
    o = next(iter(world.ex.orders.values()))
    o.status, o.replaced_by = "replaced", "new"
    world.ex.orders["typed-by-hand"] = OrderResult("new", "filled", 1, 5.2)
    world.ex.held[occ] = PositionSnapshot(occ, 1, 5.2, 5.2)
    assert world.go(now=MON + timedelta(hours=1))[0]["entry_price"] == 5.2


def test_account_reset_does_not_jam_the_bot(world):
    world.ex.fills = False
    world.go([call()])
    world.ex.orders, world.ex.fills = {}, True
    assert world.go(now=MON + timedelta(hours=1))[0]["status"] == "entering"    # same day: may just be slow to appear
    assert world.go(now=MON + timedelta(days=1))[0]["status"] == "not_filled" and world.errors
    world.go(now=MON + timedelta(days=2))
    assert world.errors == []


def test_a_quote_outage_is_an_error_not_a_quiet_hold(world):
    world.go([call()])

    def down(occ): raise ConnectionError("403")
    world.ex.get_option_quote = down
    assert world.go(now=MON + timedelta(days=1))[0]["status"] == "open" and world.errors


def test_buys_the_monthly_even_when_a_weekly_is_nearer_35_days(world):
    now = datetime(2027, 1, 27, 16, 0, tzinfo=timezone.utc)                     # nearest to 35 days is Mar 5
    assert world.go([call(day="2027-01-26")], now=now)[0]["expiry"] == "2027-02-19"


@pytest.mark.parametrize("day,expiry", [(date(2027, 1, 29), "2027-02-19"), (date(2027, 2, 26), "2027-03-19")])
def test_of_two_monthlies_equally_near_it_buys_the_earlier(world, day, expiry):
    """21 and 49 days away. As in the backtest, and the same on every machine."""
    assert world.go([call(day=str(day))], now=datetime(*day.timetuple()[:3], 16, 0, tzinfo=timezone.utc))[0]["expiry"] == expiry


def test_every_trading_day_has_a_monthly_in_range():
    from trader_core.execution.resolver import is_monthly
    for i in range(365):
        d = date(2027, 1, 1) + timedelta(days=i)
        assert any(is_monthly(d + timedelta(days=k)) for k in range(17, 54)), d
    assert is_monthly(date(2027, 6, 17)) and not is_monthly(date(2027, 6, 11))  # Juneteenth is observed on Friday the 18th


def test_if_positions_cannot_be_read_nothing_is_closed(world):
    world.go([call()])

    def down(): raise ConnectionError("api down")
    world.ex.list_positions = down
    with pytest.raises(ConnectionError):
        world.go(now=MON + timedelta(days=1))
    assert world.log.load()[0]["status"] == "open"


def test_one_bad_symbol_does_not_stop_the_rest(world):
    real = world.ex.list_option_contracts
    world.ex.list_option_contracts = lambda u, **k: (_ for _ in ()).throw(ValueError("boom")) if u == "AAPL" else real(u, **k)
    world.go([call("AAPL", p=0.7), call("MSFT")])
    assert [t["symbol"] for t in world.trades] == ["MSFT"] and len(world.errors) == 1


# ---- prices for the weekly report ----

def test_stock_and_spy_prices_are_noted_at_both_ends(world):
    price = {"AAPL": 200.0, "SPY": 700.0}
    world.ex.underlying_price = price.get
    t = world.go([call()])[0]
    assert (t["spot_at_entry"], t["spy_at_entry"]) == (200.0, 700.0) and "spy_at_exit" not in t
    price.update(AAPL=220.0, SPY=707.0)
    assert world.go(now=MON + timedelta(hours=1))[0]["spy_at_entry"] == 700.0
    world.ex.bid, world.ex.ask = 7.9, 8.1
    t = world.go(now=MON + timedelta(days=1))[0]
    assert (t["spot_at_entry"], t["spy_at_entry"], t["spot_at_exit"], t["spy_at_exit"]) == (200.0, 700.0, 220.0, 707.0)
    price.update(AAPL=1.0, SPY=1.0)
    for later in (timedelta(days=1, hours=1), timedelta(days=2)):
        assert world.go(now=MON + later)[0] == t                                # a later pass does not touch it


def test_prices_are_looked_up_only_after_every_order_is_sent_and_saved(world):
    world.go([call()])
    seen = []

    def price(s):
        if s == "SPY":
            seen.append((len(world.ex.sent), [t["status"] for t in world.log.load()]))
        return 200.0
    world.ex.underlying_price, world.ex.bid, world.ex.ask = price, 7.9, 8.1
    world.go([call("MSFT")], now=MON + timedelta(hours=1))
    assert [s[0] for s in world.ex.sent] == ["buy", "sell", "buy"] and seen == [(3, ["closed", "open"])]


def test_a_price_lookup_that_fails_costs_only_the_price(script):
    mod, ex, _, mp = script
    ex.underlying_price = lambda s: None if ex.sent else 200.0                  # works for picking the strike, then fails
    mp.setattr(sys, "argv", ["paper_trade.py", "--execute"])
    mod.main()                                                                  # a red run would raise SystemExit
    ex.bid, ex.ask = 7.9, 8.1
    mod.main()
    t = TradeLog("data/paper_trades.jsonl").load()[0]
    assert [s[0] for s in ex.sent] == ["buy", "sell"] and (t["status"], t["pnl_usd"]) == ("closed", 290.0)
    assert (t["spy_at_entry"], t["spot_at_exit"], t["spy_at_exit"]) == (None, None, None)


def test_an_old_price_is_not_passed_off_as_the_entry_price(world):
    world.ex.underlying_price = lambda s: None
    t = world.go([call()])[0]
    assert t["status"] == "open" and t["spot_at_entry"] is None                 # it still buys, from the prediction's price


def test_a_recovered_trade_gets_no_invented_entry_price(world):
    world.go([call()])
    world.log.path.unlink()
    world.go(now=MON + timedelta(days=1))
    world.ex.bid, world.ex.ask = 7.9, 8.1
    t = world.go(now=MON + timedelta(days=2))[0]
    assert t["recovered"] and "spot_at_entry" not in t and "spy_at_entry" not in t and t["spy_at_exit"] == 200.0


@pytest.mark.parametrize("last_bid,noted", [(0, True), (4.9, False)])
def test_expired_trades_get_prices_only_if_the_result_is_known(world, last_bid, noted):
    t = world.go([call()])[0]
    world.trades[0]["last_bid"] = last_bid
    world.log.save(world.trades)
    world.ex.held = {}
    t = world.go(now=datetime.fromisoformat(t["expiry"] + "T16:00:00+00:00") + timedelta(days=3))[0]
    assert (t["exit_reason"], t["pnl_usd"] is not None, "spot_at_exit" in t) == ("expired", noted, noted)


def test_prices_are_noted_even_if_the_pass_stops_early(script):
    mod, ex, _, mp = script
    mp.setattr(sys, "argv", ["paper_trade.py", "--execute"])
    mod.main()
    ex.fills, ex.bid, ex.ask = False, 7.9, 8.1
    mod.main()                                                                  # the sell is sent but not filled yet
    o = list(ex.orders.values())[-1]
    o.status, o.filled_qty, o.avg_fill_price = "filled", 1, 7.9

    def down(): raise ConnectionError("api down")
    ex.list_positions = down
    with pytest.raises(SystemExit):
        mod.main()
    t = TradeLog("data/paper_trades.jsonl").load()[0]
    assert t["status"] == "closed" and t["spy_at_exit"] == 200.0


@pytest.mark.parametrize("later,noted", [(timedelta(hours=1), 200.0), (timedelta(days=1), None)])
def test_a_sell_noticed_a_day_late_gets_no_price(world, later, noted):
    """The option was sold at Monday's prices. What the stock costs on Tuesday says nothing about that sale."""
    world.go([call()])
    world.ex.bid, world.ex.ask, world.ex.die_after_send = 7.9, 8.1, True
    world.go(now=MON + timedelta(hours=1))                                      # sold, but the reply was lost
    t = world.go(now=MON + timedelta(hours=1) + later)[0]
    assert (t["status"], t["pnl_usd"], t.get("spot_at_exit"), t.get("spy_at_exit")) == ("closed", 290.0, noted, noted)


# ---- summary, script, workflow ----

def test_summary_arithmetic():
    row = lambda pnl, **k: {"status": "closed", "pnl_usd": pnl, "entry_price": 5.0, "qty": 1, "direction": "up", **k}  # noqa: E731
    s = summarize([row(250.0), row(-150.0), row(None), {"status": "open", "direction": "up"}, {"status": "not_filled", "direction": "up"}])
    assert (s["closed"], s["winners"], s["pnl_usd"], s["return_on_cost_pct"]) == (2, 1, 100.0, 10.0)
    assert (s["open"], s["not_filled"], s["no_result"]) == (1, 1, 1)
    assert summarize([row(None, status=x, last_bid=4.0) for x in ("open", "exiting")])["open_pnl_usd"] == -200.0


@pytest.fixture
def script(monkeypatch, tmp_path):
    import paper_trade as mod
    ex = Exchange()
    monkeypatch.chdir(tmp_path)
    (tmp_path / "data").mkdir()
    today = date.today().isoformat()
    (tmp_path / "data/predictions.jsonl").write_text(json.dumps({**call(day=today).__dict__}) + "\n")
    monkeypatch.delenv("ATB_ANALYST", raising=False)
    for k in ("ATB_DIP", "ATB_BONDS"):
        monkeypatch.setenv(k, "off")                                            # they have their own tests: test_dip.py, test_bonds.py
    for k in ("ALPACA_API_KEY", "ALPACA_SECRET_KEY"):
        monkeypatch.setenv(k, "x")
    seen = {}
    monkeypatch.setattr(mod, "AlpacaBroker", lambda *a, **k: seen.update(k) or ex)
    monkeypatch.setattr(mod.time, "sleep", lambda s: None)
    monkeypatch.setattr("atb.paper.approve", lambda **k: (True, "ok"))           # the clock is real in this test
    return mod, ex, seen, monkeypatch


def test_script_trades_only_with_execute_and_only_on_paper(script, capsys):
    mod, ex, seen, mp = script
    mp.setattr(sys, "argv", ["paper_trade.py"])
    mod.main()
    assert ex.sent == [] and not Path("data/paper_trades.jsonl").exists()
    assert "dry run: would buy 1 x AAPL" in capsys.readouterr().out
    mp.setattr(sys, "argv", ["paper_trade.py", "--execute"])
    mod.main()
    assert len(ex.sent) == 1 and TradeLog("data/paper_trades.jsonl").load()[0]["status"] == "open"
    assert seen["paper"] is True


def test_script_does_nothing_while_the_market_is_closed(script, capsys):
    mod, ex, _, mp = script
    ex.is_open = False
    mp.setattr(sys, "argv", ["paper_trade.py", "--execute", "--check"])
    mod.main()
    out = capsys.readouterr().out
    assert ex.sent == [] and "market open" not in out and out.count("CHECK ok") == 8      # a check never trades
    mp.setattr(sys, "argv", ["paper_trade.py", "--execute"])
    mod.main()
    assert ex.sent == [] and "market open: False" in capsys.readouterr().out


def test_workflows_are_wired_up():
    yaml = pytest.importorskip("yaml")
    load = lambda n: yaml.safe_load((ROOT / ".github/workflows" / n).read_text())  # noqa: E731
    w = load("paper-trade.yml")
    steps = w["jobs"]["trade"]["steps"]
    assert steps[0]["with"]["ref"] == "main"                                    # never start from a stale ledger
    assert w["concurrency"]["cancel-in-progress"] is False
    assert steps[-1]["if"] == "always()" and "paper_trades.jsonl" in steps[-1]["run"]
    daily = "".join(s.get("run", "") for s in load("daily-run.yml")["jobs"]["daily"]["steps"])
    mac = (ROOT / "scripts/run_daily.sh").read_text()
    assert "--execute" not in daily + mac                                       # exactly one place sends orders


def test_dry_run_exception_is_not_an_error(world):
    world.ex.place_order = lambda **k: (_ for _ in ()).throw(WouldTrade("dry run: would buy"))
    world.go([call()])
    assert world.errors == [] and "dry run" in world.out[-1]


def test_check_names_what_is_broken(script, capsys):
    mod, ex, _, mp = script

    def down(s): raise ConnectionError("403")
    ex.underlying_price, ex.options_level = down, lambda: 1
    mp.setattr(sys, "argv", ["paper_trade.py", "--check"])
    with pytest.raises(SystemExit) as e:
        mod.main()
    assert "options level" in str(e.value) and "SPY price" in str(e.value) and ex.sent == []


def test_check_and_pass_name_every_position_and_who_manages_it(script, capsys):
    mod, ex, _, mp = script
    ex.held["COP"] = PositionSnapshot("COP", 100, 125.0, 126.0)                 # shares: an old option that was exercised
    mp.setattr(sys, "argv", ["paper_trade.py", "--execute"])
    mod.main()                                                                  # buys an AAPL call next to them
    occ = TradeLog("data/paper_trades.jsonl").load()[0]["occ_symbol"]
    line = f"positions in the account: 100 x COP (not managed by the bot), 1 x {occ}\n"
    assert line in capsys.readouterr().out
    mp.setattr(sys, "argv", ["paper_trade.py", "--check"])
    mod.main()
    assert f"CHECK ok   {line}" in capsys.readouterr().out
    assert [s[0] for s in ex.sent] == ["buy"] and "COP" in ex.held              # reported, never sold
    ex.held = {}
    mod.main()
    assert "positions in the account: none\n" in capsys.readouterr().out


def test_not_being_able_to_list_positions_does_not_fail_a_pass(script, capsys):
    mod, ex, _, mp = script
    Path("data/predictions.jsonl").write_text("")                               # nothing to trade, so only the report asks

    def down(): raise ConnectionError("502")
    ex.list_positions = down
    mp.setattr(sys, "argv", ["paper_trade.py", "--execute"])
    mod.main()
    out = capsys.readouterr().out
    assert "could not read them: ConnectionError" in out and "SUMMARY" in out and "::error" not in out


@pytest.mark.parametrize("newest,red", [("2027-01-22", False), ("2027-01-21", False), ("2027-01-20", True), (None, True)])
def test_a_daily_run_that_stopped_coming_turns_the_hourly_run_red(monkeypatch, tmp_path, newest, red):
    """MON is Jan 25: Friday's prices are normal, Thursday's mean one missed day, Wednesday's two."""
    import paper_trade as mod
    monkeypatch.setattr(mod, "SNAPSHOTS", str(tmp_path / "s.jsonl"))
    if newest:
        (tmp_path / "s.jsonl").write_text(f'{{"date": "2026-12-01"}}\n{{"date": "{newest}"}}\n{{"date": "2026-12-02"}}\n')
    assert bool(mod.daily_run_is_missing(MON.date(), [call(day="2027-01-19")])) == red
    assert mod.daily_run_is_missing(MON.date(), [call(day="2027-01-21")]) is None       # calls arrive: it ran, only the prices are gone
    if not newest:
        assert mod.daily_run_is_missing(MON.date(), []) is None                 # a new copy of the bot, with nothing saved yet


def test_that_alarm_reaches_the_run(script, capsys):
    mod, ex, _, mp = script
    Path("data/chain_snapshots.jsonl").write_text('{"date": "2026-12-01"}\n')
    Path("data/predictions.jsonl").write_text(json.dumps({**call(day="2026-11-30").__dict__}) + "\n")
    mp.setattr(sys, "argv", ["paper_trade.py", "--execute"])
    with pytest.raises(SystemExit):
        mod.main()
    assert "::error title=paper trade::daily-run has saved nothing since 2026-12-01" in capsys.readouterr().out


def test_a_damaged_line_in_the_price_file_does_not_hide_other_problems(script, capsys):
    mod, ex, _, mp = script
    today = date.today().isoformat()
    Path("data/chain_snapshots.jsonl").write_text(f'{{"date": "{today}"}}\n{{"symbol": "AAPL"}}\n{{"date": "2027-01-')
    mp.setattr(sys, "argv", ["paper_trade.py", "--execute"])
    ex.die_after_send = True
    with pytest.raises(SystemExit):
        mod.main()
    out = capsys.readouterr().out
    assert "SUMMARY" in out and "::error title=paper trade::AAPL: error ConnectionError: lost the reply" in out


def test_unreadable_predictions_stop_the_buying_but_not_the_selling(script, capsys):
    mod, ex, _, mp = script
    mp.setattr(sys, "argv", ["paper_trade.py", "--execute"])
    mod.main()
    with open("data/predictions.jsonl", "a") as f:
        f.write('{"id": "2027-01-2')
    ex.bid, ex.ask = 3.3, 3.5
    with pytest.raises(SystemExit):
        mod.main()
    assert [s[0] for s in ex.sent] == ["buy", "sell"] and "::error title=paper trade::could not read the predictions" in capsys.readouterr().out


def test_the_strongest_call_is_bought_first_and_55_percent_is_enough(world):
    from trader_core.config import Config
    c = Config()
    c.trading_account.max_open_positions = 1
    PaperTrader(world.ex, world.log, mode="ml", now=MON, say=world.out.append, cfg=c).run([call("KO", p=0.55), call("MSFT", p=0.7), call(p=0.6)])
    assert [(t["symbol"], t["signal_date"]) for t in world.log.load()] == [("MSFT", "2027-01-22")]
    world.go([call("KO", p=0.55)], now=MON + timedelta(hours=1))
    assert [t["symbol"] for t in world.trades] == ["MSFT", "KO"]


def test_the_strike_follows_todays_price_not_the_predictions(world):
    world.ex.spot = 206.0                                                       # the prediction was made at 200
    assert world.go([call()])[0]["occ_symbol"].endswith("C00205000")


def test_a_buy_is_written_down_before_the_next_one_is_sent(world):
    real = world.ex.place_order
    world.ex.place_order = lambda **k: real(**k) if "AAPL" in k["contract"].occ_symbol else (_ for _ in ()).throw(KeyboardInterrupt)
    with pytest.raises(KeyboardInterrupt):                                      # the machine dies during the second buy
        world.go([call(p=0.7), call("MSFT")])
    assert [(t["symbol"], t["conviction"]) for t in world.log.load()] == [("AAPL", 0.7)]


def test_money_in_waiting_orders_counts_and_so_does_what_the_account_has(world):
    from trader_core.config import Config
    c = Config()
    c.trading_account.max_capital_usd = 900
    world.ex.fills = False
    PaperTrader(world.ex, world.log, mode="ml", now=MON, say=world.out.append, cfg=c).run([call(), call("MSFT")])
    assert len(world.ex.sent) == 1 and "no_buying_power" in str(world.out)      # $500 is waiting, $400 is left
    world.ex.buying_power_usd = lambda: 499.0
    world.go([call("NVDA")], now=MON + timedelta(hours=1))
    assert len(world.ex.sent) == 1 and "no_buying_power" in world.out[-1]


@pytest.mark.parametrize("bids,days,bought", [
    ({"AAPL": 4.1}, 0, True),                       # an open trade that is $90 down is not a loss yet
    ({"AAPL": 3.4, "KO": 7.9}, 0, False),           # a gain that is still being sold must not hide a $160 loss
    ({"AAPL": 3.4}, 1, True),                       # yesterday's loss does not count today
])
def test_what_counts_against_the_daily_limit(world, bids, days, bought):
    from trader_core.config import Config
    world.go([call(), call("KO")])
    c = Config()
    c.trading_account.daily_loss_kill_switch_usd = -80
    world.ex.get_option_quote = lambda occ: (bids.get(occ[:-15], 4.9), bids.get(occ[:-15], 4.9) + 0.1)
    if days:
        world.ex.bid = 3.4                                                      # sold, $160 down
        world.go(now=MON + timedelta(hours=1))
        world.ex.bid = 4.9
    PaperTrader(world.ex, world.log, mode="ml", now=MON + timedelta(hours=2, days=days), say=world.out.append, cfg=c).run([call("MSFT", day="2027-01-25")])
    assert (world.log.load()[-1]["symbol"] == "MSFT") == bought and ("daily_loss_breach" in str(world.out)) != bought


def test_an_option_that_leaves_on_its_last_day_is_not_called_worthless(world):
    t = world.go([call()])[0]
    world.trades[0]["last_bid"], world.ex.held = 0, {}
    world.log.save(world.trades)
    assert world.go(now=datetime.fromisoformat(t["expiry"] + "T16:00:00+00:00"))[0]["status"] == "open" and world.errors     # it can still be worth something


def test_shares_of_brk_b_mean_it_was_exercised(world):
    t = world.go([call("BRK.B")])[0]
    world.trades[0]["last_bid"] = 0
    world.log.save(world.trades)
    world.ex.held = {"BRKB": PositionSnapshot("BRKB", 100, 200.0, 200.0)}
    assert world.go(now=datetime.fromisoformat(t["expiry"] + "T16:00:00+00:00") + timedelta(days=3))[0]["pnl_usd"] is None


def test_an_order_edited_twice_is_followed_to_the_end(world):
    world.ex.fills = False
    world.go([call()])
    o = next(iter(world.ex.orders.values()))
    o.status, o.replaced_by = "replaced", "second"
    world.ex.orders.update(b=OrderResult("second", "replaced", replaced_by="third"), c=OrderResult("third", "filled", 1, 5.3))
    assert world.go(now=MON + timedelta(hours=1))[0]["entry_price"] == 5.3


def test_a_pass_waits_20_seconds_for_its_orders_to_fill(script):
    mod, ex, _, mp = script
    slept = []
    mp.setattr(mod.time, "sleep", slept.append)
    mp.setattr(sys, "argv", ["paper_trade.py", "--execute"])
    mod.main()
    mod.main()                                                                  # nothing sent, so no waiting
    assert slept == [20]


def test_a_dry_run_reports_problems_without_turning_red(script, capsys):
    mod, ex, _, mp = script
    mp.setenv("ATB_ANALYST", "")                                                # an empty setting means off
    ex.list_option_contracts = lambda *a, **k: (_ for _ in ()).throw(ConnectionError("502"))
    mp.setattr(sys, "argv", ["paper_trade.py"])
    mod.main()                                                                  # a red run would raise SystemExit
    out = capsys.readouterr().out
    assert "trading on: ml" in out and "::notice title=paper trade::AAPL" in out and "::error" not in out


def test_an_option_we_already_sold_is_not_ours_any_more(script):
    mod, ex, _, _ = script
    ex.held["AAPL270219C00200000"] = PositionSnapshot("AAPL270219C00200000", 1, 5.0, 5.0)
    row = {"occ_symbol": "AAPL270219C00200000", "status": "closed"}
    assert "not managed" in mod.holdings(ex, [row]) and "not managed" not in mod.holdings(ex, [{**row, "status": "exiting"}])


@pytest.mark.parametrize("broken", [dict(bid=None, ask=None), dict(oi=None)])
def test_check_needs_an_option_with_a_price_and_open_interest(script, broken):
    mod, ex, _, mp = script
    for k, v in broken.items():
        setattr(ex, k, v)
    mp.setattr(sys, "argv", ["paper_trade.py", "--check"])
    with pytest.raises(SystemExit) as e:
        mod.main()
    assert "SPY option" in str(e.value)


def test_account_limits_bind(world):
    from trader_core.config import Config

    def go(preds, now=MON, **limits):
        c = Config()
        for k, v in limits.items():
            setattr(c.trading_account, k, v)
        PaperTrader(world.ex, world.log, mode="ml", now=now, say=world.out.append, cfg=c).run(preds)
    go([call(), call("MSFT")], max_open_positions=1)
    assert len(world.ex.sent) == 1 and "max_open_positions" in str(world.out)
    go([call("NVDA")], max_capital_usd=900)
    assert len(world.ex.sent) == 1 and "no_buying_power" in world.out[-1]
    world.ex.bid, world.ex.ask = 3.3, 3.5
    go([], MON + timedelta(hours=1))                                            # a $170 loss today
    go([call("AMD")], MON + timedelta(hours=2), daily_loss_kill_switch_usd=-100)
    assert len(world.ex.sent) == 2 and "daily_loss_breach" in world.out[-1]


def test_a_loss_being_sold_right_now_already_counts_against_the_daily_limit(world):
    from trader_core.config import Config
    world.go([call()])
    c = Config()
    c.trading_account.daily_loss_kill_switch_usd = -100
    world.ex.bid, world.ex.ask = 3.3, 3.5                                       # $170 down: this pass sells it
    PaperTrader(world.ex, world.log, mode="ml", now=MON + timedelta(hours=1), say=world.out.append, cfg=c).run([call("MSFT")])
    assert [s[0] for s in world.ex.sent] == ["buy", "sell"] and "daily_loss_breach" in str(world.out)


def test_class_shares_and_split_symbols_map_to_their_stock():
    from atb.paper import _underlying
    assert [_underlying(x) for x in ("BRK.B", "BRKB270219P00500000", "AAPL1270219C00200000", "AAPL")] == ["BRKB", "BRKB", "AAPL", "AAPL"]


def test_script_follows_the_ai_switch_and_turns_red_on_errors(script, capsys):
    mod, ex, _, mp = script
    mp.setattr(sys, "argv", ["paper_trade.py", "--execute"])
    mp.setenv("ATB_ANALYST", "anthropic")
    mod.main()
    assert ex.sent == []                                                        # only an ML call, and the AI must agree
    mp.setenv("ATB_ANALYST", "off")
    ex.die_after_send = True
    with pytest.raises(SystemExit) as e:
        mod.main()
    assert e.value.code == 1 and "::error" in capsys.readouterr().out


@pytest.mark.parametrize("when,code", [((2027, 1, 25, 16), 1), ((2027, 1, 25, 13), 1), ((2027, 1, 25, 20), 1),
                                       ((2027, 1, 25, 4), 0), ((2027, 1, 25, 21), 0), ((2027, 1, 23, 16), 0)])
def test_a_silent_clock_is_an_alarm_only_in_market_hours(script, capsys, when, code):
    mod, ex, _, mp = script

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None): return datetime(*when, tzinfo=timezone.utc)

    def down(): raise ConnectionError("502")
    mp.setattr(mod, "datetime", Clock)
    ex.market_is_open = down
    mp.setattr(sys, "argv", ["paper_trade.py", "--execute"])
    with pytest.raises(SystemExit) as e:
        mod.main()
    assert e.value.code == code


def test_script_warns_when_switched_off_with_trades_open(script, capsys):
    mod, ex, _, mp = script
    mp.setattr(sys, "argv", ["paper_trade.py", "--execute"])
    mod.main()
    mp.setattr(sys, "argv", ["paper_trade.py"])
    mod.main()
    assert "nothing will sell them" in capsys.readouterr().out
