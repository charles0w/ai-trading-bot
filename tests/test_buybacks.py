"""The buyback log: what counts as news, which opens count, and that nothing is lost, doubled or back-dated."""
from __future__ import annotations

import hashlib
import os
import random
import re
import shutil
import subprocess
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

pa = pytest.importorskip("pyarrow")
import pyarrow.parquet as pq  # noqa: E402

from atb import buybacks as b  # noqa: E402
from scripts import buyback_log as job  # noqa: E402
from trader_core.execution.risk import US_MARKET_HOLIDAYS  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
EXACT_TIMES = b.exact_times
NEW = ("Item 8.01 Other Events. On January 4, 2027, the Board of Directors of Example Corp. approved a new share repurchase "
       "program authorizing the repurchase of up to $250 million of its common stock. The program has no end date.")
BIGGER = "The Board of Directors increased the share repurchase program by $400 million to a total of $650 million of common stock."
OLD = ("Results for the quarter. The company repurchased 1.2 million shares in the quarter. As of December 31, 2026, $180 million "
       "remained under the share repurchase program authorized in 2024. The Board declared a dividend of $0.25 per share.")


def et(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=b.NY)


# ---- stand-ins: a source made of small parquet files, and a market that knows every price ----

class FakeSource:
    def __init__(self, folder: Path):
        self.folder, self.read, self.n = folder, [], 0

    def add(self, *filings, exhibits=(), name=None):
        """One update of the source: one file per folder, as the real one does it. Every filing has a contract attached."""
        self.n += 1
        name = name or f"part-{self.n:05d}"
        rows = {"documents": [dict(accession_no=i, cik=c, document_type=form, accepted_at=t, knowledge_date=t, url="u", text=x)
                              for i, c, t, x, form in (f if len(f) == 5 else (*f, "8-K") for f in filings)],
                "exhibits": [dict(accession_no=i, exhibit_id=f"{i}:{k}", exhibit_type=kind, accepted_at=t, text=x)
                             for k, (i, kind, t, x) in enumerate([*exhibits, *((f[0], "EX-10.1", f[2], "A contract.") for f in filings)])]}
        for kind, names in (("documents", b.DOC), ("exhibits", b.EXH)):
            p = self.folder / "data" / kind / f"{name}.parquet"
            p.parent.mkdir(parents=True, exist_ok=True)
            when = pa.timestamp("us", tz="UTC")
            pq.write_table(pa.Table.from_pylist(rows[kind], schema=pa.schema(
                [(c, when if c in ("accepted_at", "knowledge_date") else pa.string()) for c in names])), p)

    def files(self, folder):
        return [(str(p), hashlib.sha1(p.read_bytes()).hexdigest()[:16], p.stat().st_size)
                for p in sorted((self.folder / folder).glob("*.parquet"))]

    def open(self, path, size):
        self.read.append(Path(path).stem)
        return pq.ParquetFile(path)


SESSIONS = [d for i in range(400) if (d := date(2026, 12, 28) + timedelta(days=i)).weekday() < 5 and d not in US_MARKET_HOLIDAYS]


class Market:
    """Every stock opens at 100 and closes at 101 every day, unless a test says otherwise."""

    def __init__(self, now):
        self.now, self.opens, self.ends, self.splits, self.asked = now, {}, {}, {}, []

    def __call__(self, symbols, first, adjustment, listed):
        self.asked.append((set(symbols), adjustment, listed))
        out = {}
        for s in symbols:
            day, ratio = self.splits.get(s, (None, 1))
            f = {d: ratio if adjustment == "all" and day and d < day else 1 for d in SESSIONS}
            out[s] = {d: (self.opens.get((s, d), self.opens.get(s, 100)) / f[d], 101 / f[d]) for d in SESSIONS
                      if first <= d <= self.now.astimezone(b.NY).date() and d <= self.ends.get(s, date.max)}
        return {s: v for s, v in out.items() if v}


