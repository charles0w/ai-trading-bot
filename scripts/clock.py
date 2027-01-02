"""The clock: starts the other jobs on time, because GitHub starts its own schedules hours late.

    python3 scripts/clock.py tick    # start the job that is due now, if it has not run yet
    python3 scripts/clock.py next    # an hour later: start the next clock run

Only .github/workflows/clock.yml runs this. What it does and how to set it up: docs/clock.md.
Standard library only, so the job needs no install step.
"""

from __future__ import annotations

import http.client
import json
import os
import sys
import urllib.request
from contextlib import suppress
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from time import sleep
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from trader_core.execution.risk import US_MARKET_HOLIDAYS

NEW_YORK = ZoneInfo("America/New_York")
WORKFLOWS = Path(__file__).resolve().parent.parent / ".github/workflows"
BOT = "github-actions[bot]"                 # who GitHub says started a run that the clock started
PASS_EVERY = timedelta(minutes=45)          # a trading pass younger than this is enough
STUCK = timedelta(hours=3)                  # an unfinished run older than this is not waited for any more
SHORTEST_WAIT = timedelta(minutes=45)       # less than this between two clock runs: the 60-minute timer is missing
MOST_PER_HOUR = 4
SETUP = "Settings -> Environments -> hourly -> tick Wait timer, type 60 -> Save protection rules"


class GitHubError(Exception):
    """A call that did not work, as a sentence the owner can read."""


def now() -> datetime:
    return datetime.now(timezone.utc)


def moment(text: str) -> datetime:
    return datetime.fromisoformat(text).astimezone(timezone.utc)


# ---- GitHub ----

def api(path: str, body: dict | None = None, read=lambda answer: answer):
    """One call, tried three times. `read` takes what we need out of the answer. It runs in here, so that an
    answer with something missing counts as a failed call and not as a crash. No API version is asked for: GitHub
    then takes the oldest one that still works, and a version that we name here would be refused one day."""
    req = urllib.request.Request(
        f"https://api.github.com/repos/{os.environ['GITHUB_REPOSITORY']}/actions/{path}",
        data=None if body is None else json.dumps(body).encode(),
        headers={"Authorization": f"Bearer {os.environ['GITHUB_TOKEN']}", "Accept": "application/vnd.github+json"})
    for pause in (5, 20, None):
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return read(json.loads(r.read() or "null"))
        except (OSError, http.client.HTTPException, LookupError, TypeError, ValueError, AttributeError) as e:
            problem = f"{type(e).__name__}: {str(e)[:100]}"
            with suppress(Exception):                       # an HTTP error comes with GitHub's own words
                problem += " " + " ".join(e.read().decode(errors="replace").split())[:200]
            if pause is None or getattr(e, "code", None) in (404, 422):         # these two never pass by themselves
                raise GitHubError(f"GitHub did not do what was asked ({path.split('?')[0]}): {problem}") from None
        sleep(pause)


def runs(workflow: str) -> list[dict]:
    """Its 50 newest runs."""
    return api(f"workflows/{workflow}/runs?per_page=50", read=lambda answer: [{
        "number": r["run_number"], "created": moment(r["created_at"]), "done": r["status"] == "completed",
        # Stopped by hand or by a time limit. A plain failure is something else: another try would be red too.
        "cut_off": r["conclusion"] in ("cancelled", "timed_out", "startup_failure"),
        # GitHub does not say which inputs a run got. A scheduled pass has none and a pass from the clock has
        # check=false, so both are real. One started by hand may only have checked the account: do not count on it.
        "real_pass": r["event"] == "schedule" or (r["actor"] or {}).get("login") == BOT,
    } for r in answer["workflow_runs"]])


def start(workflow: str, inputs: dict | None = None) -> None:
    try:
        api(f"workflows/{workflow}/dispatches", {"ref": "main", **({"inputs": inputs} if inputs else {})})
        print(f"::notice title=clock::Started {workflow}.")
    except GitHubError as e:
        if "disabled workflow" not in str(e):
            raise
        # Somebody switched it off, or GitHub did after 60 quiet days. Say so, but it is no fault of the clock.
        print(f"::warning title=clock::{workflow} is switched off, so it was not started. "
              f"To switch it on: Actions -> {workflow.removesuffix('.yml')} -> Enable workflow.")


