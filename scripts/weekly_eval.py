"""Weekly eval — serverless scorecard + Claude-written verdict.

Runs Mondays in GitHub Actions (.github/workflows/weekly-eval.yml) after the
daily run has graded matured predictions. Reads the canonical
data/predictions.jsonl, computes the scorecard deterministically, asks Claude
for an honest narrative verdict, and writes evals/weekly-<date>.md +
evals/latest.md (committed back to main by the workflow).

Honesty rules are structural: the scorecard numbers are computed, never
generated; Claude only narrates them. NO DATA weeks say NO DATA. The script
always exits 0 — problems are reported inside the eval doc, not by failing
the workflow.

    python scripts/weekly_eval.py            # writes evals/weekly-YYYY-MM-DD.md
    python scripts/weekly_eval.py --no-llm   # scorecard only, skip the narrative
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
from datetime import date, datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
from atb.eval.grading import OVERDUE_DAYS, directional_return_pct  # noqa: E402

PRED = REPO / "data" / "predictions.jsonl"
SNAPS = REPO / "data" / "chain_snapshots.jsonl"
TRADES = REPO / "data" / "paper_trades.jsonl"
DIPS = REPO / "data" / "dip_trades.jsonl"
BONDS = REPO / "data" / "bond_trades.jsonl"
OUT_DIR = REPO / "evals"
MODEL = "claude-sonnet-4-6"
STALL_DAYS = 25     # longest normal gap between earnings waves since 2023 was 23 days
ENOUGH_TRADES = 30


def load_predictions() -> list[dict]:
    return _rows(PRED)


def _rows(path: Path) -> list[dict]:
    if not path.exists():
        return []
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return rows


def conviction_label(r: dict) -> str:
    """Robust across schemas: legacy string convictions, normalized rows with
    meta.conviction_label, and the new pipeline's numeric convictions."""
    meta = r.get("meta") or {}
    if isinstance(meta.get("conviction_label"), str):
        return meta["conviction_label"]
    c = r.get("conviction")
    if isinstance(c, str):
        return c
    if isinstance(c, (int, float)):
        return "high" if c >= 0.7 else "medium" if c >= 0.45 else "low"
    return "unknown"


def _component(r: dict) -> str:
    return (r.get("meta") or {}).get("component") or "legacy"


def minus_spy(graded: list[dict]) -> dict[int, float]:
    """{id(row): the call's return minus the same bet on SPY over the same days}. Nearly every call is
    "up", so the plain return mostly measures the market.

    Needs no price lookup: the daily job writes down every price it saw, SPY's too. If a stock's price on
    file is not the one its call used, the job ran twice that day and SPY's price is from the other run.
    Such a day is left out."""
    seen = {(s.get("date"), s.get("symbol")): s.get("spot") for s in _rows(SNAPS)}
    calls = [(r, ((r["date"], r["entry_ref"]), (r.get("graded_date"), r["exit_ref"])))
             for r in graded if r.get("entry_ref") and r.get("exit_ref")]
    ran_twice = {day for r, ends in calls for day, price in ends
                 if abs((seen.get((day, r.get("symbol"))) or price) / price - 1) > 0.01}
    out: dict[int, float] = {}
    for r, ends in calls:
        spy = [seen.get((day, "SPY")) for day, _ in ends if day not in ran_twice]
        if len(spy) == 2 and all(spy):
            out[id(r)] = (directional_return_pct(r["direction"], r["entry_ref"], r["exit_ref"])
                          - directional_return_pct(r["direction"], *spy))
    return out


def luck(gap: float, margin: float) -> str:
    """`margin` is two standard errors, as if every trade stood alone. Trades in one earnings season move
    together, so a model with no skill gets past it far more often than the textbook 1 time in 20."""
    if abs(gap) <= margin:
        return "luck alone could explain it."
    return (f"this is {'better' if gap > 0 else 'worse'} than SPY by more than luck usually explains. "
            "Trades in one earnings season move together, so wait until a second season says the same.")


def once_per_report(rows: list[dict]) -> list[dict]:
    """The first call for each earnings report. A stock is scored on every day of its window, and those
    calls are nearly the same bet, so counting them all makes the evidence look bigger than it is."""
    first: dict[str, date] = {}
    out = []
    for r in sorted(rows, key=lambda r: r["date"]):
        day = date.fromisoformat(r["date"])
        if r["symbol"] not in first or (day - first[r["symbol"]]).days > 10:    # reports are about 90 days apart
            first[r["symbol"]] = day
            out.append(r)
    return out


