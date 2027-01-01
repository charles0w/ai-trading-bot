"""Should the bot sell after 5 sessions? A test on real option prices (batch 5, step 2).

Today the bot sells at +50%, at -30%, or after 25 days. This program replays 5,134 past calls of the
model with real prices and compares that with selling after 5 sessions. The rules were written down
before any price was seen: research/PROTOCOL-batch5.md in the repo evals-project. The list of trades
comes from batch5_trades.py in the same folder.

It can only read. Every request goes through get() below, which can only GET from Alpaca's market-data
address, so no order can be placed. It shows totals, never a price: this repo is public, and Alpaca's
prices may not be republished.

Run: ALPACA_API_KEY=... ALPACA_SECRET_KEY=... python research/real_options.py trades.csv totals.json
About 3,000 calls at 150 a minute: count on 20 to 40 minutes.
"""
import json
import math
import os
import re
import sys
import time
import traceback
from collections import Counter
from datetime import date

import pandas as pd
import requests

DATA_URL = "https://data.alpaca.markets"
STOCKS, OPTIONS = "/v2/stocks/bars", "/v1beta1/options/bars"
RAW = {"adjustment": "raw", "feed": "sip"}      # stock prices as they traded, from all exchanges
PROBE = "AAPL240315C00175000"                   # an old, busy contract. No bars for it = no option history
PACE = 0.4                                      # seconds between calls: 150 a minute of the 200 allowed, the bot needs some too
TIMEOUT = 30                                    # seconds without an answer
WAITS = (5, 10, 20, 40, 60, 60, 60, 60, 60, 60, 60, 60)     # seconds after each failed try: about 9 minutes in all
SPREAD, NEAR, LEAST = 0.045, 0.03, 10           # cost, largest strike distance, trades per quarter
web, last_call = requests.Session(), 0.0


def say(text):
    """Progress goes to stderr, so that stdout holds nothing but the result."""
    print(text, file=sys.stderr, flush=True)


# ---- downloading ----

def get(path, params):
    """One reply from Alpaca. Waits and tries again when it is busy (429), broken (5xx) or silent.
    Returns None when Alpaca does not accept the question (400), which one unknown name can cause."""
    global last_call
    keys = {"APCA-API-KEY-ID": os.environ.get("ALPACA_API_KEY", "").strip(),
            "APCA-API-SECRET-KEY": os.environ.get("ALPACA_SECRET_KEY", "").strip()}
    for wait in WAITS:
        time.sleep(max(0, last_call + PACE - time.monotonic()))
        last_call = time.monotonic()
        try:
            r = web.get(DATA_URL + path, params=params, headers=keys, timeout=TIMEOUT, allow_redirects=False)
            if r.status_code == 200:
                return r.json()
            status, text = r.status_code, r.text[:200]
        except requests.RequestException as e:          # no connection, no answer, or half an answer
            status, text = 0, type(e).__name__
        problem = f"{path}: status {status}, {re.sub('[0-9]', '#', text)}"     # no number of Alpaca's in the log
        if status in (401, 403):
            sys.exit(f"Alpaca refused. The keys are missing or wrong, or this data is not in the plan. {problem}")
        if status == 400:
            if "," not in params["symbols"]:
                say(f"  one name left out. {problem}")
            return None
        if status and status != 429 and status < 500:
            sys.exit(f"Alpaca did not accept the question. {problem}")
        say(f"  waiting {wait} seconds. {problem}")
        time.sleep(wait)
    sys.exit(f"Alpaca gave no usable answer after {len(WAITS)} tries. Start again later. {problem}")


def bars(path, symbols, first, last, **more):
    """Daily bars from day `first` to day `last`: {symbol: {day: bar}}. What never traded is simply missing."""
    found, todo = {}, [symbols[i:i + 100] for i in range(0, len(symbols), 100)]
    while todo:
        names = todo.pop()
        ask = {"symbols": ",".join(names), "timeframe": "1Day", "limit": 10000,
               "start": f"{first}T00:00:00Z", "end": f"{last}T23:59:59Z", **more}
        while True:
            reply = get(path, ask)
            if reply is None:                           # find the unknown name by asking for each half
                half = len(names) // 2
                todo += [names[:half], names[half:]] if half else []
                break
            for s, rows in (reply.get("bars") or {}).items():       # one symbol can be split over two pages
                # A bar is stamped with midnight in New York, which is 4 or 5 in the morning UTC of the same day.
                found.setdefault(s, {}).update({b["t"][:10]: {k: b[k] for k in ("o", "c", "vw", "n")}
                                                for b in rows if b["n"] and b["vw"]})
            if not reply.get("next_page_token"):
                break
            ask["page_token"] = reply["next_page_token"]
    return found


