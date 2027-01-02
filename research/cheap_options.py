"""Should the bot buy only cheap options? A test on real option prices (batch 10, step 2).

An option is cheap here when the market expects less movement (implied volatility) than the stock has shown over
the past year (realised volatility). The rules were written down before any of these prices was seen:
research/PROTOCOL-batch10.md in the repo evals-project. The list of stocks and weeks comes from batch10_weeks.py
in the same folder.
  W1  Each week, buy call and put of every stock and hedge the stock's moves. Does the cheap third do better?
  W2  Do these pairs lose more over the weekend of the monthly expiry than over the weekends around it?
      A pair counts here when it traded 10 times on S, on that Thursday and on that Monday: the days W2 uses. The
      same with 10 trades on E and X as well is shown for information.

It can only read. Every request goes through get() in real_options.py, which can only GET from Alpaca's market-data
address, so no order can be placed. It shows totals, never a price: this repo is public, and Alpaca's prices may
not be republished.

Run: ALPACA_API_KEY=... ALPACA_SECRET_KEY=... python research/cheap_options.py weeks.csv.gz totals.json
About 1,200 calls at 150 a minute: count on 10 to 20 minutes.
"""
import json
import math
import sys
import traceback
from datetime import date, timedelta

import pandas as pd

import real_options as ro

NEAR, TRADES = 0.03, 10                         # largest distance of strike and forward, least trades of a day
WEEK, WEEK72 = 60, 15                           # least observations in a week: all stocks, the bot's stocks
AROUND = 15                                     # days around the third Friday in which the other weekends begin
ENOUGH_WEEKS, ENOUGH_MONTHS = 50, 12             # with fewer, W1 or W2 has no answer
CHECK_WEEKS = 30                                # a check of W1 with fewer weeks counts as failed
CRASHES = (("2024-08-01", "2024-08-09"), ("2025-04-02", "2025-04-11"))
NO_STRIKE, TOO_FAR, TOO_QUIET = "no strike with enough trades", "forward price too far off", "too few trades later"


# ---- one pair: a call and a put at the same strike ----

def strikes_near(price):
    """The strikes to ask for, at most 3% away, nearest first. The sort keeps the lower strike first in a tie."""
    step = .5 if price < 25 else 1 if price < 100 else 2.5 if price < 200 else 5
    low, high = math.ceil(price * (1 - NEAR) / step - 1e-9), math.floor(price * (1 + NEAR) / step + 1e-9)
    return sorted((n * step for n in range(low, high + 1)), key=lambda k: abs(k - price))


def names(symbol, expiry, strike):
    return [ro.contract(symbol, expiry, side, strike) for side in ("call", "put")]


def pair(path, both, day):
    """Price of the call and of the put on that day. None unless each traded at least 10 times."""
    found = [path.get(c, {}).get(day) for c in both]
    return tuple(b["vw"] for b in found) if all(b and b["n"] >= TRADES for b in found) else None


def worth(forward, strike, iv, years, rate):
    """Black-Scholes price of call plus put."""
    sd = iv * math.sqrt(years)
    d = math.log(forward / strike) / sd + sd / 2
    # 2 N(x) - 1 = erf(x / root of 2)
    return math.exp(-rate * years) * (forward * math.erf(d / 2 ** .5) - strike * math.erf((d - sd) / 2 ** .5))


def implied(call, put, strike, price, years, rate):
    """The volatility at which Black-Scholes gives this price for call plus put. None when the forward price, which
    is what call minus put says, is more than 3% from the stock's price."""
    forward = strike + (call - put) * math.exp(rate * years)
    if abs(forward / price - 1) > NEAR:
        return None
    low, high = 1e-4, 10.
    for _ in range(50):
        iv = (low + high) / 2
        low, high = (iv, high) if worth(forward, strike, iv, years, rate) < call + put else (low, iv)
    return iv