@pytest.fixture
def box(tmp_path, monkeypatch):
    """An empty repository with 20 small and 20 large stocks. box.run(time) is one pass."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ALPACA_API_KEY", "")
    monkeypatch.setenv("ALPACA_SECRET_KEY", "")
    lines = [f"S{i} small {i:010d}" for i in range(1, 21)] + [f"L{i} large {100 + i:010d}" for i in range(1, 21)]
    lines += ["GOOGL large 0000000200", "GOOG large 0000000200", "BRK-B small 0000000300,0000000301"]
    Path("data").mkdir()
    Path(b.UNIVERSE).write_text("\n".join(["# year 2027, ranked by dollar volume, prices to 2026-12-31", *lines]) + "\n")

    class Box:
        src, market = FakeSource(tmp_path / "hf"), None

        def run(self, when, *args, bars=True):
            now = (et(when) if isinstance(when, str) else when).astimezone(timezone.utc)
            self.market = self.market or Market(now)
            self.market.now = now
            return job.main(list(args), now=now, source=lambda: self.src, bars=self.market if bars else None)

        rows = property(lambda self: b.load(b.LEDGER))
    monkeypatch.setattr(b, "exact_times", lambda src, ids: {})
    return Box()


def plus(day: str, n: int) -> str:
    return str(SESSIONS[SESSIONS.index(date.fromisoformat(day)) + n])


# ---- 1. what counts as news ----

def test_a_new_plan_counts_and_an_old_one_that_is_mentioned_again_does_not():
    day = date(2027, 1, 5)
    assert b.flag([NEW], day).split() == ["$250000000"]
    assert b.flag([BIGGER], day).split() == ["$400000000", "$650000000"]
    assert b.flag(["See the press release.", NEW], day)                       # the news is often only in the exhibit
    assert b.flag([OLD], day) is None
    assert b.flag([NEW.replace("January 4, 2027", "March 4, 2026")], day) is None     # news from last spring
    assert b.flag(["x" * 45_000 + " " + NEW], day) is None                    # the research read the first 45,000 characters


def test_a_headline_is_not_glued_to_the_lines_around_it():
    """This source puts one line break after a headline, the research text had an empty line."""
    top = "Example Corp. Reports Record Revenue\nAnnounces $1 Billion Share Repurchase Program\nNet income rose to $90 million\n"
    assert b.flag([top], date(2027, 2, 5)).split() == ["$1000000000"]
    wrapped = "On February 4, 2027, Example Corp.\n(the Company) approved a new share repurchase\nprogram of up to $375 million of its common\nstock."
    assert b.flag([wrapped], date(2027, 2, 5)).split() == ["$375000000"]      # and a sentence that runs over several lines stays whole


def test_the_memory_of_a_company():
    seen = {}
    assert b.is_new("$250000000 ", 20000, seen)
    assert not b.is_new("$250000000 ", 20100, seen)                           # the same plan, in the next results
    assert b.is_new("$650000000 ", 20200, seen)                               # a larger one
    assert not b.is_new("$900000000 ", 20220, seen)                           # again within 30 days
    assert b.is_new("", 20400, seen) and not b.is_new("", 20490, seen)        # no size named: silence for 100 days
    b.save_memory({"1": {"$5": 20000, "any": 20480}}, {}, date(1970, 1, 1) + timedelta(days=20480), "m.jsonl")
    assert b.load_memory("m.jsonl")[0] == {"1": {"any": 20480}}               # what nobody asks for any more is dropped
    os.remove("m.jsonl")


@pytest.mark.parametrize("public,session", [
    ("2027-01-05 08:59", "2027-01-04"), ("2027-01-05 09:01", "2027-01-05"), ("2027-01-09 12:00", "2027-01-08"),     # Saturday
    ("2027-01-19 07:00", "2027-01-15")])                                      # the morning after Martin Luther King Day
def test_days_are_counted_as_in_the_research(public, session):
    assert b.day_number(et(public)) == (date.fromisoformat(session) - date(1970, 1, 1)).days


# ---- 2. which open counts ----

@pytest.mark.parametrize("seen,entry", [
    ("2027-01-06 02:47", "2027-01-06"),         # at night: this morning's open
    ("2027-01-06 09:29", "2027-01-06"), ("2027-01-06 09:30", "2027-01-07"), ("2027-01-06 12:00", "2027-01-07"),
    ("2027-01-08 18:40", "2027-01-11"),         # Friday evening
    ("2027-01-15 20:00", "2027-01-19"),         # Monday the 18th is a holiday
    ("2027-03-12 09:00", "2027-03-12"), ("2027-03-15 09:00", "2027-03-15"),   # the clocks change in between
    ("2027-03-25 17:00", "2027-03-29")])        # Good Friday
def test_we_buy_at_the_first_open_after_we_saw_it(box, seen, entry):
    box.src.add(("a-1", "0000000001", et("2027-01-05 16:10") if seen < "2027-01-09" else et(seen) - timedelta(hours=8),
                 NEW.replace("January 4", "March 1") if seen > "2027-03" else NEW))
    assert box.run(seen) == 0
    r, = box.rows
    assert r["status"] == "waiting" and "entry_day" not in r and b.at(r["seen_at"]) == et(seen)
    assert box.run(f"{entry} 23:00", "--settle") == 0
    assert box.rows[0]["status"] == "waiting"                                 # the day must be over
    box.run(et(f"{entry} 23:00") + timedelta(hours=2), "--settle")
    assert (box.rows[0]["status"], box.rows[0]["entry_day"]) == ("open", entry)


def test_clock_change_in_utc(box):
    """13:35 UTC is before the open on 12 March and after it on 15 March."""
    for i, (day, entry) in enumerate([(12, "2027-03-12"), (15, "2027-03-16")], 1):
        box.src.add((f"a-{i}", f"{i:010d}", datetime(2027, 3, day, 1, tzinfo=timezone.utc), NEW.replace("January", "March")))
        box.run(datetime(2027, 3, day, 13, 35, tzinfo=timezone.utc))
        box.run("2027-03-20 12:00", "--settle")
        assert box.rows[-1]["entry_day"] == entry


def test_a_late_job_gets_the_late_entry_and_shows_what_it_cost(box):
    """Filed on Monday evening, seen on Friday. And then no run for months."""
    box.src.add(("a-1", "0000000001", et("2027-01-04 16:10"), NEW))
    box.run("2027-01-08 12:00")
    box.market.opens = {("S1", date(2027, 1, 5)): 50, ("S1", date(2027, 1, 11)): 80}
    box.run("2027-09-01 12:00", "--settle")                                   # opens it ...
    box.run("2027-09-01 13:00", "--settle")                                   # ... and closes it
    r, = box.rows
    assert (r["entry_day"], r["research_day"], r["exit_day"]) == ("2027-01-11", "2027-01-05", plus("2027-01-11", 60))
    assert (r["entry_price"], r["ret_pct"], r["vs_five_pct"], r["vs_spy_pct"]) == (80, 25, 25, 25)
    assert r["late_pct"] is None                                              # nobody confirmed the time of the filing


def test_what_being_late_costs_where_the_time_is_certain(box, monkeypatch):
    """S1 is filed at 08:00, but the source first says 13:00. S2 stays a guess."""
    monkeypatch.setattr(b, "exact_times", lambda src, ids: {"a-1": (et("2027-01-05 08:00"),) * 2})
    box.src.add(*[(f"a-{i}", f"{i:010d}", et("2027-01-05 13:00"), NEW) for i in (1, 2)])
    box.run("2027-01-06 02:00")
    box.market.opens = {(s, d): p for s in ("S1", "S2") for d, p in ((date(2027, 1, 5), 50), (date(2027, 1, 6), 80))}
    box.run("2027-01-07 02:00")
    box.run("2027-04-30 12:00", "--settle")
    one, two = box.rows
    assert one["research_day"] == "2027-01-05" and one["late_pct"] == 75      # 50 -> 100 would have been +100%, not +25%
    assert two["ret_pct"] == 25 and two["late_pct"] is None


def test_a_time_counts_as_certain_only_if_the_source_says_so(tmp_path):
    t = et("2027-01-05 08:00")
    pq.write_table(pa.Table.from_pylist([dict(accession_no=i, accepted_at=t, knowledge_date=t, acceptance_zone_basis=z) for i, z in (
        ("a-1", "edgar_feed_stated_offset"), ("a-2", "zone_ambiguous_later_reading"), ("a-3", "edgar_feed_stated_offset"))]), tmp_path / "f")
    src = type("S", (), {"files": lambda *a: [("f", "1", 1)], "open": lambda *a: pq.ParquetFile(tmp_path / "f")})()
    assert EXACT_TIMES(src, ["a-1", "a-2"]) == {"a-1": (t, t)}


def test_times_that_cannot_be_read_do_not_stop_the_measuring(box, monkeypatch, capsys):
    monkeypatch.setattr(b, "exact_times", lambda *a: (_ for _ in ()).throw(b.Stop("the source has changed its columns")))
    box.src.add(("a-1", "0000000001", et("2027-01-05 16:10"), NEW))
    box.run("2027-01-06 02:00")
    assert box.run("2027-01-07 02:00") == 1 and "what being late costs" in capsys.readouterr().out
    assert box.rows[0]["status"] == "open"


def test_exit_is_the_open_60_sessions_later_and_not_before(box):
    box.src.add(("a-1", "0000000001", et("2027-01-05 16:10"), NEW))
    box.run("2027-01-06 02:00")
    box.run("2027-01-07 02:00", "--settle")
    last = plus("2027-01-06", 60)
    box.run(f"{last} 20:00", "--settle")
    assert box.rows[0]["status"] == "open"
    box.run(et(f"{last} 20:00") + timedelta(hours=8), "--settle")
    assert (box.rows[0]["status"], box.rows[0]["exit_day"]) == ("closed", last)


# ---- 3. one announcement, one row ----

def test_filings_that_come_twice_or_are_corrected_or_repeated(box):
    one = ("a-1", "0000000001", et("2027-01-05 16:10"), NEW)
    box.src.add(one)
    box.src.add(one, ("a-2", "0000000001", et("2027-01-05 17:00"), NEW),      # the same news in a second filing
                ("a-3", "0000000002", et("2027-01-05 17:00"), NEW, "8-K/A"),  # a correction
                ("a-4", "0000000999", et("2027-01-05 17:00"), NEW),           # not on our list
                ("a-5", "0000000003", et("2026-12-31 15:59"), NEW))           # before the test began
    box.run("2027-01-06 02:00")
    box.run("2027-01-07 02:00")
    assert [r["id"] for r in box.rows] == ["a-1"]


def test_news_in_an_exhibit_and_only_in_the_right_kind(box):
    t = et("2027-01-05 16:10")
    box.src.add(("a-1", "0000000001", t, "Results, see exhibit."), ("a-2", "0000000002", t, "Agreement, see exhibit."),
                exhibits=[("a-1", "EX-99.1", t, NEW), ("a-2", "EX-10.1", t, NEW), ("a-1", "EX-99.2", t, None)])
    box.run("2027-01-06 02:00")
    assert [(r["id"], r["sizes"]) for r in box.rows] == [("a-1", "$250000000")]


def test_two_share_classes_are_one_announcement(box):
    box.src.add(("a-1", "0000000200", et("2027-01-05 16:10"), NEW), ("a-2", "0000000301", et("2027-01-05 16:11"), NEW))
    box.run("2027-01-06 02:00")
    assert [(r["symbol"], r["group"], r["cik"]) for r in box.rows] == [("GOOGL", "large", "0000000200"), ("BRK-B", "small", "0000000300")]
    for i in range(200):                                                      # and GOOG is never its own opponent
        rows = []
        b.log_new(rows, {}, [dict(accession_no=f"x-{i}", cik="0000000200", document_type="8-K", accepted_at=et("2027-01-05 16:10"),
                                  knowledge_date=et("2027-01-05 16:10"), url="", texts={"": NEW})], b.Universe(), et("2027-01-06 02:00"))
        assert not {"GOOG", "GOOGL"} & set(rows[0]["five"]) and len(set(rows[0]["five"])) == 5


def test_the_five_can_be_drawn_again_and_are_not_events_themselves(box):
    box.src.add(*[(f"a-{i}", f"{i:010d}", et("2027-01-05 16:10"), NEW) for i in range(1, 13)])
    box.run("2027-01-06 02:00")
    assert len(box.rows) == 12
    for r in box.rows:
        pool = sorted(["BRK-B", *(f"S{i}" for i in range(13, 21))])
        assert r["five"] == random.Random(r["id"]).sample(pool, 5)


# ---- 4. prices ----

def closed(box, when="2027-04-30 12:00"):
    box.src.add(("a-1", "0000000001", et("2027-01-05 16:10"), NEW))
    box.run("2027-01-06 02:00")
    box.run("2027-01-07 12:00", "--settle")
    box.run(when, "--settle")
    return box.rows[0]


def test_a_split_on_the_way_is_not_a_gain_or_a_loss(box):
    box.market = Market(et("2027-01-06 02:00"))
    box.market.opens = {("S1", d): 400 for d in SESSIONS if d < date(2027, 2, 1)}
    box.market.splits = {"S1": (date(2027, 2, 1), 4)}
    r = closed(box)
    assert (r["entry_price"], r["ret_pct"]) == (400, 0)                       # $400 is what it really cost that day


def test_stocks_that_stop_trading_end_at_their_last_close(box):
    box.market = Market(et("2027-01-06 02:00"))
    box.src.add(("a-1", "0000000001", et("2027-01-05 16:10"), NEW))
    box.run("2027-01-06 02:00")
    gone = box.rows[0]["five"][0]
    box.market.ends = {"S1": date(2027, 2, 1), gone: date(2027, 3, 1)}
    r = closed(box)
    assert r["ret_pct"] == 1 and r["vs_five_pct"] == pytest.approx(0.8)       # 100 -> 101; one of the five also +1%
    assert r["stopped_trading"] == {"S1": "2027-02-01", gone: "2027-03-01"}
    assert "over: 1." in Path(b.SUMMARY).read_text()


def test_cheap_or_untraded_stocks_are_left_out(box):
    box.src.add(*[(f"a-{i}", f"{i:010d}", et("2027-01-05 16:10"), NEW) for i in (1, 2, 3)])
    box.run("2027-01-06 02:00")
    cheap = box.rows[2]["five"][0]
    box.market.opens, box.market.ends = {"S1": 4.99, cheap: 3}, {"S2": date(2027, 1, 5)}
    box.run("2027-01-07 12:00", "--settle")
    a, c, d = box.rows
    assert (a["status"], a["why"]) == ("skipped", "under $5")
    assert d["status"] == "open" and cheap in d["drawn"] and cheap not in d["five"] and len(d["five"]) == 4
    assert box.run("2027-01-13 12:00", "--settle") == 0 and box.rows[1]["status"] == "waiting"         # four sessions later
    assert box.run("2027-01-14 12:00", "--settle") == 0
    assert (box.rows[1]["status"], box.rows[1]["why"], box.rows[1]["entry_day"]) == ("skipped", "no price on the day of the entry", "2027-01-06")


class Holes(Market):
    """Alpaca does not know the stocks in `hidden`."""
    hidden: set = set()

    def __call__(self, symbols, *a):
        return {s: v for s, v in super().__call__(symbols, *a).items() if s not in self.hidden}


def test_one_bad_night_at_alpaca_costs_no_announcement(box, capsys):
    box.market = Holes(et("2027-01-06 02:00"))
    box.src.add(*[(f"a-{i}", f"{i:010d}", et("2027-01-05 16:10"), NEW) for i in (1, 2, 3)])
    box.run("2027-01-06 02:00")
    box.market.hidden = {s for s, _, _ in b.Universe().stocks}                # prices for SPY only
    for day in ("2027-01-07", "2027-01-20"):                                  # a fault of theirs: nobody is given up, however long it takes
        assert box.run(f"{day} 02:00", "--settle") == 1 and "for only 0 of" in capsys.readouterr().out
        assert {r["status"] for r in box.rows} == {"waiting"}
    one = box.rows[0]["five"][0]
    box.run("2027-01-21 02:00", "--settle")
    assert {r["status"] for r in box.rows} == {"waiting"}
    box.market.hidden = set()
    assert box.run("2027-01-22 02:00", "--settle") == 0
    assert {(r["status"], r["entry_day"], len(r["five"])) for r in box.rows} == {("open", "2027-01-06", 5)} and one in box.rows[0]["five"]


def test_late_in_the_year_two_of_the_five_can_be_gone(box):
    """The list of stocks is from January. That is no fault of Alpaca's, so no alarm."""
    box.market = Holes(et("2027-01-06 02:00"))
    box.src.add(("a-1", "0000000001", et("2027-01-05 16:10"), NEW))
    box.run("2027-01-06 02:00")
    box.market.hidden = set(box.rows[0]["five"][:2])
    assert box.run("2027-01-07 02:00", "--settle") == 0 and box.rows[0]["status"] == "waiting"
    assert box.run("2027-01-14 02:00", "--settle") == 0 and box.rows[0]["status"] == "open"
    assert box.rows[0]["five"] == box.rows[0]["drawn"][2:] and box.rows[0]["entry_day"] == "2027-01-06"


