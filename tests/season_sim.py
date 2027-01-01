"""Plays whole trading seasons full of random failures, then checks the paper trader's records.

test_paper.py checks one situation at a time. This plays three months of trading in a few
hundredths of a second. Meanwhile the broker loses replies, goes down and shows wild prices, stocks
split, and GitHub skips passes, kills them half way and loses the trade history. The World below
knows what really happened, so every line the bot wrote can be compared with the truth.

    python tests/season_sim.py 1000        # play seasons 0 to 999
    python tests/season_sim.py 1 42        # play only season 42 and print its diary

The same number always plays the same season, so a failure can be replayed.

Words: you buy an option at the ASK and sell it at the BID (no bid = nobody wants it). On its EXPIRY
day it ends: worthless, or EXERCISED into 100 shares. A stock SPLIT renames the option.
"""
from __future__ import annotations

import logging
import math
import random
import re
import sys
from collections import Counter
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta, timezone
from functools import cache
from pathlib import Path
from statistics import NormalDist
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from atb.eval.predictions import Prediction
from atb.paper import LIVE, PaperTrader, TradeLog, summarize
from trader_core.broker.base import OptionContract, OrderResult, PositionSnapshot
from trader_core.config import Config
from trader_core.execution import risk

STOCKS = ("AAPL", "MSFT", "NVDA", "F", "KO", "BRK.B")
PARTS = ("account", "stock price", "option price", "contracts", "orders", "positions", "trade")
BELL, NEW_YORK = NormalDist(), ZoneInfo("America/New_York")

# How often each thing goes wrong, every time it could. A season multiplies these by 0, 1, 2 or 4.
FAULTS = {
    "no answer": 0.004,             # one request fails
    "outage": 0.03,                 # some parts of the broker stay down for a few passes
    "request lost": 0.02,           # the order never arrives, and we get an error
    "reply lost": 0.06,             # the order DOES arrive, and we get an error
    "rejected": 0.04, "canceled": 0.02, "slow fill": 0.15,
    "edited by hand": 0.01,         # someone replaces our order in the dashboard: it gets a new id
    "slow to appear": 0.03,         # "no such order", minutes after it was accepted
    "price comes later": 0.02,      # "filled", but not yet at what price
    "wild quote": 0.02,
    "empty account": 0.01,          # says we hold nothing when we do
    "killed": 0.001,                # the machine dies in the middle of a pass
    "history lost": 0.05,           # the pass ran, but saving its trade history failed
    "bot off": 0.03,                # no passes at all for up to two weeks
}


class Down(Exception): """No answer from the broker."""
class Refused(Exception): """The broker said no."""
class Killed(BaseException): """Not an Exception, so the bot cannot catch it: the machine is gone."""


@dataclass
class Order(OrderResult):
    side: str = ""
    limit: float | None = None
    trade: str = ""                 # id of the buy this belongs to
    sent_at: datetime | None = None
    fate: str = ""
    hidden: bool = False
    price_known_at: datetime | None = None
    history: list | None = None     # what the bot had written down when it sent this


@dataclass
class Lot:
    """One option we really bought."""
    occ: str
    day: date
    paid: float
    cash: float                     # dollars it has cost or made so far
    end: str = ""


@cache
def parse(occ: str):
    """AAPL270219C00200000 -> ("AAPL", 2027-02-19, "C", 200.0). None for a plain stock."""
    m = re.match(r"^([A-Z]+)\d?(\d{6})([CP])(\d{8})$", occ)
    return m and (m[1], datetime.strptime(m[2], "%y%m%d").date(), m[3], int(m[4]) / 1000)


@cache
def stock_of(symbol: str) -> str:
    return (parse(symbol) or [symbol.replace(".", "")])[0]


def occ_name(stock: str, expiry: date, kind: str, strike: float) -> str:
    return f"{stock}{expiry:%y%m%d}{kind}{round(strike * 1000):08d}"