def delta(price, strike, years, iv, rate):
    """Shares that move like the pair."""
    sd = iv * math.sqrt(years)
    return math.erf((math.log(price / strike) + (rate + iv * iv / 2) * years) / sd / 2 ** .5)


def own(t, days, path, stock, fill=False):
    """Own the pair of row t from the first to the last of `days` and hedge once a day. Returns (result, "") or
    (None, why not). The result is the profit of options and shares, divided by the price of the pair.
    fill: when the pair hardly traded on the last day, take its Black-Scholes price at the volatility of the first."""
    first, last = days[0], days[-1]
    if any(t["signal"] < d <= last for d in t["splits"].split()):
        return None, "split"
    if any(first < d <= last for d in t["exdivs"].split()):
        return None, "ex-dividend day"
    if not all(d in stock for d in days):
        return None, "no stock price"
    if t["reason"]:
        return None, t["reason"]
    start, end = (pair(path, t["pair"], d) for d in (first, last))
    if fill and start and not end:                      # not the volatility of S: its errors are in the signal too
        then, left = (ro.days_between(d, t["expiry"]) / 365 for d in (first, last))
        iv = implied(*start, t["strike"], stock[first]["vw"], then, t["rate"])
        end = iv and [worth(stock[last]["vw"] * math.exp(t["rate"] * left), t["strike"], iv, left, t["rate"])]
    if not (start and end):
        return None, TOO_QUIET
    shares = 0.
    for a, b in zip(days, days[1:]):
        held = delta(stock[a]["vw"], t["strike"], ro.days_between(a, t["expiry"]) / 365, t["iv"], t["rate"])
        shares -= held * (stock[b]["vw"] - stock[a]["vw"])
    return (sum(end) - sum(start) + shares) / sum(start), ""


def weekend(entry, sessions):
    """The Friday of the week of the entry, and the sessions from that Thursday to the next Monday (Tuesday after a
    holiday). No sessions when the market was closed on Thursday: then there is no Thursday price."""
    day = date.fromisoformat(entry)
    friday = day + timedelta(4 - day.weekday())
    thursday, monday = (str(friday + timedelta(n)) for n in (-1, 3))
    monday = next((d for d in sessions if d >= monday), None)
    ok = thursday in sessions and monday
    return str(friday), sessions[sessions.index(thursday):sessions.index(monday) + 1] if ok else []


def observe(t, path, stock, sessions):
    """Adds strike, implied volatility and results to row t. `reason` says why it is left out."""
    both = lambda strike: names(t["symbol"], t["expiry"], strike)
    span = lambda a, b: sessions[sessions.index(a):sessions.index(b) + 1]
    bar = stock.get(t["signal"])
    near = strikes_near(bar["vw"]) if bar else []
    k, second = ([k for k in near if pair(path, both(k), t["signal"])] + [None, None])[:2]
    t["strike"], t["pair"] = k, both(k) if k else None
    # Not in the protocol: the volatility of S read from the next strike that traded enough, for W1_with_... in totals().
    for name, strike, day in (("iv", k, t["signal"]), ("iv_before", k, t["before"]), ("iv_other", second, t["signal"])):
        prices = pair(path, both(strike), day) if strike else None
        t[name] = implied(*prices, strike, stock[day]["vw"], ro.days_between(day, t["expiry"]) / 365, t["rate"]) \
            if prices and day in stock else None
    t["reason"] = "no stock price" if not bar else NO_STRIKE if not k else "" if t["iv"] else TOO_FAR
    t["friday"], days = weekend(t["entry"], sessions)
    t["over_weekend"], t["weekend_reason"] = own(t, days, path, stock) if days else (None, "market closed on Thursday")
    t["filled"] = own(t, span(t["entry"], t["exit"]), path, stock, fill=True)[0]
    t["late"], t["late_reason"] = own(t, span(t["late_entry"], t["late_exit"]), path, stock)
    t["result"], t["reason"] = own(t, span(t["entry"], t["exit"]), path, stock)     # last, because it changes `reason`
    t["other_company"] = bool(bar) and abs(bar["c"] / bar["o"] - 1 - t["day_move"]) > .01


