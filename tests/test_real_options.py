"""research/real_options.py against a fake Alpaca on this computer. No internet, no keys, no real prices.

The fake server behaves like the real one where it can hurt: replies come in pages that cut through a
symbol, some calls get "too many requests" or a server error, and contracts that never traded are left out.
"""
from __future__ import annotations

import json
import re
import threading
import time
from datetime import date, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pandas as pd
import pytest

from research import real_options as ro

ROOT = Path(__file__).resolve().parent.parent
FIELDS, PACE = ("o", "c", "vw", "n"), ro.PACE

# Sessions from 1 April to 20 June 2025, without the holidays in between.
DAYS = [str(d) for d in (date(2025, 4, 1) + timedelta(n) for n in range(81))
        if d.weekday() < 5 and str(d) not in ("2025-04-18", "2025-05-26", "2025-06-19")]
ENTRY, EXPIRY = "2025-04-07", "2025-05-16"


class FakeAlpaca(ThreadingHTTPServer):
    """price(path, symbol, day) returns (open, close, vwap, number of trades), or None when nothing traded.
    trouble: what goes wrong with the first calls. unknown: names that make Alpaca refuse the question."""
    daemon_threads = True

    def __init__(self, price, days=DAYS, page=10000, trouble=(), unknown=()):
        super().__init__(("127.0.0.1", 0), Handler)
        self.price, self.days, self.page = price, days, page
        self.trouble, self.unknown, self.calls = list(trouble), set(unknown), []
        threading.Thread(target=self.serve_forever, daemon=True).start()
        ro.DATA_URL = f"http://127.0.0.1:{self.server_address[1]}"

    def rows(self, path, ask):
        for s in sorted(ask["symbols"].split(",")):
            for d in self.days:
                if ask["start"][:10] <= d <= ask["end"][:10]:
                    bar = (1, 1, 1, 1) if s == ro.PROBE else self.price(path, s, d)
                    if bar:
                        yield s, {"t": d + "T04:00:00Z", **dict(zip(FIELDS, bar)), "h": 0, "l": 0, "v": 1}


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        me, url = self.server, urlsplit(self.path)
        ask = {k: v[0] for k, v in parse_qs(url.query).items()}
        me.calls.append((url.path, ask))
        names = ask["symbols"].split(",")
        trouble = me.trouble.pop(0) if me.trouble else None
        if self.headers.get("APCA-API-KEY-ID") != "key" or self.headers.get("APCA-API-SECRET-KEY") != "secret":
            return self.reply(401, {"message": "unauthorized."})
        if trouble == "silent":
            time.sleep(1.5)
        elif trouble == "half":
            return self.reply(200, None)
        elif trouble:
            return self.reply(trouble, {"message": "trouble, last price 123.45"})
        if me.unknown & set(names):
            return self.reply(400, {"message": "invalid symbol"})
        assert ask["timeframe"] == "1Day" and len(names) <= 100
        rows, start, found = list(me.rows(url.path, ask)), int(ask.get("page_token", 0)), {}
        end = start + min(me.page, int(ask["limit"]))
        for s, bar in rows[start:end]:
            found.setdefault(s, []).append(bar)
        self.reply(200, {"bars": found or None, "next_page_token": str(end) if end < len(rows) else None})

    def reply(self, status, body):
        text = b'{"bars": {' if body is None else json.dumps(body).encode()
        try:
            self.send_response(status)
            self.send_header("Content-Length", str(len(text)))
            if status == 302:
                self.send_header("Location", self.path)
            self.end_headers()
            self.wfile.write(text)
        except OSError:                                                 # the program stopped waiting for us
            pass

    def log_message(self, *a):
        pass


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    for name, value in (("ALPACA_API_KEY", "key"), ("ALPACA_SECRET_KEY", "secret"), ("NO_PROXY", "127.0.0.1")):
        monkeypatch.setenv(name, value)
    for name, value in (("PACE", 0), ("WAITS", (0.001,) * 8), ("DATA_URL", "http://127.0.0.1:1"), ("TIMEOUT", 1)):
        monkeypatch.setattr(ro, name, value)