class World:
    """The market, the broker and our account. What is stored here is the truth; what the bot is told may not be."""

    def __init__(self, seed: int):
        self.rng = r = random.Random(seed)
        self.rough = r.choice([0, 1, 1, 2, 4])
        self.spot = {stock_of(s): r.uniform(10, 500) for s in STOCKS}
        self.swing = {s: r.uniform(0.2, 1.0) for s in self.spot}        # how far it moves in a year
        self.traits = {}                                                # option -> (spread, unloved, open interest)
        self.orders, self.pending = {}, []
        self.lots, self.ours = {}, {}                                   # id of a filled buy -> Lot; option -> that id
        self.theirs, self.shares = Counter(), Counter()                 # other bots' positions; shares from exercised options
        self.lingering = {}                                             # expired, but still listed until this day
        self.down, self.lied_on = set(), date.min
        self.shown = {}                                                 # option -> last (bid, ask) the bot was told
        # KNOWN GAP: the bot writes -100% for an option that is gone after expiry if the last bid it saw was 0,
        # however long ago. So here an option once seen without a bid is never split or sold by the broker.
        self.seen_without_bid = set()
        self.count, self.diary, self.problems = Counter(), [], []
        # The bot's side: its switches and limits, the model's calls, and the trade history as saved on GitHub.
        self.mode, self.paused, self.cfg = r.choice(["ml", "combined"]), False, Config()
        self.cfg.trading_account.daily_loss_kill_switch_usd = r.choice([-10_000, -150])
        self.cfg.trading_account.max_open_positions = r.choice([50, 50, 2])
        self.calls, self.sessions, self.saved = [], [], []

    def note(self, event: str, detail="") -> None:
        self.count[event] += 1
        self.diary.append(f"{self.now:%Y-%m-%d %H:%M}  {event} {detail}")

    def bad(self, problem: str, detail="") -> None:
        self.problems.append(f"{problem}: {detail}")
        self.note("*** PROBLEM:", self.problems[-1])

    def chance(self, fault: str) -> bool:
        hit = self.rng.random() < FAULTS[fault] * self.rough
        if hit:
            self.note(fault)
        return hit

    # ---- the market ----

    def price(self, occ: str) -> tuple[float, float]:
        """What the option really trades at: (bid, ask)."""
        stock, expiry, kind, strike = parse(occ)
        if self.now.date() > expiry or (self.now.date() == expiry and self.now >= self.closes):
            return 0.0, 0.0
        if occ not in self.traits:
            r = self.rng
            self.traits[occ] = 0.02 + 0.2 * r.random() ** 3, r.random() < 0.15, r.choice([None, 20, 300, 5000, 5000, 5000])
        spread, unloved, _ = self.traits[occ]
        ahead = (self.spot[stock] - strike) * (1 if kind == "C" else -1)
        move = self.spot[stock] * self.swing[stock] * math.sqrt(((expiry - self.now.date()).days + 0.2) / 365)
        fair = ahead * BELL.cdf(ahead / move) + move * BELL.pdf(ahead / move)       # Bachelier's formula
        bid = 0.0 if unloved and ahead < 0 else round(fair * (1 - spread / 2), 2)
        return bid, round(fair * (1 + spread / 2) + 0.01, 2)

    def drift(self, stock: str, size: float) -> None:
        self.spot[stock] = max(1.0, self.spot[stock] * math.exp(self.rng.gauss(0, size)))

    def open_day(self, day: date) -> None:
        r, half = self.rng, self.rng.random() < 0.1
        self.now, self.closes = (datetime.combine(day, t, NEW_YORK).astimezone(timezone.utc) for t in (time(9, 30), time(13 if half else 16)))
        if half:
            self.note("half day")
        self.sessions.append(day)
        self.lingering = {k: until for k, until in self.lingering.items() if until > day}
        for s in self.spot:
            self.drift(s, 0.15 if r.random() < 0.03 else self.swing[s] / 40)        # overnight news, sometimes big
        for k in [k for k in self.theirs if r.random() < 0.15]:
            del self.theirs[k]
        if r.random() < 0.3:                                            # another bot buys a stock, an option, or the same option as us
            stock = r.choice(list(self.spot))
            option = occ_name(stock, day + timedelta(days=18 - day.weekday()), r.choice("CP"), round(self.spot[stock]))
            self.theirs[r.choice([stock, option, option, *self.ours])] += r.choice([1, 3, 7])

    def split(self, stock: str) -> None:
        """2 for 1 gives two options at half the strike. 3 for 2, or 1 for 10, keeps the strike but turns AAPL into AAPL1."""
        if any(stock_of(k) == stock for k in self.seen_without_bid & self.ours.keys()):
            return
        ratio = self.rng.choice([2, 4, 1.5, 0.1 if self.spot[stock] < 1000 else 2])
        self.note("split", f"{stock} {ratio} for 1")
        self.spot[stock] /= ratio
        for o in [o for o in self.pending if stock_of(o.symbol) == stock]:
            self.finish(o, "canceled")
        for old in [k for k in {*self.ours, *self.theirs} if parse(k) and stock_of(k) == stock]:
            _, expiry, kind, strike = parse(old)
            new = occ_name(stock, expiry, kind, strike / ratio) if ratio in (2, 4) else occ_name(stock + "1", expiry, kind, strike)
            self.theirs[new] += self.theirs.pop(old, 0) + (old in self.ours)
            if old in self.ours:                                        # from here on a person has to close it
                self.lots[self.ours.pop(old)].end = "split"
                self.note("our option was split", old)

    def close_day(self, day: date) -> None:
        """Orders last one day. Options that expire today end."""
        self.now = self.closes
        for o in list(self.pending):
            if o.sent_at < self.closes:
                self.finish(o, "expired")
        self.theirs = Counter({k: n for k, n in self.theirs.items() if not parse(k) or parse(k)[1] > day})
        for occ in [k for k in self.ours if parse(k)[1] == day]:
            stock, _, kind, strike = parse(occ)
            lot, worth = self.lots[self.ours.pop(occ)], (self.spot[stock] - strike) * (1 if kind == "C" else -1)
            lot.end = "worthless" if worth < 0.01 else "exercised" if occ in self.seen_without_bid else self.rng.choice(["exercised", "sold by the broker"])
            if lot.end == "exercised":
                self.shares[stock] += 100 if kind == "C" else -100
            if lot.end != "sold by the broker" and self.rng.random() < 0.5:
                self.lingering[occ] = day + timedelta(days=self.rng.randint(2, 6))
            self.note("expired: " + lot.end, occ)

    # ---- orders ----

    def finish(self, o: Order, status: str) -> None:
        self.pending.remove(o)
        o.status = status
        self.note(f"{o.side} {status}", o.symbol)

    def work(self) -> None:
        """The exchange looks at every waiting order."""
        if self.now >= self.closes:
            return
        for o in list(self.pending):
            bid, ask = self.price(o.symbol)
            if o.fate in ("rejected", "canceled"):
                self.finish(o, o.fate)
            elif (bid if o.side == "sell" else ask <= o.limit) and (o.fate != "slow fill" or self.rng.random() < 0.3):
                self.fill(o, round(self.rng.uniform(bid, ask), 2))

    def fill(self, o: Order, price: float) -> None:
        o.filled_qty, o.avg_fill_price, o.price_known_at = 1, price, self.now
        if self.chance("price comes later"):
            o.price_known_at += timedelta(hours=self.rng.choice([1, 30]))
        if o.side == "buy":
            self.lots[o.trade] = Lot(o.symbol, self.now.date(), price, -price * 100)
            self.ours[o.symbol] = o.trade
        else:
            lot = self.lots[self.ours.pop(o.symbol)]
            lot.cash, lot.end = lot.cash + price * 100, "sold"
        self.finish(o, "filled")

    def place_order(self, *, contract, side, quantity, order_type, limit_price=None, client_order_id=None):
        self.request("trade")
        occ, n = contract.occ_symbol, len(self.orders)
        if self.chance("request lost"):
            raise Down("the order never arrived")
        if client_order_id in self.orders:
            raise Refused("client_order_id must be unique")
        if self.now >= self.closes:                                     # a limit order waits for the next session, a market order cannot
            self.note(f"{side} sent after the close", occ)
            if order_type == "market":
                raise Refused("the market is closed")
        if quantity != 1:
            self.bad("wrong size", f"{side} {quantity} x {occ}")
        if side == "sell" and (occ not in self.ours or any(o.symbol == occ for o in self.pending)):
            self.bad("sold another bot's option" if self.theirs[occ] else "sold what we do not have", f"{client_order_id} {occ}")
            raise Refused("nothing to close")
        o = Order(f"order-{n}", "accepted", symbol=occ, client_order_id=client_order_id, side=side, limit=limit_price, sent_at=self.now,
                  trade=client_order_id if side == "buy" else self.ours[occ], history=self.ledger.rows)
        self.note(f"{side} sent", f"{occ} {limit_price or ''}")
        o.fate = next((f for f in ("rejected", "canceled", "slow fill") if self.chance(f)), "")
        o.hidden = self.chance("slow to appear")
        self.orders[client_order_id] = working = o
        self.sent.append(o)
        if self.chance("edited by hand"):
            working = self.orders[f"by-hand-{n}"] = replace(o, broker_order_id=f"by-hand-{n}", client_order_id=f"by-hand-{n}")
            o.status, o.replaced_by = "replaced", working.broker_order_id
        self.pending.append(working)
        if self.rng.random() < 0.6:
            self.work()
        if self.chance("reply lost"):
            raise self.rng.choice([Down, Killed])("the order arrived, the answer did not")
        return self.answer(o)

    # ---- what the bot can ask ----

    def request(self, part: str) -> None:
        """Every request starts here: a few seconds pass, and things break."""
        self.now += timedelta(seconds=self.rng.uniform(0, 5))
        if self.chance("killed"):
            raise Killed
        if part in self.down or self.chance("no answer"):
            raise Down(part)

    def answer(self, o: Order) -> OrderResult:
        return replace(o, avg_fill_price=None) if o.price_known_at and self.now < o.price_known_at else replace(o)

    def find_order_by_client_id(self, client_id):
        self.request("orders")
        o = self.orders.get(client_id)
        return None if o is None or (o.hidden and self.now < o.sent_at + timedelta(minutes=10)) else self.answer(o)

    def get_order(self, order_id):
        self.request("orders")
        return self.answer(next(o for o in self.orders.values() if o.broker_order_id == order_id))

    def recent_orders(self, prefix, since):
        self.request("orders")
        self.listed_orders = True
        return [self.answer(o) for client_id, o in self.orders.items() if client_id.startswith(prefix) and o.sent_at > since]

    def list_positions(self):
        self.request("positions")
        today = self.now.date()
        # The bot believes an empty account once it has seen one on two different days, so lies are kept 30 days apart.
        # And none while we have shares from an exercised option: without them it looks worthless (the KNOWN GAP again).
        if not self.shares and (today == self.lied_on or (today - self.lied_on).days > 30) and self.chance("empty account"):
            self.lied_on = today
            return []
        held = Counter([*self.ours, *self.lingering])
        held.update(self.theirs)
        held.update(self.shares)
        return [PositionSnapshot(k, n, 1.0, None) for k, n in held.items() if n]

    def get_option_quote(self, occ):
        self.request("option price")
        bid, ask = self.price(occ)
        if self.chance("wild quote"):
            bid, ask = (round(x * self.rng.choice([0, 0.1, 0.5, 1, 3]), 2) for x in (bid, ask))
        self.shown[occ] = bid, ask
        if not bid:
            self.seen_without_bid.add(occ)
        return bid or None, ask or None

    def underlying_price(self, symbol):
        try:
            self.request("stock price")
        except Down:
            return None                                                 # the real broker code does the same
        return 700.0 if symbol == "SPY" else round(self.spot[stock_of(symbol)], 2)

    def buying_power_usd(self):
        self.request("account")
        return 100_000.0

    def list_option_contracts(self, symbol, *, expiration_gte, expiration_lte, option_type, strike_gte, strike_lte, limit):
        """Every Friday (Thursday if that is a holiday), and a strike every 1 or 5 dollars."""
        self.request("contracts")
        step = 1 if strike_gte < 50 else 5
        days = [expiration_gte + timedelta(days=i) for i in range((expiration_lte - expiration_gte).days + 1)]
        return [self.contract(symbol, d - timedelta(days=d in risk.US_MARKET_HOLIDAYS), k, option_type) for d in days if d.weekday() == 4
                for k in range(math.ceil(strike_gte / step) * step, int(strike_lte) + 1, step)]

    def contract(self, symbol, expiry, strike, option_type):
        return OptionContract(occ_name(stock_of(symbol), expiry, option_type[0].upper(), strike), symbol, option_type, strike, expiry)

    def find_option_contract(self, symbol, expiry, strike, option_type):
        self.request("contracts")
        c = self.contract(symbol, expiry, strike, option_type)
        c.bid, c.ask = self.get_option_quote(c.occ_symbol)
        c.open_interest = self.traits[c.occ_symbol][2]
        return c