def measure(weeks, sessions, stock):
    """Downloads the option prices, one expiry at a time, and measures every row."""
    rows = weeks.to_dict("records")
    for expiry, group in ro.by(rows, "expiry"):
        wanted = set()
        for t in group:
            bar = stock.get(t["symbol"].replace("-", "."), {}).get(t["signal"])
            wanted.update(c for k in (strikes_near(bar["vw"]) if bar else []) for c in names(t["symbol"], expiry, k))
        path = ro.bars(ro.OPTIONS, sorted(wanted), min(t["before"] for t in group), max(t["late_exit"] for t in group))
        # A month with far fewer than the others = Alpaca sent replies without prices, and the answer is not complete.
        ro.say(f"  {len(path)} of {len(wanted)} options that end on {expiry} traded")
        for t in group:
            observe(t, path, stock.get(t["symbol"].replace("-", "."), {}), sessions)
    return pd.DataFrame(rows).astype(dict.fromkeys(["iv", "iv_before", "iv_other", "result", "filled", "late", "over_weekend"], float))


# ---- totals ----

def line(v):
    """Average in %, with its plain t. v has one number a week or a month."""
    error = v.sem()                                     # "not a number" with fewer than 2, and then t is too
    return {"mean_pct": 100 * v.mean(), "t": v.mean() / error if error > 0 else math.nan, "number": len(v)}


def cheapness(rows, iv="iv"):
    return (rows.rv / rows[iv]).map(math.log, na_action="ignore")


def spread(signal, result, week, parts=3, least=WEEK):
    """Each week the average result of the cheapest third minus that of the dearest third. {week: number}"""
    x = pd.DataFrame({"signal": signal, "result": result, "week": week}).dropna()
    out = {}
    for w, g in x.groupby("week"):
        if len(g) >= least:
            r, n = g.sort_values("signal", kind="stable").result, len(g) // parts
            out[w] = r.iloc[-n:].mean() - r.iloc[:n].mean()
    return pd.Series(out, dtype=float)


def week_before(signal, rows):
    """The signal that the same stock had one week earlier. The entry of a week is the exit of the week before."""
    earlier = dict(zip(zip(rows.symbol, rows.exit), signal))
    return pd.Series([earlier.get(x) for x in zip(rows.symbol, rows.entry)], rows.index, dtype=float)


def against_itself(signal, rows):
    """The signal minus the average of the stock's own earlier weeks, when there are at least 8 of them."""
    past = signal[rows.entry.sort_values(kind="stable").index].groupby(rows.symbol)
    return signal - past.transform(lambda v: v.expanding(8).mean().ffill().shift())


def average(v, week, least=WEEK):
    """Average per week, for weeks with enough observations."""
    g = v.groupby(week).agg(["mean", "count"])
    return g["mean"][g["count"] >= least]


def expiry_weekends(v, friday):
    """For each third Friday the average over its weekend, minus that over the other weekends around it."""
    v, out = v.dropna(), []
    for f in sorted(set(friday)):
        away = friday.loc[v.index].map(lambda d: ro.days_between(f, d)).astype(int)
        this, others = v[away == 0], v[(away != 0) & (away.abs() <= AROUND)]
        if 15 <= int(f[-2:]) <= 21 and min(len(this), len(others)) >= WEEK:
            out.append({"month": f[:7], "expiry": this.mean(), "others": others.mean()})
    return pd.DataFrame(out, columns=["month", "expiry", "others"]).set_index("month")