def trading_days(stock):
    """A day on which SPY traded is a session. Stops if SPY misses a day on which many others traded:
    the 5th session would silently become the 6th."""
    sessions = sorted(stock.get("SPY", {}))
    others = Counter(day for days in stock.values() for day in days)
    holes = sorted(day for day, n in others.items() if n > len(stock) / 2 and day not in stock.get("SPY", {}))
    if holes or not sessions:
        sys.exit(f"Alpaca's prices for SPY are not complete. Missing: {holes[:10] or 'everything'}")
    return sessions


# ---- the trades ----

def strikes_near(price):
    """Strikes that may exist within 3% of the price, nearest first. Listed strikes are 0.5, 1, 2.5, 5 or 10
    dollars apart, so all are multiples of 0.5. The sort keeps the lower strike first in a tie."""
    low, high = math.ceil(2 * price * (1 - NEAR) - 1e-9), math.floor(2 * price * (1 + NEAR) + 1e-9)
    return sorted((n / 2 for n in range(low, high + 1)), key=lambda k: abs(k - price))


def contract(symbol, expiry, side, strike):
    """BRK-B, 2024-03-15, call, 400 -> BRKB240315C00400000"""
    root = symbol.replace("-", "").replace(".", "")
    return f"{root}{expiry[2:].replace('-', '')}{'C' if side == 'call' else 'P'}{round(strike * 1000):08d}"


def days_between(a, b):
    return (date.fromisoformat(b) - date.fromisoformat(a)).days


def exit_day(shape, days, path, paid):
    """First session on which the shape sells. None if the option never trades again. days = entry to expiry."""
    for i, day in enumerate(days):
        if day not in path:
            continue                                    # no trade, no price: wait for the next session
        if shape == "S1" and i >= 4:                    # the 5th session, entry is the 1st
            return day
        if shape == "S0":
            gain = round(path[day]["c"] / paid - 1, 9)  # rounded, so that exactly -30% counts as -30%
            if gain >= .50 or gain <= -.30 or days_between(days[0], day) >= 25 or days_between(day, days[-1]) <= 5:
                return day
    return None


def settle(t, days, path, closes):
    """Adds the S0 and S1 results to trade t. Profit is per share, divided by the stock's vwap at entry."""
    t["entry_price"], t["entry_n"] = path[days[0]]["vw"], path[days[0]]["n"]
    cost = t["entry_price"] * (1 + SPREAD / 2)
    for shape in ("S0", "S1"):
        day = exit_day(shape, days, path, t["entry_price"])
        if day:
            bar, later = path[day], min((d for d in path if d > day), default=day)
            n, *got = bar["n"], *(price * (1 - SPREAD / 2) for price in (bar["c"], bar["vw"], path[later]["vw"]))
        else:                                           # exercised on expiry day, without selling cost
            day, n = days[-1], 0
            close = closes[max(d for d in closes if d <= day)]["c"]
            got = [max(0., close - t["strike"] if t["side"] == "call" else t["strike"] - close)] * 3
        result, at_vwap, next_session = [(g - cost) / t["stock_vwap"] for g in got]
        t |= {shape: result, shape + "_vwap": at_vwap, shape + "_next": next_session,
              shape + "_premium": got[0] / cost - 1, shape + "_day": day, shape + "_n": n}


def by(rows, name):
    groups = {}
    for r in rows:
        groups.setdefault(r[name], []).append(r)
    return sorted(groups.items())