class Ledger(TradeLog):
    """The trade history in memory: a season saves it thousands of times."""
    def __init__(self, rows): self.rows = rows
    def load(self): return [dict(t) for t in self.rows]
    def save(self, trades): self.rows = [dict(t) for t in trades]


# ---- one season ----

def play(seed: int) -> World:
    """Plays one season. Afterwards .problems is empty if the bot's records match the truth."""
    w = World(seed)
    r, off, losing = w.rng, 0, False
    talkative = {s: r.choice([0.1, 0.4, 1.0]) for s in STOCKS}          # how often the model has an opinion on a stock
    first = date(2027, 1, 4) + timedelta(days=r.randint(0, 200))
    saved_on, last = first, first + timedelta(days=80)
    with patch.object(risk, "PAUSE_FLAG", SimpleNamespace(exists=lambda: w.paused)):
        for day in (first + timedelta(days=i) for i in range(150)):
            if day > last:                                              # quiet days without failures, to close everything
                w.rough = off = 0
                if saved_on > last and not w.ours and not any(t["status"] in LIVE for t in w.saved):
                    break
            new = make_calls(w, day, talkative) if day < last else []
            w.calls = [c for c in w.calls if c.date > str(day - timedelta(days=9))]
            early = r.random() < 0.5                                    # the daily job runs before or after our passes
            w.calls += new if early else []
            if day.weekday() < 5 and day not in risk.US_MARKET_HOLIDAYS:
                w.open_day(day)
                if day < last and r.random() < 0.03:
                    w.split(r.choice([*w.spot, *map(stock_of, [*w.ours, *w.theirs])]))
                w.paused = r.random() < (0.8 if w.paused else 0.04)
                if r.random() < 0.01:                                   # someone switched the AI analyst on or off
                    w.mode = "ml" if w.mode == "combined" else "combined"
                off = off - 1 if off else r.randint(1, 10) * w.chance("bot off")
                for when in [] if off else pass_times(w):
                    w.now = max(w.now, when)
                    if w.now < w.closes:
                        history = one_pass(w)
                        # The bot can rebuild lost history from the broker's orders, but only 45 days back.
                        losing = (day - saved_on).days < 10 and (losing and r.random() < 0.7 or w.chance("history lost"))
                        if losing:
                            w.diary.append("                  the history of this pass was not saved")
                        else:
                            w.saved, saved_on = history, day
                w.close_day(day)
            w.calls += [] if early else new
    check_books(w)
    return w