def scorecard(rows: list[dict]) -> dict:
    graded = [r for r in rows if r.get("status") == "graded"]
    open_ = [r for r in rows if r.get("status") == "open"]
    overdue = [r for r in open_ if r.get("date") and (date.today() - date.fromisoformat(r["date"])).days >= OVERDUE_DAYS]
    correct = [r for r in graded if r.get("correct")]
    rets = [r["return_pct"] for r in graded if isinstance(r.get("return_pct"), (int, float))]
    dates = sorted(r["date"] for r in rows if r.get("date"))

    by_conv: dict[str, dict] = {}
    for r in graded:
        b = by_conv.setdefault(conviction_label(r), {"graded": 0, "correct": 0})
        b["graded"] += 1
        b["correct"] += int(bool(r.get("correct")))

    # Per-component: "ml" / "llm" / "combined" (rows without a component tag are
    # the pre-pivot morning-watch era → "legacy"). This is what answers "which
    # layer adds edge" — the gate question for Aug 20.
    groups: dict[str, list[dict]] = {}
    for r in graded:
        groups.setdefault(_component(r), []).append(r)
    if "ml" in groups:
        from atb.paper import MIN_ML_PROBABILITY
        groups["ml, once per report"] = once_per_report(groups["ml"])
        for name, strong in (("ml, strong calls (may be bought)", True), ("ml, weak calls (never bought)", False)):
            if rows_ := [r for r in groups["ml"] if ((r.get("conviction") or 0) >= MIN_ML_PROBABILITY) == strong]:
                groups[name] = once_per_report(rows_)
    beyond = minus_spy(graded)

    def score(rows: list[dict]) -> dict:
        n_correct = sum(bool(r.get("correct")) for r in rows)
        rets = [r["return_pct"] for r in rows if isinstance(r.get("return_pct"), (int, float))]
        priced = [r for r in rows if r.get("entry_ref") and r.get("exit_ref")]
        gaps = [beyond[id(r)] for r in rows if id(r) in beyond]
        return {"graded": len(rows), "correct": n_correct, "hit_rate": round(n_correct / len(rows), 3),
                # What "always up" would have scored on the same rows. A 53% hit rate
                # means nothing until it beats this.
                "always_up_hit_rate": round(sum(r["exit_ref"] > r["entry_ref"] for r in priced) / len(priced), 3) if priced else None,
                "mean_return_pct": round(statistics.mean(rets), 2) if rets else None,
                "minus_spy_pct": round(statistics.mean(gaps), 2) if gaps else None,
                "minus_spy_margin": round(2 * statistics.stdev(gaps) / len(gaps) ** 0.5, 2) if len(gaps) > 1 else None,
                "minus_spy_rows": len(gaps)}
    by_component = {c: score(rows) for c, rows in groups.items()}

    newest = dates[-1] if dates else None
    days_stale = (date.today() - date.fromisoformat(newest)).days if newest else None
    return {
        "asof": date.today().isoformat(),
        "total": len(rows),
        "graded": len(graded),
        "open": len(open_),
        "open_overdue": len(overdue),
        "hit_rate": round(len(correct) / len(graded), 3) if graded else None,
        "mean_return_pct": round(sum(rets) / len(rets), 2) if rets else None,
        "by_conviction": by_conv,
        "by_component": by_component,
        "newest_entry": newest,
        "days_since_newest_entry": days_stale,
    }


def paper_section() -> str:
    """Real paper fills, spread included. The harsher and more honest half of the report."""
    from atb.paper import TradeLog, summarize
    trades = TradeLog(TRADES).load()
    if not trades:
        return "No paper trades yet." + not_bought(load_predictions(), trades)
    s = summarize(trades)
    if not s["closed"]:
        return (f"{s['open']} open (${s['open_pnl_usd']:+,.0f} if sold now), none closed yet. "
                f"{s['not_filled']} order(s) never filled." + not_bought(load_predictions(), trades))
    return (f"| Closed | Winners | Profit/loss | Return on money spent | Calls / puts | Open (if sold now) | Never filled | No result |\n"
            f"|---|---|---|---|---|---|---|---|\n"
            f"| {s['closed']} | {s['winners']} | ${s['pnl_usd']:+,.0f} | {s['return_on_cost_pct']:+.1f}% | "
            f"{s['calls']} / {s['puts']} | {s['open']} (${s['open_pnl_usd']:+,.0f}) | {s['not_filled']} | {s['no_result']} |\n\n"
            + (f"Fewer than {ENOUGH_TRADES} closed trades: too few to judge.\n" if s["closed"] < ENOUGH_TRADES else "")
            + in_shares(trades) + not_bought(load_predictions(), trades))