def measure(trades, sessions, stock):
    """Finds the contract and the results of every trade. `reason` says why a trade is left out."""
    rows = trades.to_dict("records")
    for t in rows:
        bar = stock.get(t["symbol"].replace("-", "."), {}).get(t["entry"])
        t["reason"] = "split" if t["split"] else "" if bar else "no stock price"
        if bar:
            t["stock_open"], t["stock_vwap"], t["stock_move"] = bar["o"], bar["vw"], bar["c"] / bar["o"] - 1
    for day, group in by([t for t in rows if not t["reason"]], "entry"):        # 1. which strikes traded at entry?
        wanted = [{contract(t["symbol"], t["expiry"], t["side"], k): k for k in strikes_near(t["stock_open"])}
                  for t in group]
        traded = bars(OPTIONS, sorted(set().union(*wanted)), day, day)
        for t, strikes in zip(group, wanted):
            t["contract"] = next((c for c in strikes if day in traded.get(c, {})), None)
            t["strike"] = strikes.get(t["contract"])
            t["entry_bar"] = traded[t["contract"]][day] if t["contract"] else None
            t["reason"] = "" if t["contract"] else "no contract"
    for expiry, group in by([t for t in rows if not t["reason"]], "expiry"):    # 2. their prices until expiry
        say(f"  options that end on {expiry}")
        path = bars(OPTIONS, sorted({t["contract"] for t in group}), min(t["entry"] for t in group), expiry)
        for t in group:
            days = sessions[sessions.index(t["entry"]):sessions.index(expiry) + 1]
            settle(t, days, path.get(t["contract"], {}) | {t["entry"]: t["entry_bar"]},
                   stock[t["symbol"].replace("-", ".")])
    return pd.DataFrame(rows)


# ---- totals ----

def quarters(v, q):
    """Average per quarter, for quarters with at least 10 trades."""
    g = v.groupby(q).agg(["mean", "size"])
    return g["mean"][g["size"] >= LEAST]


def row(v, q):
    """Average of the quarterly averages in %, with its plain t."""
    b = quarters(v, q)
    error = b.sem()                                     # "not a number" with fewer than 2 quarters, and then t is too
    return {"mean_pct": 100 * b.mean(), "t": b.mean() / error if error > 0 else math.nan, "quarters": len(b),
            "trades": int(q.isin(b.index).sum())}


def totals(base, late):
    """Everything the protocol asks for. base: the trades as they are. late: entered one session later."""
    used, late, out = base[base.reason == ""], late[late.reason == ""], base[base.reason != ""]
    if used.empty:
        sys.exit("Not one trade found a contract, so there is no answer.")
    lead, mine = used.S1 - used.S0, used.bot72 == 1
    busy = (used[["entry_n", "S0_n", "S1_n"]] >= 10).all(axis=1)
    q = quarters(lead, used.quarter)
    without = {a: 100 * q.drop(a).mean() for a in q.index}
    q1 = {"all": row(lead, used.quarter), "bot72": row(lead[mine], used.quarter[mine]),
          "one_session_later": row(late.S1 - late.S0, late.quarter),
          "at_least_10_trades": row(lead[busy], used.quarter[busy]),
          "exit_at_vwap": row(used.S1_vwap - used.S0_vwap, used.quarter)}
    conditions = {"t is at least 3.1": q1["all"]["t"] >= 3.1,
                  "positive on the bot's 72 names": q1["bot72"]["mean_pct"] > 0,
                  "positive without any one quarter": bool(without) and all(v > 0 for v in without.values()),
                  "positive when bought one session later": q1["one_session_later"]["mean_pct"] > 0,
                  "positive on options with at least 10 trades a day": q1["at_least_10_trades"]["mean_pct"] > 0,
                  "positive when sold at the session's average price": q1["exit_at_vwap"]["mean_pct"] > 0}
    ratio = used.entry_price / (used.model_price * used.stock_open)
    q2 = {name: {shape: {"of_stock": row(u[shape], u.quarter), "of_premium": row(u[shape + "_premium"], u.quarter)}
                 for shape in ("S0", "S1")} for name, u in (("all", used), ("bot72", used[mine]))}
    return {
        "trades": {
            "listed": len(base), "used": len(used), "used_bot72": int(mine.sum()), "used_one_session_later": len(late),
            "left_out": out.reason.value_counts().to_dict(),
            "left_out_bot72": out.reason[out.bot72 == 1].value_counts().to_dict(),
            "never_sold_so_exercised": {shape: int((used[shape + "_n"] == 0).sum()) for shape in ("S0", "S1")},
            # Not in the protocol, and it changes nothing. Many of these = Alpaca gave another company's prices.
            "stock_moved_differently_in_batch_4": int(((used.stock_move - used.day_move).abs() > .01).sum())},
        "question_1": {
            **q1, "mean_pct_without_each_quarter": without,
            "on_premium": row(used.S1_premium - used.S0_premium, used.quarter),
            "batch_4_on_these_trades": row(used.model_s1 - used.model_s0, used.quarter),
            # Not in the protocol, and it changes nothing. Prices that jump up and down for a day make today's rule sell
            # at a bad moment, which looks like a lead. Selling both a session later, at the vwap, takes that out.
            "both_sold_one_session_after_the_signal": row(used.S1_next - used.S0_next, used.quarter),
            "conditions": {name: bool(c) for name, c in conditions.items()},
            "answer": "sell after 5 sessions" if all(conditions.values()) else "leave the bot alone"},
        "question_2": {
            **q2, "no_contract_pct": 100 * (out.reason == "no contract").sum() / (base.reason != "split").sum(),
            "real_entry_price_over_batch_4_price": {f"{p}%": ratio.quantile(p / 100) for p in (25, 50, 75)}}}