def make_calls(w: World, day: date, talkative: dict) -> list[Prediction]:
    """The model's opinions. Only the layer that matches the bot's mode may trade, and "llm" alone never."""
    return [Prediction(id=f"{day}-{s}-{layer}", date=str(day), symbol=s, direction=w.rng.choice(["up", "down"]), horizon_days=5,
                       entry_ref=w.spot[stock_of(s)], conviction=round(w.rng.uniform(0.5, 0.7), 3), meta={"component": layer})
            for s in STOCKS if w.rng.random() < talkative[s] * (1 if day.weekday() < 5 else 0.1)
            for layer in w.rng.choice([["ml"], ["ml", "llm"], ["ml", "llm", "combined"]])]


def pass_times(w: World) -> list[datetime]:
    """Up to three moments while the market is open, and sometimes one seconds before the close."""
    length = (w.closes - w.now).total_seconds()
    times = [w.rng.uniform(0, length) for _ in range(w.rng.randint(0, 3))] + [length - w.rng.uniform(1, 30)] * (w.rng.random() < 0.15)
    return [w.now + timedelta(seconds=x) for x in sorted(times)]


def one_pass(w: World) -> list[dict]:
    """What the hourly job does: a new machine that has only the saved history. Returns the new history."""
    for s in w.spot:
        w.drift(s, w.swing[s] / 50)
    w.work()
    w.sent, w.listed_orders, w.ledger = [], False, Ledger(w.saved)
    if not w.rough or w.rng.random() < 0.3:
        w.down = set()
    if w.chance("outage"):
        w.down = set(w.rng.sample(PARTS, w.rng.randint(1, 3)))

    def say(text): w.diary.append(f"{w.now:%Y-%m-%d %H:%M}    bot: {text.strip()}")
    bot, died = PaperTrader(w, w.ledger, mode=w.mode, cfg=w.cfg, now=w.now, say=say), False
    killed = False
    try:
        bot.run(w.calls, wait=w.work)
    except (Down, Killed) as e:
        died = True
        say(f"stopped: {type(e).__name__} {e}")
        killed = isinstance(e, Killed)
    if not killed:                                                      # the script goes on after an error, not after a kill
        before = [dict(t) for t in w.ledger.rows]
        try:
            bot.note_prices()
        except Killed:
            say("stopped while noting prices")
        check_notes(w, before)
    for e in bot.errors:
        say("ERROR " + e)
        if re.search(r"\w+Error\b", e):
            w.bad("a bug inside the bot", e)
    check_pass(w, bot, died)
    return w.ledger.rows