def not_bought(calls: list[dict], trades: list[dict]) -> str:
    """Strong calls of the last 30 days that never became a trade. Without this line, a season in which
    everything was refused looks like a quiet one. With the AI on, only calls it agrees with may trade."""
    from atb.paper import COOLDOWN_DAYS, MIN_ML_PROBABILITY, sessions_since
    if (os.environ.get("ATB_ANALYST") or "off") != "off":
        return ""
    today, day = date.today(), date.fromisoformat
    strong = [r for r in calls if _component(r) == "ml" and (r.get("conviction") or 0) >= MIN_ML_PROBABILITY
              and (today - day(r["date"])).days <= 30
              and sessions_since(day(r["date"]), today) > 1]                    # younger ones can still be bought
    bought = {r["symbol"] for r in strong for t in trades
              if t["symbol"] == r["symbol"] and t["status"] != "not_filled"
              and abs((day(r["date"]) - day(t["signal_date"])).days) < COOLDOWN_DAYS}       # the same report
    stocks = {r["symbol"] for r in strong}
    if not stocks:
        return ""
    missed = sorted(stocks - bought)
    return (f"\n\nStrong calls in the last 30 days: {len(stocks)} stocks, {len(bought)} bought."
            + (f" Not bought: {', '.join(missed)}. The hourly paper-trade logs say why." if missed else ""))


def in_shares(trades: list[dict]) -> str:
    """The closed trades again, as plain bets on the stock minus the same bet on SPY. That takes out the
    market, the spread and time decay, and leaves the call itself."""
    done = [t for t in trades if t["status"] == "closed" and t.get("pnl_usd") is not None]
    ends = ("spot_at_entry", "spot_at_exit", "spy_at_entry", "spy_at_exit")
    rows = [(t["pnl_pct"], directional_return_pct(t["direction"], t["spot_at_entry"], t["spot_at_exit"]),
             directional_return_pct(t["direction"], t["spy_at_entry"], t["spy_at_exit"]))
            for t in done if all(t.get(k) for k in ends)]
    left_out = f"{len(done) - len(rows)} closed trade(s) left out: a stock or SPY price is missing.\n" if len(rows) < len(done) else ""
    head = ("\n### The same trades in shares\n\n"
            "What the stock did in the direction of the call, minus the same bet on SPY over the same dates. "
            "Above zero, the calls beat the market.\n\n")
    if not rows:
        return head + left_out
    option, stock, spy = (statistics.mean(x) for x in zip(*rows))
    beyond = [st - sp for _, st, sp in rows]
    if len(rows) < ENOUGH_TRADES:
        note = f"Averages per trade. Fewer than {ENOUGH_TRADES} trades: too few to judge.\n"
    else:
        margin = 2 * statistics.stdev(beyond) / len(rows) ** 0.5
        note = f"Averages per trade, so \"Option\" can differ from \"Return on money spent\" above, where expensive options count more. Give or take at least {margin:.1f}%, so {luck(stock - spy, margin)}\n"
    return (head + "| Trades | Option | Stock | SPY | Stock minus SPY | Beat SPY |\n|---|---|---|---|---|---|\n"
            f"| {len(rows)} | {option:+.1f}% | {stock:+.1f}% | {spy:+.1f}% | {stock - spy:+.1f}% | {sum(b > 0 for b in beyond)} |\n\n"
            + note + left_out)


def fund_trades(path: Path) -> tuple[str, list[dict], str]:
    """A paper test on a fund: (its trades counted, those with our result and the rule's, how many closed ones lack one)"""
    from atb.paper import LIVE
    rows = _rows(path)
    closed = [r for r in rows if r["status"] == "closed"]
    done = [r for r in closed if r.get("result_pct") is not None and r.get("rule_pct") is not None]
    missed, unfilled, live = (sum(r["status"] in s for r in rows) for s in (["missed"], ["not_filled"], LIVE))
    left_out = f" {len(closed) - len(done)} closed trade(s) left out: a price is missing or not known yet." if len(done) < len(closed) else ""
    return f"{len(closed)} trades closed, {missed} missed, {unfilled} not filled, {live} open.", done, left_out