def in_words(R):
    """The result in a few plain sentences, for the page of the run."""
    n, q1, s0 = R["trades"], R["question_1"], R["question_2"]["all"]["S0"]
    return "\n".join([
        f"## Answer: {q1['answer']}", "",
        f"Selling after 5 sessions instead of today's rule: {q1['all']['mean_pct']:+.2f}% of the stock price "
        f"per trade, t {q1['all']['t']:.2f}. The change needs every line here to say yes:", "",
        *(f"- {name}: {'yes' if c else 'NO'}" for name, c in q1["conditions"].items()), "",
        f"Today's rule itself: {s0['of_stock']['mean_pct']:+.2f}% of the stock price per trade, or "
        f"{s0['of_premium']['mean_pct']:+.1f}% of the money paid for the option (t {s0['of_premium']['t']:.2f}), "
        "costs included.", "",
        f"Trades used: {n['used']} of {n['listed']}. Left out: "
        + (", ".join(f"{v} ({k})" for k, v in n["left_out"].items()) or "none") + "."])


def main(trades_file, out):
    trades = pd.read_csv(trades_file, keep_default_na=False)        # otherwise a stock called NA would be read as empty
    first, last = trades.entry_date.min(), max(trades.expiry.max(), trades.late_expiry.max())
    if not bars(OPTIONS, [PROBE], "2024-03-04", "2024-03-08").get(PROBE):
        sys.exit("No prices for a well-known old option: this Alpaca plan has no option history.")
    say("The keys work and there is option history. Downloading stock prices.")
    stock = bars(STOCKS, sorted({s.replace("-", ".") for s in [*trades.symbol, "SPY"]}), first, last, **RAW)
    sessions = trading_days(stock)
    after = dict(zip(sessions, sessions[1:]))
    same = all(after.get(a) == b for a, b in zip(trades.entry_date, trades.late_entry_date))
    if not same or not {*trades.expiry, *trades.late_expiry} <= {*sessions}:
        sys.exit("The days in the list of trades are not the days on which SPY traded.")
    say(f"{len(trades)} trades, {len(stock)} stocks, {len(sessions)} sessions. Downloading option prices.")
    base = measure(trades.assign(entry=trades.entry_date), sessions, stock)
    say("Half way. The same again for the check 'bought one session later'.")
    late = measure(trades.assign(entry=trades.late_entry_date, expiry=trades.late_expiry), sessions, stock)
    R = json.loads(json.dumps(totals(base, late)), parse_float=lambda x: round(float(x), 4))
    text = json.dumps(R, indent=1)
    with open(out, "w") as f:
        f.write(text + "\n")
    print(f"{in_words(R)}\n\n```json\n{text}\n```")
    return base, late                                   # for the tests. Nothing per trade is printed or saved


def start():
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    try:
        main(*sys.argv[1:])
    except Exception as e:                              # its message could hold a price, so show only what and where
        lines = [f.lineno for f in traceback.extract_tb(e.__traceback__) if f.filename == __file__]
        sys.exit(f"The program made a mistake: {type(e).__name__} in lines {lines} of real_options.py.")


if __name__ == "__main__":
    start()