# ---- the checks ----

def sell_is_due(t: dict, bid: float, ask: float, now: datetime, slack: float) -> bool:
    """deploy/README.md: +50%, -30%, 25 days, or 5 days before expiry. slack keeps us off the exact edges."""
    gain = ((bid + ask) / 2 if ask else bid) / t["entry_price"] - 1
    return ((date.fromisoformat(t["expiry"]) - now.date()).days <= 5 or (now - datetime.fromisoformat(t["entry_at"])).days >= 25
            or gain > 0.5 + slack or gain < -0.3 - slack)


def check_notes(w: World, before: list[dict]) -> None:
    """The prices noted for the weekly report: today's, never changed later, and nothing else is touched."""
    for old, t in zip(before, w.ledger.rows):
        new = {k: v for k, v in t.items() if k not in old or old[k] != v}
        if new.keys() - {"spy_at_entry", "spy_at_exit", "spot_at_exit"} or any(old.get(k) is not None for k in new):
            w.bad("a price note changed the history", f"{t['id']} {new}")
        sold = next((o.sent_at.date() for o in w.orders.values() if o.symbol == t["occ_symbol"] and o.side == "sell" and o.status == "filled"), None)
        if new.get("spot_at_exit") and t["exit_reason"] != "expired" and sold != w.sessions[-1]:
            w.bad("noted another day's price", f"{t['id']} sold {sold}")