def test_a_stock_alpaca_no_longer_knows_does_not_block_the_result(box):
    box.market = Holes(et("2027-01-06 02:00"))
    box.src.add(*[(f"a-{i}", f"{i:010d}", et("2027-01-05 16:10"), NEW) for i in (1, 2, 3)])
    box.run("2027-01-06 02:00")
    box.run("2027-01-07 02:00", "--settle")
    five = box.rows[0]["five"]
    box.market.hidden = {five[0], "S2"}
    last = plus("2027-01-06", 60)
    assert box.run(et(f"{last} 02:00") + timedelta(days=1), "--settle") == 0 and box.rows[0]["status"] == "open"
    assert box.run(et(f"{plus(last, 5)} 23:00") + timedelta(hours=4), "--settle") == 0
    a, lost, _ = box.rows
    assert (a["status"], a["exit_day"], a["five"], a["no_prices"], a["vs_five_pct"]) == ("closed", last, five[1:], five[:1], 0)
    assert lost["status"] == "lost" and "... lost | 1 |" in Path(b.SUMMARY).read_text()


def test_a_new_ticker_is_followed_by_asking_for_the_old_name(box):
    """Alpaca translates a name if we say on which day it was the name. That day is saved in the row, so next year's list changes nothing."""
    r = closed(box)
    assert r["listed"] == "2026-12-31" and {x[2] for x in box.market.asked} == {"2026-12-31"}