def totals(rows):
    """Everything the protocol asks for."""
    spy, all_ = rows[rows.symbol == "SPY"], rows[rows.symbol != "SPY"]
    used, mine = all_[all_.reason == ""], all_.bot72 == 1
    signal = cheapness(all_)
    w = spread(signal, all_.result, all_.entry)
    exits = dict(zip(rows.entry, rows.exit))
    calm = [not any(e <= b and exits[e] >= a for a, b in CRASHES) for e in w.index]
    half = len(w) // 2
    w1 = {"all": line(w), "first_half": line(w.iloc[:half]), "second_half": line(w.iloc[half:]),
          "without_the_3_best_weeks": line(w.sort_values().iloc[:-3]), "without_the_crash_weeks": line(w[calm]),
          "one_session_later": line(spread(signal, all_.late, all_.entry)),
          "bot72_halves": line(spread(signal[mine], all_.result[mine], all_.entry[mine], 2, WEEK72))}

    def holds(name, t=None):
        """Is the average above zero, or its t at least this much? None when there are too few weeks to work it out."""
        x = w1[name]["t" if t else "mean_pct"]
        return None if math.isnan(x) else bool(x >= t if t else x > 0)

    passed = {"t is at least 3.0": holds("all", 3), "above zero in the first half of the weeks": holds("first_half"),
              "above zero in the second half of the weeks": holds("second_half"),
              "t is at least 2 without the three best weeks": holds("without_the_3_best_weeks", 2),
              "above zero without the two crashes": holds("without_the_crash_weeks"),
              "above zero when bought and sold one session later": holds("one_session_later"),
              "above zero within the bot's 72 stocks": holds("bot72_halves")}
    m = expiry_weekends(all_.over_weekend, all_.friday)
    both = expiry_weekends(all_.over_weekend.where(all_.reason == ""), all_.friday)         # also 10 trades on E and X
    w2 = {"all": line(m.expiry - m.others), "expiry_weekends": line(m.expiry), "other_weekends": line(m.others)}
    # Written down after building and before the download: a W1 that passes changes the bot only when these three hold
    # too. Each is W1 without one false explanation: pairs that stop trading after a big move, a wrong price of one
    # option on S, and price errors that are gone after some days.
    others = {"with a model price when the exit was quiet": line(spread(signal, all_.filled, all_.entry)),
              "with the implied volatility of another strike": line(spread(cheapness(all_, "iv_other"), all_.result, all_.entry)),
              "with the cheapness of the week before": line(spread(week_before(signal, all_), all_.result, all_.entry))}
    for v in others.values():
        v["holds"] = bool(v["number"] >= CHECK_WEEKS and v["mean_pct"] >= w1["all"]["mean_pct"] / 2)
    left_out = lambda x, name: x[name][x[name] != ""].value_counts().to_dict()
    return {
        "observations": {
            "listed": len(all_), "used": len(used), "left_out": left_out(all_, "reason"),
            "used_one_session_later": int(all_.late.count()), "left_out_one_session_later": left_out(all_, "late_reason"),
            "used_over_weekends": int(all_.over_weekend.count()), "left_out_over_weekends": left_out(all_, "weekend_reason"),
            "used_bot72": int((used.bot72 == 1).sum()), "left_out_bot72": left_out(all_[mine], "reason"),
            "weeks_listed": all_.entry.nunique(), "median_in_a_used_week": used.entry[used.entry.isin(w.index)].value_counts().median(),
            # Not in the protocol, and it changes nothing. Many of these = Alpaca gave another company's prices.
            "stock_moved_differently_in_our_panel": int(all_.other_company.sum())},
        "W1": {**w1, "conditions": passed, "enough_weeks": len(w) >= ENOUGH_WEEKS,
               "passes": len(w) >= ENOUGH_WEEKS and all(passed.values())},
        "W1_checks": {**others, "all_hold": all(v["holds"] for v in others.values())},
        "W2": {**w2, "enough_months": len(m) >= ENOUGH_MONTHS,
               "passes": len(m) >= ENOUGH_MONTHS and bool(w2["all"]["t"] <= -2.8)},
        "for_information": {
            "average_result": line(average(used.result, used.entry)), "average_result_SPY": line(spy.result.dropna()),
            "W1_per_year": {y: line(v) for y, v in w.groupby(w.index.astype(str).str[:4])},
            "W1_with_implied_volatility_of_the_session_before": line(spread(cheapness(all_, "iv_before"), all_.result, all_.entry)),
            "implied_minus_realised_volatility": line(average(used.iv - used.rv, used.entry)),
            "implied_minus_realised_volatility_SPY": line((spy.iv - spy.rv)[spy.reason == ""]),
            # From here on not in the protocol, and it changes nothing.
            # The true difference that would pass the t 8 times out of 10, with this many weeks and this much noise.
            "W1_could_see_pct": 100 * (3 + .84) * w.sem(), "W2_could_see_pct": 100 * (2.8 + .84) * (m.expiry - m.others).sem(),
            # Near zero when W1 is about a kind of stock that always has dear options, and not about the moment.
            "W1_with_cheapness_against_the_stocks_own_past": line(spread(against_itself(signal, all_), all_.result, all_.entry)),
            "W2_months_below_zero": int((m.expiry < m.others).sum()),
            "W2_when_E_and_X_must_be_busy_too": line(both.expiry - both.others),
            # After a big move the old strike trades less, so the rule "10 trades on X" drops more winners than losers, and
            # the averages come out too low. Here those sales get a model price instead.
            "average_result_with_a_model_price_when_the_exit_was_quiet": line(average(all_.filled, all_.entry)),
            "observations_with_a_model_price_when_the_exit_was_quiet": int(all_.filled.count())}}