def measured(option, stock=lambda d: (100, 100, 100, 9), entry=ENTRY, expiry=EXPIRY, side="call", symbol="ABC", split=0):
    """The program's result for one trade. option(strike, day) gives (close, vwap, number of trades) or None."""
    def price(path, s, d):
        bar = stock(d) if path == ro.STOCKS else option(int(s[-8:]) / 1000, d)
        return bar if path == ro.STOCKS or not bar else (0, *bar)
    server = FakeAlpaca(price, page=3)
    t = pd.DataFrame([{"symbol": symbol, "entry": entry, "expiry": expiry, "side": side, "split": split}])
    stocks = ro.bars(ro.STOCKS, [symbol.replace("-", ".")], DAYS[0], DAYS[-1])
    return ro.measure(t, DAYS, stocks).iloc[0], server


# ---- downloading ----

def test_pages_busy_signals_errors_and_silence_lose_nothing(capsys):
    truth = {f"S{i:03d}": {d: (i, i + 1, i + 2, 5) for d in DAYS if (i + int(d[-2:])) % 3} for i in range(130)}
    truth["S007"] = {}
    FakeAlpaca(lambda path, s, d: truth[s].get(d), page=70, trouble=[429, 500, 503, "half", 429, 429, "silent"])
    got = ro.bars(ro.STOCKS, sorted(truth), DAYS[2], DAYS[40])
    want = {s: {d: dict(zip(FIELDS, b)) for d, b in v.items() if DAYS[2] <= d <= DAYS[40]} for s, v in truth.items() if v}
    assert got == want and capsys.readouterr().err.count("ReadTimeout") == 1


def test_one_unknown_name_does_not_cost_the_others():
    names = [f"S{i:03d}" for i in range(150)]
    FakeAlpaca(lambda path, s, d: (1, 1, 1, 1), unknown=["S033", "S140"])
    assert set(ro.bars(ro.STOCKS, names, DAYS[0], DAYS[1])) == set(names) - {"S033", "S140"}


def test_never_more_than_200_calls_a_minute(monkeypatch):
    assert 60 / PACE < 200
    monkeypatch.setattr(ro, "PACE", .05)
    FakeAlpaca(lambda path, s, d: None)
    began = time.monotonic()
    for _ in range(5):
        ro.bars(ro.STOCKS, ["SPY"], DAYS[0], DAYS[0])
    assert time.monotonic() - began >= 4 * .05


@pytest.mark.parametrize("trouble, message", [([429] * 99, "no usable answer after 8 tries.*429"), ([403], "not in the plan.*403"),
                                              ([422], "did not accept.*422"), ([302], "did not accept.*302")])
def test_other_trouble_stops_with_a_clear_message_without_numbers_from_alpaca(trouble, message, capsys):
    FakeAlpaca(lambda *a: None, trouble=trouble)
    with pytest.raises(SystemExit, match=message) as e:
        ro.bars(ro.STOCKS, ["SPY"], DAYS[0], DAYS[1])
    assert "last price ###.##" in str(e.value) and "123" not in str(e.value) + capsys.readouterr().err


def test_wrong_keys_stop_at_once(monkeypatch):
    server = FakeAlpaca(lambda *a: None)
    monkeypatch.setenv("ALPACA_API_KEY", "wrong")
    with pytest.raises(SystemExit, match="keys are missing or wrong"):
        ro.bars(ro.OPTIONS, [ro.PROBE], "2024-03-04", "2024-03-08")
    assert len(server.calls) == 1


def test_a_hole_in_the_calendar_stops_the_program():
    assert ro.trading_days({"SPY": dict.fromkeys("abc"), "X": dict.fromkeys("abc"), "Y": dict.fromkeys("abcd")}) == ["a", "b", "c"]
    with pytest.raises(SystemExit, match="SPY are not complete.*b"):
        ro.trading_days({"SPY": dict.fromkeys("ac"), "X": dict.fromkeys("abc"), "Y": dict.fromkeys("abc")})
    with pytest.raises(SystemExit, match="SPY are not complete"):
        ro.trading_days({})


# ---- which contract ----

def test_contract_names():
    assert ro.contract("BRK-B", "2024-03-15", "call", 400) == "BRKB240315C00400000"
    assert ro.contract("F", "2025-04-17", "put", 9.5) == "F250417P00009500"