def test_what_we_ask_alpaca(monkeypatch):
    alpaca = pytest.importorskip("alpaca.common.exceptions")
    asked, status = [], [400]
    monkeypatch.setattr(alpaca.APIError, "status_code", property(lambda self: status[0]))

    class Bar:
        timestamp, open, close = datetime(2027, 1, 6, 5, tzinfo=timezone.utc), 10.0, 11.0

    class Client:
        def get_stock_bars(self, q):
            asked.append(q)
            if "BAD" in q.symbol_or_symbols:
                raise alpaca.APIError('{"message": "invalid symbol"}')
            return type("R", (), {"data": {s: [Bar] for s in q.symbol_or_symbols}})

    got = b.alpaca_bars(Client())(["BRK-B", "BAD", "KO"], date(2027, 1, 5), "all", "2026-12-31")
    assert got == {s: {date(2027, 1, 6): (10.0, 11.0)} for s in ("BRK-B", "KO")}            # one bad name does not cost the others
    assert "BRK.B" in asked[0].symbol_or_symbols                              # Alpaca's way to write it
    q = asked[-1]
    assert (q.adjustment.value, q.feed.value, q.asof, q.timeframe.value) == ("all", "sip", "2026-12-31", "1Day")
    assert datetime.now(timezone.utc) - q.end.replace(tzinfo=timezone.utc) >= timedelta(minutes=15, seconds=59)
    status[0] = 403
    with pytest.raises(alpaca.APIError):                                      # wrong keys are not "no prices"
        b.alpaca_bars(Client())(["BAD"], date(2027, 1, 5), "all", "2026-12-31")