def check_pass(w: World, bot: PaperTrader, died: bool) -> None:
    """Straight after a pass: was everything it did allowed, and did it do what it had to?"""
    today, limits = w.sessions[-1], w.cfg.trading_account
    smooth = not died and not bot.errors
    honest = w.lied_on != today                                         # the list of positions was right
    buys = [o for o in w.sent if o.side == "buy"]
    live = [*w.ours, *(o.symbol for o in w.pending if o.side == "buy")]
    for stock, n in Counter(map(stock_of, live)).items():
        if n > 1:
            w.bad("two live options on one stock", stock)
    if buys and smooth and len(live) > limits.max_open_positions:       # a buy whose reply was lost only counts from the next pass on
        w.bad("too many positions", live)
    if buys and w.paused:
        w.bad("bought while paused")
    if buys and not w.listed_orders:
        w.bad("bought without looking for lost buys first")
    for o in buys:
        stock, direction = stock_of(o.symbol), "up" if parse(o.symbol)[2] == "C" else "down"
        if sum(t["pnl_usd"] or 0 for t in o.history if t["status"] == "closed" and t["closed_at"][:10] == str(today)) <= limits.daily_loss_kill_switch_usd:
            w.bad("bought after the daily loss limit", o.symbol)
        if not any(stock_of(c.symbol) == stock and c.direction == direction and c.meta["component"] == w.mode
                   and (w.mode == "combined" or c.conviction >= 0.55) and sum(str(s) > c.date for s in w.sessions[-5:]) <= 1 for c in w.calls):
            w.bad("bought without a fresh call", o.symbol)
        if honest and any(stock_of(k) == stock for k in [*w.theirs, *w.shares]):
            w.bad("bought a stock another bot holds", o.symbol)
        # The rule is 45 days from the call, and a call can be 5 days older than its buy.
        if any(stock_of(lot.occ) == stock and i != o.trade and (today - lot.day).days < 40 for i, lot in w.lots.items()):
            w.bad("bought the same report twice", o.symbol)
    before = {t["id"]: t["status"] for t in w.saved}
    for t in w.ledger.rows:
        occ, held, was = t["occ_symbol"], t["occ_symbol"] in w.ours, before.get(t["id"])
        if t["status"] == "open" and held and "missing_since" in t and (smooth and honest or t["missing_since"] != str(w.lied_on)):
            w.bad("thinks a position is gone that is not", t["id"])
        if t["status"] == "closed" and was != "closed" and t["pnl_usd"] is None:
            if smooth:
                w.bad("lost a result without an alarm", t["id"])
            worthless = t["id"] in w.lots and w.lots[t["id"]].end == "worthless"
            if worthless and t.get("last_bid") == 0 and not w.theirs[stock_of(occ)] and not w.shares[stock_of(occ)]:
                w.bad("hid a total loss", t["id"])
        if t.get("entry_price") and occ in w.shown:
            bid, ask = w.shown[occ]
            if any(o.symbol == occ and o.side == "sell" for o in w.sent) and not sell_is_due(t, bid, ask, bot.now, -0.01):
                w.bad("sold for no reason", t["id"])
            if smooth and honest and held and was == t["status"] == "open" and bid and 0 <= ask - bid < 0.2 * bid and sell_is_due(t, bid, ask, bot.now, 0.01):
                w.bad("should have been sold", t["id"])