@pytest.mark.parametrize("listed, strike", [((97.5, 103), 97.5), ((98, 102), 98), ((103,), 103), ((96.5, 103.5), None)])
def test_nearest_strike_that_traded_within_3_percent_and_the_lower_one_in_a_tie(listed, strike):
    t, _ = measured(lambda k, d: (5, 5, 1) if k in listed else None)
    assert t.strike == strike and t.reason == ("" if strike else "no contract")


def test_strike_must_trade_on_the_entry_session_itself(monkeypatch):
    option = lambda k, d: (5, 5, 1) if k == 99 or d != ENTRY else None
    assert measured(option)[0].strike == 99
    ask = ro.bars                                                       # and also if Alpaca sends a day too many
    monkeypatch.setattr(ro, "bars", lambda path, names, first, last, **k: ask(path, names, DAYS[0], last, **k))
    assert measured(option)[0].strike == 99


def test_splits_and_missing_stock_prices_are_left_out():
    assert measured(None, split=1)[0].reason == "split"
    assert measured(None, stock=lambda d: None)[0].reason == "no stock price"


def test_class_b_shares_are_found():
    t, server = measured(lambda k, d: (5, 5, 1), symbol="BRK-B")
    assert t.contract == "BRKB250516C00100000" and server.calls[0][1]["symbols"] == "BRK.B"


# ---- the exits. Entry is Monday 7 April 2025, price 5, so the cost is 5 x 1.0225 = 5.1125 ----

@pytest.mark.parametrize("price, s0_day", [(7.5, "2025-04-09"), (7.49, "2025-05-02"), (3.5, "2025-04-09"), (3.51, "2025-05-02")])
def test_limits_and_25_days(price, s0_day):
    t, _ = measured(lambda k, d: None if k != 100 else (price, 77, 20) if d == "2025-04-09" else (5, 5, 20))
    assert t.S0_day == s0_day and t.S1_day == "2025-04-11"              # 25 days after entry, and the 5th session
    got = price if s0_day == "2025-04-09" else 5
    assert t.S0 == pytest.approx((got * .9775 - 5.1125) / 100) and t.S0_premium == pytest.approx(got * .9775 / 5.1125 - 1)
    assert t.S1 == pytest.approx((5 * .9775 - 5.1125) / 100)
    assert t.S0_vwap == pytest.approx(((77 if s0_day == "2025-04-09" else 5) * .9775 - 5.1125) / 100)
    assert t.S0_next == pytest.approx((5 * .9775 - 5.1125) / 100)       # at the vwap of the session after that


def test_a_limit_counts_when_hit_exactly_and_on_the_entry_session():
    for paid, last in ((1.1, 1.65), (3, 2.1), (5, 8)):
        assert measured(lambda k, d: (last, paid, 20) if d == ENTRY else (paid, paid, 20))[0].S0_day == ENTRY


@pytest.mark.parametrize("expiry, s0_day", [("2025-04-17", "2025-04-14"), ("2025-04-16", "2025-04-11")])
def test_five_days_before_expiry(expiry, s0_day):
    t, _ = measured(lambda k, d: (5, 5, 20), entry="2025-04-01", expiry=expiry)
    assert t.S0_day == s0_day                                           # 12 April is a Saturday, so the Monday after


def test_a_session_without_a_trade_has_no_price():
    quiet = {"2025-04-11", "2025-04-14", *(d for d in DAYS if "2025-05-02" <= d <= "2025-05-07")}
    t, _ = measured(lambda k, d: None if d in quiet else (5, 5, 20))
    assert t.S1_day == "2025-04-15" and t.S0_day == "2025-05-08"


@pytest.mark.parametrize("side, close, worth", [("call", 112, 12), ("put", 112, 0), ("put", 91, 9)])
@pytest.mark.parametrize("last_day", [EXPIRY, "2025-05-14"])            # or the stock itself stopped trading two days earlier
def test_an_option_that_never_trades_again_is_exercised_without_cost(side, close, worth, last_day):
    t, _ = measured(lambda k, d: (5, 5, 20) if d == ENTRY and k == 100 else None, side=side,
                    stock=lambda d: None if d > last_day else (100, close if d == last_day else 100, 80, 9))
    assert t.S0_day == t.S1_day == EXPIRY and t.S0_n == 0
    assert t.S0 == t.S1 == pytest.approx((worth - 5.1125) / 80)         # divided by the stock's vwap, 80


# ---- totals and the answer ----