def test_without_keys_the_news_is_kept_and_the_run_is_red(box, capsys):
    box.src.add(("a-1", "0000000001", et("2027-01-05 16:10"), NEW))
    assert box.run("2027-01-06 02:00", bars=False) == 1
    assert "::error" in (out := capsys.readouterr().out) and "no Alpaca keys" in out
    assert box.rows[0]["status"] == "waiting" and "Announcements | 1 |" in Path(b.SUMMARY).read_text()


def test_prices_that_cannot_be_read_change_nothing(box, capsys):
    box.src.add(("a-1", "0000000001", et("2027-01-05 16:10"), NEW))
    box.run("2027-01-06 02:00")
    box.market = type("Down", (Market,), {"__call__": lambda *a: (_ for _ in ()).throw(TimeoutError("no answer"))})(et("2027-01-06 02:00"))
    assert box.run("2027-01-08 02:00", "--settle") == 1 and "no answer" in capsys.readouterr().out
    assert box.rows[0]["status"] == "waiting"


# ---- 5. the source ----

def test_a_source_that_is_down_old_or_changed_changes_nothing(box, capsys, monkeypatch):
    box.src.add(("a-1", "0000000001", et("2027-01-05 16:10"), NEW))
    box.run("2027-01-06 02:00")
    box.run("2027-01-07 02:00")
    before = {p: p.read_bytes() for p in Path(".").rglob("*") if p.is_file() and "hf" not in p.parts}

    def red(when, text):
        assert box.run(when) == 1
        out = capsys.readouterr().out
        assert "::error" in out and text in out and "nothing new was written down" in out
        assert before == {p: p.read_bytes() for p in Path(".").rglob("*") if p.is_file() and "hf" not in p.parts}
    red("2027-01-12 12:00", "nothing new in its documents since 2027-01-05")
    t = et("2027-01-11 16:10")
    box.src.add(("a-2", "0000000002", t, None), ("a-3", "0000000003", t, None), ("a-4", "0000000004", t, None))
    red("2027-01-12 02:00", "no text")
    p = next((tmp := box.src.folder / "data/documents").glob("*2.parquet"))
    pq.write_table(pq.read_table(p).rename_columns(["accession_no", "cik", "document_type", "accepted_at", "known_at", "url", "text"]), p)
    red("2027-01-12 02:00", "knowledge_date missing")
    t = pq.read_table(p).rename_columns(b.DOC)
    pq.write_table(t.set_column(3, "accepted_at", pa.array(["yesterday"] * len(t))), p)
    red("2027-01-12 02:00", "not what it was")
    p.write_bytes(b"<html>")
    red("2027-01-12 02:00", "not what it was")
    shutil.rmtree(tmp)
    red("2027-01-20 02:00", "nothing new in its documents since the beginning")
    monkeypatch.setattr(box, "src", type("Down", (), {"files": lambda *a: (_ for _ in ()).throw(b.Stop("cannot read it"))})())
    red("2027-01-12 02:00", "cannot read it")
    assert box.run("2027-04-30 12:00") == 1 and box.rows[0]["status"] == "closed"       # what is in the log is measured all the same


def test_after_christmas_the_source_is_five_days_old_and_healthy(box):
    box.src.add(("o-1", "0000000009", et("2027-12-22 17:00"), "Nothing."))
    assert box.run("2027-12-28 02:00") == 0


