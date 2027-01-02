"""Write down what analysts expect before each earnings report, and when the report is due.

Finnhub only shows today's forecast and overwrites it, so this cannot be looked up later. With a record of
our own we can one day measure three things that the bot cannot see now:
  - the real surprise: the result against the last forecast BEFORE the report
  - whether forecasts were rising or falling before it
  - companies that moved their report to an earlier or a later day

    python scripts/save_estimates.py        # adds to data/estimates.jsonl

daily-run.yml does this every day, but only while the repo is private: Finnhub's free plan is for personal
use, and a file in a public repo is published.

Only changes are written. `seen` is the market day on which a row was first true.
"""

from __future__ import annotations

import json
import os
import re
import sys
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from atb.data.finnhub_provider import FinnhubProvider
from trader_core.execution.risk import market_day

FILE = Path("data/estimates.jsonl")
BACK, AHEAD = 5, 45                 # days: back far enough to catch results that arrive late
BIG = 250e6                         # expected quarterly sales in dollars: roughly the 2,000 largest companies


def tidy(it: dict) -> dict:
    """One calendar entry as a row. Numbers are rounded, so that noise in the last digits is not a change."""
    num = lambda v, digits: None if v is None else float(f"{v:.{digits}g}")     # noqa: E731
    return {"symbol": it["symbol"], "year": it.get("year"), "quarter": it.get("quarter"), "date": it["date"],
            "hour": it.get("hour") or "", "eps": num(it.get("epsEstimate"), 4), "sales": num(it.get("revenueEstimate"), 4),
            "eps_actual": num(it.get("epsActual"), 4), "sales_actual": num(it.get("revenueActual"), 4)}


def key(row: dict) -> tuple:
    return row["symbol"], row["year"], row["quarter"]


def changes(calendar: list[dict], known: dict[tuple, dict]) -> list[dict]:
    """Rows that are new or different from what we wrote last about the same company and quarter."""
    out = {}
    for it in calendar:
        if not it.get("date") or not re.fullmatch(r"[A-Z.]{1,6}", it.get("symbol") or ""):
            continue
        row = tidy(it)
        if (it.get("revenueEstimate") or 0) < BIG and key(row) not in known:    # once followed, always followed
            continue
        if {k: v for k, v in known.get(key(row), {}).items() if k != "seen"} != row:
            out[key(row)] = row
    return sorted(out.values(), key=lambda r: (r["date"], r["symbol"]))


def main() -> None:
    lines = FILE.read_text().splitlines() if FILE.exists() else []
    known = {key(r): r for r in map(json.loads, filter(str.strip, lines))}      # the last row of each wins
    today = market_day()
    calendar = FinnhubProvider().earnings_calendar(today - timedelta(days=BACK), today + timedelta(days=AHEAD))
    new = changes(calendar, known)
    FILE.parent.mkdir(exist_ok=True)
    with FILE.open("a") as f:
        f.writelines(json.dumps({"seen": today.isoformat(), **r}) + "\n" for r in new)
    print(f"calendar entries: {len(calendar)}, companies followed: {len(known | {key(r): r for r in new})}, changes written: {len(new)}")
    if not calendar:
        sys.exit("Finnhub sent an empty calendar.")


if __name__ == "__main__":
    main()