def dip_section() -> str:
    """The second paper test, on SPY shares (atb/dip.py), in one paragraph."""
    from atb.dip import USUAL_DAY_PCT
    from atb.paper import sessions_since
    (counts, done, left_out), day = fund_trades(DIPS), lambda when: date.fromisoformat(when[:10])
    out = f"\n\n### SPY dip test\n\n{counts}"
    if done:
        ours, at_opens, usual = (statistics.mean(x) for x in zip(*(
            (r["result_pct"], r["rule_pct"], USUAL_DAY_PCT * sessions_since(day(r["entry_at"]), day(r["exit_at"]))) for r in done)))
        out += (f" Average per trade: {ours:+.2f}% for us, {at_opens:+.2f}% for the rule at the official opens, "
                f"{usual:+.2f}% for a normal stretch of the same length.{left_out}")
    return out + (" An edge as small as the one since 2009 (0.24% per trade) needs about 180 trades, some 20 years, for an even "
                  "chance of a first hint (t = 2). Until then this shows whether the bot trades the rule correctly, and what starting late costs.")


def bond_section() -> str:
    """The third paper test, on TLT shares (atb/bonds.py), in one paragraph."""
    counts, done, left_out = fund_trades(BONDS)
    out = f"\n\n### TLT bond test\n\n{counts}"
    if done:
        ours, official = (statistics.mean(r[k] for r in done) for k in ("result_pct", "rule_pct"))
        out += f" Average per trade: {ours:+.2f}% for us, {official:+.2f}% for the rule at the official prices.{left_out}"
    return out + (" This is a small, already published pattern, worth $250 to $380 a year at this size, and paper "
                  "trading would need 8 to 18 years for an even chance of a first hint (t = 2).")


def stall_warning(card: dict) -> str:
    """Computed, not narrated: the LLM that writes the verdict is itself a thing that dies."""
    d = card.get("days_since_newest_entry")
    if d is None or d <= STALL_DAYS:
        return ""
    return (f"> **PIPELINE STALLED: no new prediction for {d} days** (newest {card['newest_entry']}). "
            "Every number below is frozen, not current. Open the latest daily-run on GitHub. Red: read its error. "
            "Green: the job works, and probably no company on the list has reported lately. That is normal only "
            "between earnings seasons.\n\n")


def narrative(card: dict) -> str:
    if (os.environ.get("ATB_ANALYST") or "off") == "off":
        return ("_(AI summary is off. Every number below is computed and needs no AI.)_\n\n"
                "**Is the model any good? One season cannot tell.** Seeing a useful gain of 1% per call takes 200 to 250 strong "
                "calls, about five seasons. Watch \"Minus SPY\" in the line \"ml, strong calls\". The paper profit does not answer "
                "it: nearly every call is \"up\", so it mostly shows the market.\n\n"
                "For comparison, 27 past seasons (about 1,190 strong calls, 2020 to 2026): the same model beat SPY by 0.2% per "
                "call, give or take 0.3%, in shares and before the cost of options. Some of those are years it learned from, so its gain may well be zero.")
    try:
        import anthropic
    except ImportError:
        return "_(narrative skipped: anthropic SDK not installed)_"
    if not os.environ.get("ANTHROPIC_API_KEY"):
        return "_(narrative skipped: ANTHROPIC_API_KEY not set)_"
    prompt = (
        "You are writing the weekly eval verdict for an options paper-trading "
        "research bot (PEAD strategy, two-signal ML+LLM gate, Alpaca paper). "
        "The Aug 20 2026 live-capital decision depends on honest weekly reads.\n\n"
        f"Computed scorecard (source of truth — do not alter or invent numbers):\n"
        f"{json.dumps(card, indent=2)}\n\n"
        "Write <=150 words: one-line VERDICT (e.g. 'NO DATA', 'ACCUMULATING', "
        "'EDGE-POSITIVE', 'EDGE-NEGATIVE'), then 2-4 sentences of honest read, "
        "then at most 3 concrete action items. If graded count is small, say the "
        "sample is too thin for conclusions — never dress up thin data. If "
        "days_since_newest_entry > 4, flag the pipeline as possibly stalled."
    )
    try:
        client = anthropic.Anthropic()
        msg = client.messages.create(model=MODEL, max_tokens=400,
                                     messages=[{"role": "user", "content": prompt}])
        return "".join(getattr(b, "text", "") for b in msg.content).strip()
    except Exception as e:  # eval must not fail on LLM hiccups
        return f"_(narrative skipped: {type(e).__name__}: {str(e)[:120]})_"