def in_words(R):
    """The result in a few plain sentences, for the page of the run."""
    n, w1, w2, info = R["observations"], R["W1"], R["W2"], R["for_information"]
    checks = {name: v for name, v in R["W1_checks"].items() if name != "all_hold"}
    pct = lambda v: "no number" if math.isnan(v["mean_pct"]) else f"{v['mean_pct']:+.2f}%"
    verdict = lambda w, enough: "PASSES" if w["passes"] else "does not pass" if w[enough] else "NO ANSWER, too little data"
    yes = {True: "yes", False: "NO", None: "cannot be worked out, too few weeks"}
    tests = (("W1", w1, w1["enough_weeks"]), ("W2", w2, w2["enough_months"]))
    thin = [name for name, w, enough in tests if not enough]
    failed = [name for name, w, enough in tests if enough and not w["passes"]]
    return "\n".join([
        f"## W1, buy only cheap options: {verdict(w1, 'enough_weeks')}", "",
        *([f"The cheapest third of the options earned {pct(w1['all'])} of their price a week more than the dearest third, before "
           f"costs (t {w1['all']['t']:.2f}, {w1['all']['number']} of {n['weeks_listed']} weeks). It passes when every line here says "
           "yes:", "", *(f"- {name}: {yes[c]}" for name, c in w1["conditions"].items()), "",
           f"With this many weeks and this much noise, the test finds a true difference of {info['W1_could_see_pct']:.1f}% a week "
           "8 times out of 10. The plan was 1.6%.", "",
           f"Three checks for missing or wrong prices. Each must be at least half of W1, over at least {CHECK_WEEKS} weeks. If "
           "one is not, a pass does not change the bot:", "",
           *(f"- W1 {name}: {pct(v)}, {v['number']} weeks" + (f": {yes[v['holds']]}" if w1["passes"] else "") for name, v in checks.items())]
          if w1["enough_weeks"] else
          [f"Only {w1['all']['number']} of {n['weeks_listed']} weeks have at least {WEEK} observations. It needs {ENOUGH_WEEKS}."]), "",
        f"## W2, no purchase before the weekend of the monthly expiry: {verdict(w2, 'enough_months')}", "",
        f"Over that weekend options earned {pct(w2['all'])} of their price compared with the weekends around it "
        f"(t {w2['all']['t']:.2f}, {w2['all']['number']} months). It passes when t is at most -2.8. With this many months the test finds a true difference of "
        f"{info['W2_could_see_pct']:.1f}% 8 times out of 10." if w2["enough_months"] else
        f"Only {w2['all']['number']} months have at least {WEEK} observations on each side. It needs {ENOUGH_MONTHS}.", "",
        "## What follows", "",
        *(["- A proposal for the bot, paper only: buy a call only when it is in the cheaper half of the stocks it could "
           "buy, and write down what it skipped."] if w1["passes"] and R["W1_checks"]["all_hold"] else []),
        *(["- W1 passes, but missing or wrong prices could be the reason (see the three checks). The bot buys as before. It may "
           "only write down how cheap each option is, with bid and ask."] if w1["passes"] and not R["W1_checks"]["all_hold"] else []),
        *(["- A rule for the bot: no purchase on the Thursday or Friday of the monthly expiry, wait until the Monday "
           "after."] if w2["passes"] else []),
        *(["- Nothing changes, and these two questions are not asked again of this data."]
          if len(failed) == 2 else []),
        *([f"- {failed[0]}: nothing changes, and it is not asked again of this data."] if thin and failed else []),
        *([f"- {' and '.join(thin)}: nothing changes, because there is no answer. It may be asked again with the same rules when "
           "there are more months of prices."] if thin else []), "",
        *([f"All options together: {pct(info['average_result'])} of their price a week "
           f"(t {info['average_result']['t']:.2f}). Implied volatility minus realised volatility: "
           f"{info['implied_minus_realised_volatility']['mean_pct']:+.1f} points.", ""] if info["average_result"]["number"] else []),
        f"Observations used: {n['used']} of {n['listed']}. Left out: "
        + (", ".join(f"{v} ({k})" for k, v in n["left_out"].items()) or "none") + "."])


