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
from atb.eval.grading import directional_return_pct  # noqa: E402

PRED = REPO / "data" / "predictions.jsonl"
SNAPS = REPO / "data" / "chain_snapshots.jsonl"
TRADES = REPO / "data" / "paper_trades.jsonl"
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


def minus_spy(graded: list[dict]) -> dict[str, list[float]]:
    """Per component, each call's return minus the same bet on SPY over the same days. Nearly every call
    is "up", so the plain return mostly measures the market.

    Needs no price lookup: the daily job writes down every price it saw, SPY's too. If a stock's price on
    file is not the one its call used, the job ran twice that day and SPY's price is from the other run.
    Such a day is left out."""
    seen = {(s.get("date"), s.get("symbol")): s.get("spot") for s in _rows(SNAPS)}
    calls = [(r, ((r["date"], r["entry_ref"]), (r.get("graded_date"), r["exit_ref"])))
             for r in graded if r.get("entry_ref") and r.get("exit_ref")]
    ran_twice = {day for r, ends in calls for day, price in ends
                 if abs((seen.get((day, r.get("symbol"))) or price) / price - 1) > 0.01}
    out: dict[str, list[float]] = {}
    for r, ends in calls:
        spy = [seen.get((day, "SPY")) for day, _ in ends if day not in ran_twice]
        if len(spy) == 2 and all(spy):
            out.setdefault(_component(r), []).append(
                directional_return_pct(r["direction"], r["entry_ref"], r["exit_ref"])
                - directional_return_pct(r["direction"], *spy))
    return out


def scorecard(rows: list[dict]) -> dict:
    graded = [r for r in rows if r.get("status") == "graded"]
    open_ = [r for r in rows if r.get("status") == "open"]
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
    by_comp: dict[str, dict] = {}
    for r in graded:
        b = by_comp.setdefault(_component(r), {"graded": 0, "correct": 0, "rets": [], "rose": 0, "priced": 0})
        b["graded"] += 1
        b["correct"] += int(bool(r.get("correct")))
        if isinstance(r.get("return_pct"), (int, float)):
            b["rets"].append(r["return_pct"])
        if r.get("entry_ref") and r.get("exit_ref"):
            b["priced"] += 1
            b["rose"] += int(r["exit_ref"] > r["entry_ref"])
    beyond = minus_spy(graded)
    by_component = {
        c: {"graded": b["graded"], "correct": b["correct"],
            "hit_rate": round(b["correct"] / b["graded"], 3),
            # What "always up" would have scored on the same rows. A 53% hit rate
            # means nothing until it beats this.
            "always_up_hit_rate": round(b["rose"] / b["priced"], 3) if b["priced"] else None,
            "mean_return_pct": round(sum(b["rets"]) / len(b["rets"]), 2) if b["rets"] else None,
            "minus_spy_pct": round(statistics.mean(beyond[c]), 2) if c in beyond else None,
            "minus_spy_rows": len(beyond.get(c, []))}
        for c, b in by_comp.items()
    }

    newest = dates[-1] if dates else None
    days_stale = (date.today() - date.fromisoformat(newest)).days if newest else None
    return {
        "asof": date.today().isoformat(),
        "total": len(rows),
        "graded": len(graded),
        "open": len(open_),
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
        return "No paper trades yet."
    s = summarize(trades)
    if not s["closed"]:
        return (f"{s['open']} open (${s['open_pnl_usd']:+,.0f} if sold now), none closed yet. "
                f"{s['not_filled']} order(s) never filled.")
    return (f"| Closed | Winners | Profit/loss | Return on money spent | Calls / puts | Open (if sold now) | Never filled | No result |\n"
            f"|---|---|---|---|---|---|---|---|\n"
            f"| {s['closed']} | {s['winners']} | ${s['pnl_usd']:+,.0f} | {s['return_on_cost_pct']:+.1f}% | "
            f"{s['calls']} / {s['puts']} | {s['open']} (${s['open_pnl_usd']:+,.0f}) | {s['not_filled']} | {s['no_result']} |\n\n"
            + (f"Fewer than {ENOUGH_TRADES} closed trades: too few to judge.\n" if s["closed"] < ENOUGH_TRADES else "")
            + in_shares(trades))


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
        # Two standard errors. "At least", because trades in one earnings season move together.
        margin = 2 * statistics.stdev(beyond) / len(rows) ** 0.5
        note = (f"Averages per trade. Give or take at least {margin:.1f}%, so "
                + ("luck alone could explain it.\n" if abs(stock - spy) <= margin else
                   f"this is {'better' if stock > spy else 'worse'} than SPY by more than luck usually explains.\n"))
    return (head + "| Trades | Option | Stock | SPY | Stock minus SPY | Beat SPY |\n|---|---|---|---|---|---|\n"
            f"| {len(rows)} | {option:+.1f}% | {stock:+.1f}% | {spy:+.1f}% | {stock - spy:+.1f}% | {sum(b > 0 for b in beyond)} |\n\n"
            + note + left_out)


def stall_warning(card: dict) -> str:
    """Computed, not narrated: the LLM that writes the verdict is itself a thing that dies."""
    d = card.get("days_since_newest_entry")
    if d is None or d <= STALL_DAYS:
        return ""
    return (f"> **PIPELINE STALLED: no new prediction for {d} days** (newest {card['newest_entry']}). "
            "Every number below is frozen, not current. Check the latest daily-run log for "
            "`LLM analyst down` or provider errors.\n\n")


def narrative(card: dict) -> str:
    if (os.environ.get("ATB_ANALYST") or "off") == "off":
        return "_(AI summary is off. Every number below is computed and needs no AI.)_"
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
| Open | {card['open']} |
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

Minus SPY: the return in the direction of the call, less the same bet on SPY over the same days. Above zero beats
the market. It covers fewer rows than Mean return, because some days have no usable SPY price on file. The same stock
on neighbouring days is nearly the same bet, so the evidence is thinner than the row count suggests.

## Paper trades

{paper_section()}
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