def made_up(lead=(.001, .002, .003) * 4):
    """12 quarters of 40 trades, in which S1 beats S0 by lead[quarter], and a 13th quarter that is too small to count.
    Half of the trades are on the 72 names, and half are on busy options."""
    rows = [{"quarter": f"Q{i:02d}", "S0": .01, "S1": .01 + v, "bot72": n % 2, "S1_n": 10 if n % 4 < 2 else 9}
            for i, v in enumerate(lead) for n in range(40)]
    t = pd.DataFrame(rows + [{"quarter": "small", "S0": .01, "S1": -9., "bot72": n % 2, "S1_n": 10} for n in range(9)])
    return t.assign(S0_vwap=t.S0, S1_vwap=t.S1, S0_next=t.S0, S1_next=t.S1, S0_premium=.1, S1_premium=.1, entry_n=10, S0_n=10, reason="", entry_price=3.,
                    model_price=.02, stock_open=100., model_s0=0., model_s1=0., stock_move=0., day_move=0.)


def test_average_and_t_over_quarters_with_at_least_10_trades():
    R = ro.totals(made_up(), made_up())
    assert R["question_1"]["all"] == {"mean_pct": pytest.approx(.2), "t": pytest.approx(.002 / (.000852803 / 12 ** .5), rel=1e-5),
                                      "quarters": 12, "trades": 480}
    assert R["question_1"]["answer"] == "sell after 5 sessions" and all(R["question_1"]["conditions"].values())
    assert R["question_2"]["real_entry_price_over_batch_4_price"]["50%"] == pytest.approx(1.5)


def shifted(t, column, value):
    """Half of the trades, those with `column` == value, lose .001 with S1. The others make up for it."""
    return t.assign(S1=t.S0 + (2 * (t.S1 - t.S0) + .001).where(t[column] != value, -.001))


def near(t_value):
    """Two kinds of quarters that give exactly this t."""
    d = .002 * 11 ** .5 / t_value
    return made_up((.002 - d, .002 + d) * 6)


@pytest.mark.parametrize("base, late, fails", [
    (near(3.1001), made_up(), None),
    (near(3.0999), made_up(), ["t is at least 3.1"]),
    (shifted(made_up(), "bot72", 1), made_up(), ["positive on the bot's 72 names"]),
    (shifted(made_up(), "S1_n", 10), made_up(), ["positive on options with at least 10 trades a day"]),
    (made_up(), made_up((-.0001,) * 12), ["positive when bought one session later"]),
    (made_up().assign(S1_vwap=.0099), made_up(), ["positive when sold at the session's average price"]),
    # If one quarter carries everything, t is never above 1, so this line cannot fail alone.
    (made_up((.05, *(-.0001,) * 11)), made_up(), ["t is at least 3.1", "positive without any one quarter"])])
def test_every_condition_is_needed(base, late, fails):
    q1 = ro.totals(base, late)["question_1"]
    assert [name for name, c in q1["conditions"].items() if not c] == (fails or [])
    assert q1["answer"] == ("leave the bot alone" if fails else "sell after 5 sessions")


def test_no_trades_means_no_answer():
    with pytest.raises(SystemExit, match="no answer"):
        ro.totals(made_up().assign(reason="no contract"), made_up())


# ---- the whole program ----

NAMES = ["NA", "BRK-B", *(f"AA{c}" for c in "ABCDEFGHIJ")]                # pandas would read "NA" as an empty cell


def run_all(tmp_path, monkeypatch, price, **server):
    """Twelve trades through the program's front door. Returns the fake server."""
    head = "symbol,entry_date,side,quarter,bot72,expiry,split,late_entry_date,late_expiry,model_price,model_s0,model_s1,day_move\n"
    (tmp_path / "trades.csv").write_text(head + "".join(
        f"{s},2025-04-07,call,2025Q2,1,2025-05-16,0,2025-04-08,2025-05-16,0.05,0.01,0.02,0\n" for s in NAMES))
    monkeypatch.setattr("sys.argv", ["real_options.py", str(tmp_path / "trades.csv"), str(tmp_path / "totals.json")])
    fake = FakeAlpaca(price, days=["2024-03-04", *DAYS], page=50, **server)
    ro.start()
    return fake