def a_day(box, day: str, n: int, news: int, kind="EX-99.1", text=NEW, **k):
    """One update: n filings of that day with empty words in the main document, the first with the news in its press release."""
    t = et(f"{day} 16:10")
    box.src.add(*[(f"{day}-{i}", f"{news if i == 0 else 9000 + i:010d}", t, "See exhibit.") for i in range(n)],
                exhibits=[(f"{day}-0", kind, t, text)], **k)


@pytest.mark.parametrize("fault", [dict(text=None), dict(kind="99.1")])
def test_press_releases_that_stop_coming_turn_the_run_red_at_once(box, capsys, fault):
    a_day(box, "2027-01-05", 120, 1)
    assert box.run("2027-01-06 02:00") == 0
    a_day(box, "2027-01-06", 120, 2, **fault)
    assert box.run("2027-01-07 02:00") == 1 and "none of the 120 filings of 2027-01-06" in capsys.readouterr().out
    a_day(box, "2027-01-06", 120, 2, name="part-00002")                       # repaired
    assert box.run("2027-01-08 02:00") == 0 and [r["symbol"] for r in box.rows] == ["S1", "S2"]


@pytest.mark.parametrize("folder", ["documents", "exhibits"])
def test_a_folder_that_pauses_is_noticed_and_caught_up(box, folder, capsys):
    a_day(box, "2027-01-05", 5, 1)
    box.run("2027-01-06 02:00")
    away = box.src.folder / "away"
    away.mkdir()
    for i, day in enumerate(("2027-01-06", "2027-01-07", "2027-01-08", "2027-01-11", "2027-01-12"), 2):
        a_day(box, day, 5, i)
        p = box.src.folder / f"data/{folder}/part-{i:05d}.parquet"
        p.rename(away / p.name)                                               # the other folder goes on
        code = box.run(et(f"{day} 23:00"))
    assert code == 1 and f"nothing new in its {folder} since 2027-01-05" in capsys.readouterr().out and len(box.rows) == 1
    for p in away.iterdir():
        p.rename(box.src.folder / f"data/{folder}" / p.name)
    assert box.run("2027-01-13 02:00") == 0 and len(box.rows) == 6


def test_one_filing_with_a_wrong_year_does_not_make_us_blind(box):
    box.src.add(("o-1", "0000000009", et("2027-01-04 16:10"), "Nothing."), ("o-2", "0000000019", et("2028-01-05 16:10"), "Nothing."))
    box.run("2027-01-05 02:00")
    for i, day in enumerate(("2027-01-05", "2027-01-06", "2027-01-07"), 1):
        box.src.add((f"a-{i}", f"{i:010d}", et(f"{day} 16:10"), NEW))
        assert box.run(et(f"{day} 23:00")) == 0
    assert len(box.rows) == 3


def test_one_filing_without_a_time_is_left_out_and_said(box, capsys):
    t = et("2027-01-05 16:10")
    box.src.add(("a-1", "0000000001", t, NEW), ("a-2", "0000000002", None, NEW), ("a-3", None, t, NEW), ("a-4", "0000000004", t, NEW))
    box.src.add(("a-5", "0000000005", t, NEW))
    assert box.run("2027-01-06 02:00") == 0
    assert [r["id"] for r in box.rows] == ["a-1", "a-4", "a-5"]
    assert "::warning" in (out := capsys.readouterr().out) and "'a-2', 'a-3'" in out


def test_files_that_are_renamed_and_split_cost_nothing_and_lose_nothing(box):
    old = [(f"o-{i}", f"{i:010d}", et("2026-06-01 12:00"), "Nothing.") for i in range(5)]
    fresh = [(f"a-{i}", f"{i:010d}", et("2027-01-05 16:10"), NEW) for i in (1, 2, 3)]
    box.src.add(*old)
    box.src.add(*fresh[:2])
    box.run("2027-01-06 02:00")
    shutil.rmtree(box.src.folder)
    box.src.read.clear()
    box.src.add(*fresh[1:], name="part-00000")                                # other names, other cuts, and one filing is new
    box.src.add(fresh[0], name="part-00001")
    box.src.add(*old[:2], name="part-00002")
    box.src.add(*old[2:], name="part-00003")
    box.run("2027-01-07 02:00")
    assert sorted(r["id"] for r in box.rows) == ["a-1", "a-2", "a-3"]
    assert b.at(next(r for r in box.rows if r["id"] == "a-3")["seen_at"]) == et("2027-01-07 02:00")      # not back-dated
    assert box.src.read.count("part-00002") == 2                              # one look at an old file in each folder, no more
    box.src.read.clear()
    box.run("2027-01-08 02:00")
    assert "part-00002" not in box.src.read


def test_a_gap_the_source_fills_later(box):
    box.src.add(("o-1", "0000000009", et("2027-02-01 12:00"), "Nothing."))
    box.run("2027-02-02 02:00")
    box.src.add(("a-1", "0000000001", et("2027-01-05 16:10"), NEW))           # a file with nothing but four weeks old news
    box.run("2027-02-03 02:00")
    box.run("2027-02-04 02:00", "--settle")
    assert [(r["id"], r["entry_day"]) for r in box.rows] == [("a-1", "2027-02-03")]


def test_an_older_filing_that_arrives_late_does_not_turn_back_the_memory(box):
    box.src.add(("a-1", "0000000001", et("2027-01-20 16:10"), NEW))
    box.run("2027-01-21 02:00")
    first = b.load_memory()[0]
    box.src.add(("y", "0000000009", et("2027-01-27 12:00"), "Nothing."))
    box.run("2027-01-28 02:00")
    box.src.add(("a-0", "0000000001", et("2027-01-05 16:10"), NEW), ("z", "0000000009", et("2027-01-28 12:00"), "Nothing."))
    box.run("2027-01-29 02:00")
    assert b.load_memory()[0] == first and len(box.rows) == 1