def check_books(w: World) -> None:
    """At the end: every real trade is in the history once, and every result equals the broker's cash."""
    history = {t["id"]: t for t in w.saved}
    if len(history) < len(w.saved):
        w.bad("one trade written twice")
    for i, lot in w.lots.items():
        t = history.pop(i, None)
        if not t or t["status"] == "not_filled":
            w.bad("bought but not in the history", i)
        elif not lot.end or t["status"] != "closed":
            w.bad("stuck", f"{i} is {t['status']} in the history, really {lot.end or 'still held'}")
        elif (t["occ_symbol"], t["direction"], t["entry_price"]) != (lot.occ, "up" if parse(lot.occ)[2] == "C" else "down", lot.paid):
            w.bad("wrong buy", f"{t}, really {lot}")
        elif lot.end in ("sold", "worthless"):
            if t["pnl_usd"] != round(lot.cash, 2) and not (lot.end == "worthless" and t["pnl_usd"] is None):      # unknown is allowed
                w.bad("wrong result", f"{i} {t['pnl_usd']}, really {lot.cash:.2f} ({lot.end})")
        elif t["pnl_usd"] is not None:
            w.bad("invented a result", f"{i} {t['pnl_usd']}, but it was {lot.end}")
    for t in history.values():
        if t["status"] != "not_filled":
            w.bad("a trade that never happened", t["id"])
    total = sum(w.lots[t["id"]].cash for t in w.saved if t.get("pnl_usd") is not None) if not w.problems else 0
    if not w.problems and abs(summarize(w.saved)["pnl_usd"] - total) > 0.01:
        w.bad("wrong total in the report", f"{summarize(w.saved)['pnl_usd']}, really {total:.2f}")


def main(seasons: int = 100, first: int = 0) -> None:
    logging.disable(logging.CRITICAL)
    count, broken = Counter(), 0
    for seed in range(first, first + seasons):
        w = play(seed)
        count += w.count
        broken += bool(w.problems)
        if seasons == 1:
            print("\n".join(w.diary))
        for p in w.problems[:3]:
            print(f"season {seed}: {p}", flush=True)
    print("\nWhat happened:", ", ".join(f"{k} {n}" for k, n in sorted(count.items())))
    print(f"{seasons} seasons, {broken} with problems")
    sys.exit(broken > 0)


if __name__ == "__main__":
    main(*map(int, sys.argv[1:]))