def read(weeks_file):
    """The list. An empty cell means "not a number" in the two number columns only: a stock can be called NA."""
    return pd.read_csv(weeks_file, keep_default_na=False, na_values={"day_move": [""], "rv_before": [""]})


def check_days(t, sessions):
    """Stops if the days in the list are not the days on which the market was open."""
    after = dict(zip(sessions, sessions[1:]))
    steps = (("before", "signal"), ("signal", "entry"), ("entry", "late_entry"), ("exit", "late_exit"))
    if not all(after.get(a) == b for x, y in steps for a, b in zip(t[x], t[y])) or not {*t.expiry, *t.exit} <= {*sessions}:
        sys.exit("The days in the list are not the days on which SPY traded.")


def main(weeks_file, out):
    weeks = read(weeks_file)
    if not ro.bars(ro.OPTIONS, [ro.PROBE], "2024-03-04", "2024-03-08").get(ro.PROBE):
        sys.exit("No prices for a well-known old option: this Alpaca plan has no option history.")
    ro.say("The keys work and there is option history. Downloading stock prices.")
    stock = ro.bars(ro.STOCKS, sorted({s.replace("-", ".") for s in [*weeks.symbol, "SPY"]}), weeks.before.min(), weeks.expiry.max(), **ro.RAW)
    sessions = ro.trading_days(stock)
    check_days(weeks, sessions)
    ro.say(f"{len(weeks)} rows, {len(stock)} stocks, {len(sessions)} sessions. Downloading option prices.")
    rows = measure(weeks, sessions, stock)
    R = json.loads(json.dumps(totals(rows)), parse_float=lambda x: round(float(x), 4))
    text = json.dumps(R, indent=1)
    with open(out, "w") as f:
        f.write(text + "\n")
    print(f"{in_words(R)}\n\n```json\n{text}\n```")
    return rows                                         # for the tests. Nothing per row is printed or saved


def start():
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    try:
        main(*sys.argv[1:])
    except Exception as e:                              # its message could hold a price, so show only what and where
        lines = [f"{f.name} {f.lineno}" for f in traceback.extract_tb(e.__traceback__) if f.filename in (__file__, ro.__file__)]
        sys.exit(f"The program made a mistake: {type(e).__name__} in {lines}.")


if __name__ == "__main__":
    start()