def test_no_prices_at_all_is_an_alarm(box, capsys):
    box.src.add(("a-1", "0000000001", et("2027-01-05 16:10"), NEW))
    box.run("2027-01-06 02:00")
    box.market.ends["SPY"] = date(2026, 1, 1)
    assert box.run("2027-01-08 02:00") == 1 and "no prices for SPY" in capsys.readouterr().out


def test_killed_between_the_two_files(box, monkeypatch):
    box.src.add(("a-1", "0000000001", et("2027-01-05 16:10"), NEW))
    done, save = [], b.save

    def once(*a):
        if done:
            raise KeyboardInterrupt
        done.append(save(*a))
    with monkeypatch.context() as m:
        m.setattr(b, "save", once)
        with pytest.raises(KeyboardInterrupt):
            box.run("2027-01-06 02:00")
    box.src.add(("a-2", "0000000001", et("2027-01-06 16:10"), NEW))           # the press release, a day later
    box.run("2027-01-07 02:00")
    assert [r["id"] for r in box.rows] == ["a-1"]


def test_reading_a_file_in_pieces():
    data = bytes(range(200))
    r = b.Remote(lambda a, z: data[a:z + 1], len(data))
    r.seek(-8, 2)
    assert r.read(8) == data[-8:] and r.read(1) == b"" and r.seek(10) == 10 and r.read(5) == data[10:15]


def test_an_answer_that_is_not_the_piece_we_asked_for():
    src = b.Source.__new__(b.Source)
    src.repo, src.version = "x/y", "1"
    src.get = lambda url, **h: type("R", (), {"status_code": status, "content": content})
    for status, content in ((200, b"x" * 1000), (206, b"<html>")):
        with pytest.raises(b.Stop, match="something else"):
            src.open("data/a.parquet", 1000)


def test_last_years_list_of_stocks_stops_the_job(box, capsys):
    before = Path(b.UNIVERSE).read_bytes()
    assert box.run("2028-01-03 12:00") == 1
    assert "for 2027. Build the one for 2028: python scripts/buyback_log.py --universe" in capsys.readouterr().out
    assert Path(b.UNIVERSE).read_bytes() == before and not Path(b.LEDGER).exists()


def test_the_new_list_of_stocks(tmp_path, monkeypatch, capsys):
    pd = pytest.importorskip("pandas")
    days = [str(d.date()) for d in pd.bdate_range("2027-01-01", "2027-12-31")]
    names = [f"A{i:04d}" for i in range(2700)]
    names[3], names[1500] = "TXNM", "DEAD"
    px = pd.DataFrame([(s, d, 20.0, 20.0, 1e6 - i) for i, s in enumerate(names) for d in days[:200 if s == "DEAD" else None][-205:]],
                      columns=["symbol", "report_date", "open", "close", "volume"])

    def put(some):
        for name, t in (("stock_prices", px), ("stock_tailing_eps", pd.DataFrame({"symbol": some})),
                        ("stock_profile", pd.DataFrame({"symbol": names, "industry": "Steel", "long_business_summary": "Makes steel."})),
                        ("stock_sec_filing", pd.DataFrame({"symbol": names, "cik": [str(1108426 if s == "TXNM" else 5_000_000 + i) for i, s in enumerate(names)]}))):
            t.to_parquet(tmp_path / f"{name}.parquet")
    monkeypatch.chdir(tmp_path)
    Path("data").mkdir()
    monkeypatch.setattr(b, "Source", lambda repo: type("S", (), {
        "repo": repo, "files": lambda *a: [(str(p), "", 0) for p in tmp_path.glob("*.parquet")], "open": lambda self, p, n: pq.ParquetFile(p)})())

    def build():
        return job.main(["--universe", "--prices", "stock_prices.parquet"], now=et("2028-01-03 12:00"))
    put(names)
    assert build() == 0
    lines = {x.split()[0]: x.split()[1:] for x in Path(b.UNIVERSE).read_text().splitlines()[1:]}
    assert len(lines) == 2699 and "DEAD" not in lines                         # no price since October: taken over or renamed
    assert lines["TXNM"] == ["large", "0001108426,0000081023"] and lines["A2699"][0] == "small"
    good = Path(b.UNIVERSE).read_text().replace("year 2028", "year 2027")
    for some, old in ((names[:30], good), (names, good.replace("\nA", "\nB"))):       # a source with holes; a list with other names than last year
        put(some)
        Path(b.UNIVERSE).write_text(old)
        assert build() == 1 and "looks wrong" in capsys.readouterr().out and Path(b.UNIVERSE).read_text() == old


# ---- 6. the summary ----