# ---- tick: start what is due ----

def due(t: datetime) -> tuple[str, dict | None, datetime] | None:
    """The job this hour belongs to, its inputs, and since when a run of it counts. Their hours never overlap."""
    ny = t.astimezone(NEW_YORK)
    at = lambda hour, minute: datetime.combine(ny.date(), time(hour, minute), NEW_YORK)
    session = ny.weekday() < 5 and ny.date() not in US_MARKET_HOLIDAYS      # half days too: the pass asks Alpaca
    if session and at(9, 30) <= ny < at(16, 0):
        # A pass from before the bell found a closed market and did nothing, so it does not count.
        return "paper-trade.yml", {"check": "false"}, max(at(9, 30), t - PASS_EVERY)
    # Only after the close. The day's first run is final: later runs add what is missing and correct nothing. In the
    # morning it would call, grade and save option prices on an unfinished day, and the model learned from closing
    # prices. 20 minutes, so that the closing price and the delayed option prices have arrived.
    if session and ny >= at(16, 20):
        return "daily-run.yml", None, at(16, 0)
    # New filings come at about 07:14 UTC, Tuesday to Saturday. The file exists once its pull request is merged.
    if 1 <= t.weekday() <= 5 and time(7, 30) <= t.time() < time(13) and (WORKFLOWS / "buyback-log.yml").exists():
        return "buyback-log.yml", None, t.replace(hour=7, minute=20, second=0, microsecond=0)
    return None


def tick() -> None:
    job = due(now())
    if job is None:
        print("Nothing is due now.")
        return
    workflow, inputs, since = job
    for r in runs(workflow):
        counts = not r["cut_off"] and (r["real_pass"] or workflow != "paper-trade.yml")
        if counts and (r["created"] >= since or (not r["done"] and now() - r["created"] < STUCK)):
            print(f"{workflow} already ran or is running: run {r['number']}, created {r['created']:%H:%M} UTC.")
            return
    start(workflow, inputs)


# ---- next: keep the chain going ----

def next_run() -> None:
    tick_ended = api(f"runs/{os.environ['GITHUB_RUN_ID']}/jobs?filter=all", read=lambda answer: max(
        moment(j["completed_at"]) for j in answer["jobs"] if j["name"] == "tick" and j["completed_at"]))
    if now() - tick_ended < SHORTEST_WAIT:
        # Without this check the clock would start itself again and again without a pause.
        print(f"::warning title=clock::The 60-minute timer is not set, so the clock cannot run every hour. To set it: {SETUP}.")
        return
    clocks = runs("clock.yml")
    # A newer run that is still going carries the chain on. So two chains become one within an hour.
    newer = [r["number"] for r in clocks if r["number"] > int(os.environ["GITHUB_RUN_NUMBER"]) and not r["done"]]
    if newer:
        print(f"Clock run {max(newer)} is newer and carries on, so this one ends here.")
    elif sum(now() - r["created"] < timedelta(hours=1) for r in clocks) >= MOST_PER_HOUR:
        print("::warning title=clock::Too many clock runs in the last hour, so this one starts no other. "
              "GitHub's own schedule will start the clock again.")
    else:
        start("clock.yml")


def main() -> None:
    job, pauses, advice = {
        "tick": (tick, (None,), "Nothing to do if this happens once: the clock tries again."),
        # A failed tick costs an hour, a failed `next` ends the chain. So `next` begins again for about nine minutes.
        # It reads the lists again each time, and so it sees a start that worked although the answer was lost.
        "next": (next_run, (60, 120, 240, None), "The clock has stopped. GitHub's own schedule starts it again, usually "
                                                 "within some hours. Faster: Actions -> clock -> Run workflow."),
    }[sys.argv[1]]
    for pause in pauses:
        try:
            return job()
        except GitHubError as e:
            if pause is None:
                print(f"::error title=clock::{e}. {advice}")
                sys.exit(1)
            sleep(pause)


if __name__ == "__main__":
    main()