def prices(path, s, d):
    """Every stock at 100.37. Only the option at 101 is listed, and AAA's did not trade on 8 April."""
    if path == ro.STOCKS:
        return None if "-" in s else (100.37, 100.37, 100.37, 50)
    return (4.3219,) * 3 + (50,) if s[-8:] == "00101000" and (s[:4], d) != ("AAA2", "2025-04-08") else None


def test_the_whole_program_shows_totals_and_no_prices(tmp_path, monkeypatch, capsys):
    fake = run_all(tmp_path, monkeypatch, prices, trouble=[429, 500])
    R, shown = json.loads((tmp_path / "totals.json").read_text()), capsys.readouterr()
    assert (R["trades"]["used"], R["trades"]["used_one_session_later"], R["trades"]["left_out"]) == (12, 11, {})
    assert R["question_1"]["answer"] == "leave the bot alone" and shown.out.startswith("## Answer: leave the bot alone")
    assert {path for path, _ in fake.calls} == {ro.STOCKS, ro.OPTIONS}
    assert not any(x in shown.out + shown.err + json.dumps(R) for x in ("4.32", "100.37", "AAB", "BRK", "00101000", "secret"))


def test_no_option_history_stops_before_the_download(tmp_path, monkeypatch):
    monkeypatch.setattr(ro, "PROBE", "NOT-THERE")
    monkeypatch.setattr(FakeAlpaca, "rows", lambda *a: [])
    with pytest.raises(SystemExit, match="no option history"):
        run_all(tmp_path, monkeypatch, prices)


def test_an_unexpected_mistake_does_not_show_its_message(tmp_path, monkeypatch, capsys):
    with pytest.raises(SystemExit, match=r"made a mistake: TypeError in lines \[[\d, ]+\]") as e:
        run_all(tmp_path, monkeypatch, lambda path, s, d: ("4.3219",) * 3 + (50,))        # prices as text, not as numbers
    assert "4.32" not in str(e.value) + capsys.readouterr().err


def test_the_program_can_only_read():
    code = Path(ro.__file__).read_text()
    assert code.count("web.") == 1 and "web.get(DATA_URL + path" in code          # one place talks to the network
    assert re.findall(r"https?://[\w./]+", code) == ["https://data.alpaca.markets"]
    assert not any(word in code for word in ("import alpaca", "from alpaca", "TradingClient", ".post(", "/orders"))


# ---- the files next to it ----

def test_the_list_of_trades_is_the_one_in_the_protocol():
    t = pd.read_csv(ROOT / "research/real_options_trades.csv", keep_default_na=False)
    assert (len(t), t.bot72.sum(), t.split.sum(), t.quarter.nunique()) == (5134, 436, 20, 12)
    assert t.entry_date.min() >= "2024-02-15" and t.entry_date.max() <= "2026-11-30" and not t.duplicated(["symbol", "entry_date"]).any()
    assert {d for d in t.expiry if date.fromisoformat(d).weekday() != 4} == {"2025-04-17", "2026-06-18"}     # Good Friday, Juneteenth
    lead = ro.row(t.model_s1 - t.model_s0, t.quarter)
    assert lead == {"mean_pct": pytest.approx(.1609, abs=1e-4), "t": pytest.approx(3.397, abs=1e-3), "quarters": 12, "trades": 5134}


def test_the_job_starts_by_hand_reads_only_and_keeps_the_keys_in_one_step():
    yaml = pytest.importorskip("yaml")
    w = yaml.safe_load((ROOT / ".github/workflows/real-options.yml").read_text())
    assert list(w[True]) == ["workflow_dispatch"] and w["permissions"] == {"contents": "read"}            # YAML reads "on" as true
    (job,), steps = w["jobs"].values(), w["jobs"]["measure"]["steps"]
    assert "env" not in w and "env" not in job and [s["name"] for s in steps if "secrets." in str(s)] == ["Replay the trades"]
    assert set(re.findall(r"secrets\.(\w+)", str(w))) == {"ALPACA_API_KEY", "ALPACA_SECRET_KEY"}
    assert [s["uses"].split("@")[0] for s in steps if "uses" in s] == ["actions/checkout", "actions/setup-python"]     # nothing uploads
    packages = [p for p in (ROOT / "research/requirements.txt").read_text().splitlines() if p and not p.startswith("#")]
    assert all(re.fullmatch(r"[\w.-]+==[\w.]+", p) and "alpaca" not in p for p in packages)