def test_the_numbers_of_the_summary():
    def row(group, day, five, status="closed"):
        return dict(group=group, status=status, symbol="X", entry_day=day, ret_pct=five + 1, vs_five_pct=five, vs_spy_pct=five - 1, late_pct=0.5)
    rows = [row("small", "2027-01-05", 4.3), row("small", "2027-01-20", 2.3), row("small", "2027-02-01", -0.7), row("small", "2027-03-01", 1.3),
            row("large", "2027-01-05", 1.1), row("large", "2027-03-05", 9, "open"), dict(group="large", status="skipped", symbol="Y")]
    assert b.months([r for r in rows if r["group"] == "small"]) == pytest.approx([3, -1, 1])
    table = {m[1].strip("* "): [x.strip() for x in m[2].split("|")] for m in re.finditer(r"^\| (.+?) \| (.+) \|$", b.summary(rows), re.M)}
    assert table["Announcements"] == ["4", "3", "7"] and table["... closed"] == ["4", "1", "5"] and table["... skipped"] == ["0", "1", "1"]
    assert table["... against its five"] == ["+1.80%", "+1.10%", "+1.66%"]
    assert table["Against its five, after costs"] == ["+1.50%", "+1.00%", "+1.40%"]
    assert table["Average month, after costs"] == ["+1.00%", "+1.00%", "+0.78%"]          # January of both: (4 + 2 + 1) / 3
    assert table["t of the months"] == ["0.87", "-", "0.80"]                              # small: 1 / (2 / sqrt 3)
    assert b.summary([]).count("| - | - | - |") == 7


def test_only_the_48_months_we_agreed_on_count():
    def row(day, five):
        return dict(group="large", status="closed", symbol="X", entry_day=day, ret_pct=0, vs_five_pct=five, vs_spy_pct=0, late_pct=None)
    rows = [row(f"{y}-{m:02d}-10", m) for y in range(2027, 2031) for m in range(1, 13)]
    before = [x for x in b.summary(rows).splitlines() if "onth" in x]
    assert b.months(rows + [row("2031-01-02", -50)]) == b.months(rows) and len(b.months(rows)) == 48
    assert before == [x for x in b.summary(rows + [row("2031-01-02", -50)]).splitlines() if "onth" in x]
    assert "| - |" in b.summary([row("2031-01-02", -50)])                     # and nothing breaks when none of them counts
    doc = (ROOT / "docs/buybacks.md").read_text()
    assert f"read once, on {b.READ_ON}" in doc and "from January 2027 to December 2030" in " ".join(doc.split()) and b.LAST_MONTH == "2030-12"


def test_the_summary_is_only_rewritten_when_it_changes(box):
    box.src.add(("a-1", "0000000009", et("2027-01-05 16:10"), "Nothing."))
    box.run("2027-01-06 02:00")
    os.utime(b.SUMMARY, (1, 1))
    box.run("2027-01-07 02:00")
    assert os.stat(b.SUMMARY).st_mtime == 1


# ---- 7. the files in the repository, and the workflow ----

def test_the_files_we_start_from():
    uni = b.Universe(ROOT / b.UNIVERSE)
    groups = [g for _, g, _ in uni.stocks]
    assert 900 <= groups.count("large") <= 1000 and 1500 <= groups.count("small") <= 2000
    assert len({s for s, _, _ in uni.stocks}) == len(uni.stocks) and all(re.fullmatch(r"\d{10}", c) for c in uni.company)
    for x in (ROOT / b.UNIVERSE).read_text().splitlines()[1:]:
        assert len(set(c := x.split()[2].split(","))) == len(c), x            # a number twice: the one of the subsidiary is missing
    memory, parts = b.load_memory(ROOT / b.MEMORY)
    assert len(memory) > 500 and parts and all(isinstance(d, int) for m in memory.values() for d in m.values())


def workflow() -> dict:
    yaml = pytest.importorskip("yaml")
    return yaml.safe_load((ROOT / ".github/workflows/buyback-log.yml").read_text())


def test_the_workflow():
    w = workflow()
    steps = {s.get("name"): s for s in w["jobs"]["log"]["steps"]}
    assert w["permissions"] == {"contents": "write"} and w["concurrency"]["group"] == "buyback-log"
    assert w["jobs"]["log"]["steps"][0]["with"]["ref"] == "main" and steps["Commit the log"]["if"] == "always()"
    for f in (b.LEDGER, b.MEMORY, b.UNIVERSE, b.SUMMARY):
        assert f in steps["Commit the log"]["run"]


@pytest.mark.parametrize("late", [0.2, 3, 6.4, 7, 10, 22])
def test_some_run_starts_between_the_update_of_the_source_and_the_open(late):
    """Update at about 07:14 UTC, open at 13:30 UTC in summer. GitHub's delay at the end of 2026: 6 to 7 hours."""
    starts = [(int(h) + int(m) / 60 + late) % 24 for c in workflow()[True]["schedule"] for m, hours, *_ in [c["cron"].split()] for h in hours.split(",")]
    assert any(7.5 < x < 13.4 for x in starts)


@pytest.mark.skipif(os.name == "nt" or not shutil.which("git"), reason="needs bash and git")
def test_the_log_is_saved_even_if_main_moved_meanwhile(tmp_path):
    script = next(s for s in workflow()["jobs"]["log"]["steps"] if s.get("name") == "Commit the log")["run"]
    env = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}

    def sh(cwd, text):
        return subprocess.run(["bash", "-e", "-c", text], cwd=cwd, env=env, capture_output=True, text=True)
    sh(tmp_path, "git init -q --bare -b main hub; git clone -q hub a; cd a; git checkout -q -b main; echo '/data/*' > .gitignore; git add .; git commit -qm 1; git push -q origin main; cd ..; git clone -q hub us")
    assert "nothing new" in sh(tmp_path / "us", script).stdout
    sh(tmp_path / "a", "echo x > other; git add .; git commit -qm 2; git push -q origin main")
    (tmp_path / "us/data").mkdir()
    (tmp_path / "us" / b.LEDGER).write_text("{}\n")
    done = sh(tmp_path / "us", "sleep() { :; }\n" + script)
    assert done.returncode == 0, done.stderr
    assert sh(tmp_path / "hub", "git show main:data/buybacks.jsonl main:other").stdout == "{}\nx\n"