def render(card: dict, verdict: str) -> str:
    conv_rows = "\n".join(
        f"| {c} | {b['graded']} | {b['correct']} | "
        f"{(b['correct'] / b['graded']):.0%} |"
        for c, b in sorted(card["by_conviction"].items())
    ) or "| — | 0 | 0 | — |"
    comp_rows = "\n".join(
        f"| {c} | {b['graded']} | {b['hit_rate']:.1%} | "
        f"{(f'{b['always_up_hit_rate']:.1%}' if b['always_up_hit_rate'] is not None else '—')} | "
        f"{(f'{b['mean_return_pct']:+.2f}%' if b['mean_return_pct'] is not None else '—')} | "
        f"{(f'{b['minus_spy_pct']:+.2f}% ({b['minus_spy_rows']})' if b['minus_spy_rows'] else '—')} |"
        for c, b in sorted(card["by_component"].items())
    ) or "| — | 0 | — | — | — | — |"
    hit = f"{card['hit_rate']:.1%}" if card["hit_rate"] is not None else "—"
    mean = f"{card['mean_return_pct']:+.2f}%" if card["mean_return_pct"] is not None else "—"
    once = card["by_component"].get("ml, once per report") or {}
    margin = (f"\nThe line \"ml, once per report\" is {once['minus_spy_pct']:+.2f}% against SPY, give or take at least {once['minus_spy_margin']:.2f}%, "
              f"so {luck(once['minus_spy_pct'], once['minus_spy_margin'])}"
              if once.get("minus_spy_rows", 0) >= ENOUGH_TRADES else "")
    return f"""# Weekly eval — {card['asof']}

Generated by `scripts/weekly_eval.py` in GitHub Actions ({datetime.now(timezone.utc).isoformat(timespec='seconds')}).
Scorecard is computed from `data/predictions.jsonl`; the narrative only interprets it.

## Verdict

{stall_warning(card)}{verdict}

## Scorecard

| Metric | Value |
|---|---|
| Total predictions | {card['total']} |
| Graded | {card['graded']} |
| Open | {card['open']}{f' ({n} overdue: no closing price at Yahoo, or a stock split)' if (n := card['open_overdue']) else ''} |
| Hit rate | {hit} |
| Mean return (graded) | {mean} |
| Newest entry | {card['newest_entry'] or '—'} |
| Days since newest entry | {card['days_since_newest_entry'] if card['days_since_newest_entry'] is not None else '—'} |

### By conviction

| Conviction | Graded | Correct | Hit rate |
|---|---|---|---|
{conv_rows}

### By component (ml = signal alone, llm = analyst alone, combined = the gate; legacy = pre-pivot era)

| Component | Graded | Hit rate | Always-up on same rows | Mean return | Minus SPY (rows) |
|---|---|---|---|---|---|
{comp_rows}

Minus SPY: the return in the direction of the call, less the same bet on SPY over the same days (for a down call, a
bet that SPY falls). Above zero beats the market. It covers fewer rows than Mean return, because some days have no
usable SPY price on file, so do not compare those two columns. A stock is scored on several days after one report,
which is nearly the same bet, so judge the model on "once per report" and "strong calls".{margin}

## Paper trades

{paper_section()}{dip_section()}{bond_section()}
"""


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-llm", action="store_true", help="skip the Claude narrative")
    args = ap.parse_args()

    rows = load_predictions()
    card = scorecard(rows)
    if not rows:
        verdict = ("**NO DATA** — data/predictions.jsonl is missing or empty. The daily "
                   "pipeline has not logged any predictions yet; check the daily-run "
                   "workflow history.")
    elif args.no_llm:
        verdict = "_(scorecard-only run)_"
    else:
        verdict = narrative(card)

    doc = render(card, verdict)
    OUT_DIR.mkdir(exist_ok=True)
    (OUT_DIR / f"weekly-{card['asof']}.md").write_text(doc, encoding="utf-8")
    (OUT_DIR / "latest.md").write_text(doc, encoding="utf-8")
    print(doc)
    sys.exit(0)


if __name__ == "__main__":
    main()
