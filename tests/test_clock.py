"""The clock (scripts/clock.py) against a fake GitHub and a time we set. At the end, whole weeks with random trouble."""
from __future__ import annotations

import heapq
import io
import json
import random
import re
import sys
from bisect import bisect_left
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from urllib.error import HTTPError, URLError

import pytest

yaml = pytest.importorskip("yaml")
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import clock  # noqa: E402
from atb.data.provider import EarningsEvent, OptionQuote, PriceBar  # noqa: E402
from atb.eval.predictions import PredictionLog  # noqa: E402
from atb.pipeline import run_symbol  # noqa: E402
from atb.signal.llm_analyst import NoAnalyst  # noqa: E402
from atb.signal.logistic import LogisticSignal  # noqa: E402
from conftest import FakeBroker  # noqa: E402
from trader_core.execution.risk import US_MARKET_HOLIDAYS, market_day  # noqa: E402

NY, UTC, TOKEN = clock.NEW_YORK, timezone.utc, "ghs_very_secret"
MINUTE, HOUR = timedelta(minutes=1), timedelta(hours=1)


def ny(*a) -> datetime:
    return datetime(*a, tzinfo=NY).astimezone(UTC)


def utc(*a) -> datetime:
    return datetime(*a, tzinfo=UTC)


class GitHub:
    """Answers like api.github.com: the same fields, codes and words, checked against real answers on 2 January 2027.
    Inputs are checked against the real workflow files, as GitHub does."""

    def __init__(self, t: datetime):
        self.t, self.all, self.started, self.calls, self.slept = t, [], [], [], 0
        self.files = {p.name: yaml.safe_load(p.read_text())[True] for p in (ROOT / ".github/workflows").glob("*.yml")}
        self.files.pop("buyback-log.yml", None)
        self.off, self.broken = set(), []           # switched-off workflows; what to answer before working again
        self.lose = lambda workflow: False          # a start that GitHub accepts and then forgets
        self.slow_list = timedelta(0)               # how long a new run is missing from the lists
        self.on_start = lambda run: None

    def add(self, workflow, created, *, event="schedule", actor="charles0w", done=True, tick_ended=None, ended="failure"):
        n = 1 + sum(r["workflow"] == workflow for r in self.all)
        run = {"workflow": workflow, "id": 53_000_000_000 + len(self.all), "run_number": n, "event": event,
               "created": created, "actor": actor, "done_at": created if done else None, "tick_ended": tick_ended, "ended": ended}
        self.all.append(run)
        return run

    def urlopen(self, req, timeout):
        assert 0 < timeout <= 30 and req.get_header("Authorization") == f"Bearer {TOKEN}"
        self.calls.append((req.get_method(), req.full_url))
        if self.broken:
            problem = self.broken.pop(0)
            if isinstance(problem, Exception):
                raise problem
            return io.BytesIO(problem)
        if req.get_header("X-github-api-version") == "2022-11-28" and self.t >= utc(2028, 3, 10):
            self._refuse(410, "Gone")               # the day GitHub's docs name for the end of that version
        path = req.full_url.removeprefix("https://api.github.com/repos/charles0w/ai-trading-bot/actions/")
        answer = self._start(path, json.loads(req.data)) if req.data else self._read(path)
        return io.BytesIO(b"" if answer is None else json.dumps(answer).encode())

    def _refuse(self, code, message):
        raise HTTPError("https://api.github.com", code, "no", {}, io.BytesIO(json.dumps({"message": message}).encode()))

    def _read(self, path):
        if m := re.fullmatch(r"runs/(\d+)/jobs\?filter=all", path):
            run = next(r for r in self.all if r["id"] == int(m[1]))
            stamp = lambda t: t and t.strftime("%Y-%m-%dT%H:%M:%SZ")
            return {"total_count": 2, "jobs": [
                {"name": "tick", "status": "completed", "completed_at": stamp(run["tick_ended"])},
                {"name": "next", "status": "in_progress", "completed_at": None}]}
        workflow = re.fullmatch(r"workflows/([\w.-]+)/runs\?per_page=50", path)[1]
        if workflow not in self.files:
            self._refuse(404, "Not Found")
        seen = [r for r in self.all if r["workflow"] == workflow and r["created"] + self.slow_list <= self.t]
        done = lambda r: r["done_at"] is not None and r["done_at"] <= self.t
        return {"total_count": len(seen), "workflow_runs": [{
            "id": r["id"], "name": workflow.removesuffix(".yml"), "display_title": workflow.removesuffix(".yml"),
            "run_number": r["run_number"], "event": r["event"], "status": "completed" if done(r) else "in_progress",
            "conclusion": r["ended"] if done(r) else None, "created_at": r["created"].strftime("%Y-%m-%dT%H:%M:%SZ"),
            "actor": {"login": r["actor"]}, "run_attempt": 1} for r in reversed(seen[-50:])]}

    def _start(self, path, body):
        workflow = re.fullmatch(r"workflows/([\w.-]+)/dispatches", path)[1]
        if workflow not in self.files:
            self._refuse(404, "Not Found")
        if workflow in self.off:
            self._refuse(422, "Cannot trigger a 'workflow_dispatch' on a disabled workflow")
        assert body["ref"] == "main" and all(isinstance(v, str) for v in body.get("inputs", {}).values())
        known = (self.files[workflow]["workflow_dispatch"] or {}).get("inputs", {})     # KeyError: cannot be started at all
        if set(body.get("inputs", {})) - set(known):
            self._refuse(422, "Unexpected inputs provided")
        self.started.append((workflow, body.get("inputs")))
        if not self.lose(workflow):
            self.on_start(self.add(workflow, self.t, event="workflow_dispatch", actor=clock.BOT, done=False))


@pytest.fixture
def hub(monkeypatch):
    return fake(monkeypatch, ny(2027, 2, 3, 11, 0))         # a Wednesday, an ordinary session


def fake(monkeypatch, t):
    hub = GitHub(t)
    monkeypatch.setattr(clock.urllib.request, "urlopen", hub.urlopen)
    monkeypatch.setattr(clock, "now", lambda: hub.t)
    monkeypatch.setattr(clock, "WORKFLOWS", Path("nowhere"))           # as if buyback-log.yml were not merged
    monkeypatch.setattr(clock, "sleep", lambda s: setattr(hub, "slept", hub.slept + s))
    for name, value in {"GITHUB_TOKEN": TOKEN, "GITHUB_REPOSITORY": "charles0w/ai-trading-bot"}.items():
        monkeypatch.setenv(name, value)
    return hub


def ticked(hub, t=None) -> list[str]:
    """What a tick at this time starts."""
    hub.t, before = t or hub.t, len(hub.started)
    clock.tick()
    return [w for w, _ in hub.started[before:]]


# ---- which job is due ----

PAPER, DAILY, BUYBACK = "paper-trade.yml", "daily-run.yml", "buyback-log.yml"


@pytest.mark.parametrize("t,job", [
    (ny(2027, 2, 3, 9, 29), []), (ny(2027, 2, 3, 9, 30), [PAPER]), (ny(2027, 2, 3, 15, 59), [PAPER]),
    (ny(2027, 2, 3, 16, 0), []), (ny(2027, 2, 3, 16, 19), []), (ny(2027, 2, 3, 16, 20), [DAILY]),
    (ny(2027, 2, 3, 23, 59), [DAILY]), (ny(2027, 2, 4, 0, 1), []),
    (ny(2027, 2, 6, 12, 0), []), (ny(2027, 2, 7, 18, 0), []),                       # a weekend
    (ny(2027, 1, 18, 12, 0), []), (ny(2027, 1, 18, 18, 0), []),                     # a Monday holiday
    (ny(2027, 11, 26, 12, 0), [PAPER]), (ny(2027, 11, 26, 15, 0), [PAPER]),         # half day: closes at 13:00, Alpaca knows
    (ny(2027, 11, 26, 17, 0), [DAILY]),
    (utc(2027, 3, 12, 13, 45), []), (utc(2027, 3, 12, 14, 30), [PAPER]),            # the last winter Friday
    (utc(2027, 3, 15, 13, 45), [PAPER]), (utc(2027, 3, 15, 20, 1), []),             # summer time: an hour earlier in UTC
    (utc(2027, 11, 5, 13, 45), [PAPER]), (utc(2027, 11, 5, 20, 25), [DAILY]),
    (utc(2027, 11, 8, 13, 45), []), (utc(2027, 11, 8, 20, 25), [PAPER]),            # and back
    (utc(2027, 2, 4, 2, 0), [DAILY]),                                               # Thursday in UTC, Wednesday in New York
])
def test_what_a_tick_starts(hub, t, job):
    assert ticked(hub, t) == job


def test_a_pass_from_the_clock_trades_and_does_not_only_check_the_account(hub):
    ticked(hub)
    assert hub.started == [(PAPER, {"check": "false"})]       # the default in paper-trade.yml is check=true


# ---- paper-trade: no second pass too soon, but never none ----

@pytest.mark.parametrize("minutes,done,expect", [
    (44, True, []), (46, True, [PAPER]), (46, False, []), (170, False, []),
    (190, False, [PAPER]),          # a run that hangs in GitHub's lists for ever must not stop the trading for ever
])
def test_a_recent_or_running_pass_is_enough(hub, minutes, done, expect):
    hub.add(PAPER, hub.t - minutes * MINUTE, done=done)
    assert ticked(hub) == expect


@pytest.mark.parametrize("event,actor,expect", [
    ("schedule", "charles0w", []),                            # GitHub names the owner here too
    ("workflow_dispatch", clock.BOT, []),
    ("workflow_dispatch", "charles0w", [PAPER]),              # maybe only an account check: the answer does not say
    ("workflow_dispatch", None, [PAPER]),
])
def test_an_account_check_is_not_a_pass(hub, event, actor, expect):
    hub.add(PAPER, hub.t - 5 * MINUTE, event=event, actor=actor)
    assert ticked(hub) == expect


def test_a_pass_from_before_the_bell_does_not_count(hub):
    """It found a closed market and did nothing. Without this rule the first real pass came an hour later."""
    hub.add(PAPER, ny(2027, 2, 3, 9, 10))
    assert ticked(hub, ny(2027, 2, 3, 9, 35)) == [PAPER]


@pytest.mark.parametrize("workflow,t", [(PAPER, ny(2027, 2, 3, 11, 0)), (DAILY, ny(2027, 2, 3, 17, 0))])
@pytest.mark.parametrize("ended,again", [("cancelled", True), ("timed_out", True), ("startup_failure", True), ("failure", False), ("success", False)])
def test_a_run_that_was_cut_off_does_not_count(hub, workflow, t, ended, again):
    """Red counts: daily-run has been red every day since August, only because of its last step."""
    hub.add(workflow, t - 10 * MINUTE, ended=ended)
    assert ticked(hub, t) == [workflow] * again


# ---- daily-run: once, after the close ----

def test_daily_runs_own_schedule_is_after_the_close_too():
    """Its first run of a day is final, and with a pass every hour its calls are often bought the same afternoon."""
    for s in yaml.safe_load((ROOT / ".github/workflows" / DAILY).read_text())[True].get("schedule", []):
        minute, hour, *_, days = s["cron"].split()
        assert days == "1-5"
        for month in (1, 7):                                        # winter and summer time
            assert clock.due(utc(2027, month, 6, int(hour), int(minute)))[0] == DAILY


def test_daily_run_starts_once_a_day(hub):
    assert ticked(hub, ny(2027, 2, 3, 16, 40)) == [DAILY]
    assert ticked(hub, ny(2027, 2, 3, 17, 41)) == []          # still running
    hub.all[-1]["done_at"] = hub.t
    assert ticked(hub, ny(2027, 2, 3, 21, 45)) == []          # done, and red: a second try would be red too
    assert ticked(hub, ny(2027, 2, 4, 16, 40)) == [DAILY]


@pytest.mark.parametrize("created,expect", [
    (ny(2027, 2, 3, 14, 12), [DAILY]),                        # late, but before the close: it saw an unfinished day
    (ny(2027, 2, 3, 16, 5), []),
    (ny(2027, 2, 2, 20, 0), [DAILY]),
])
def test_only_a_daily_run_from_after_the_close_counts(hub, created, expect):
    hub.add(DAILY, created)
    assert ticked(hub, ny(2027, 2, 3, 16, 40)) == expect


class _Market:
    """Everyone reported on Wednesday evening. Wednesday's close was 100; `price` is what Yahoo shows on Thursday."""

    def __init__(self, price, iv):
        days = [d for i in range(700, -1, -1) if (d := date(2027, 2, 4) - timedelta(days=i)).weekday() < 5]
        self.bars = [PriceBar(d, 100, 101, 99, 100, 1e6) for d in days[:-1]] + [PriceBar(days[-1], 100, price, 99, price, 1e6)]
        self.iv = iv

    def daily_bars(self, symbol, *, lookback_days=500):
        return self.bars if symbol != "^VIX" else []

    def latest_price(self, symbol):
        return self.bars[-1].close

    def recent_earnings(self, symbol, *, asof):
        return EarningsEvent(symbol=symbol, day=date(2027, 2, 3), eps_actual=2.0, eps_estimate=1.0, sue=3.0)

    def option_expiries(self, symbol):
        return [date(2027, 3, 19)]

    def option_chain(self, symbol, *, expiry, option_type):
        return [OptionQuote("X", 100.0, expiry, "call", 2.0, 2.2, self.iv, 500, 10.0)]


def test_why_daily_run_waits_for_the_close(tmp_path, monkeypatch):
    """Two runs after the close save the same as one. A morning run saves an unfinished day, and the evening
    run does not correct it."""
    def day(name, *runs):
        log = PredictionLog(tmp_path / f"{name}.jsonl")
        monkeypatch.setenv("ATB_CHAIN_SNAPSHOT_PATH", str(tmp_path / f"{name}_prices.jsonl"))
        for t, price, iv in runs:
            for module in ("atb.pipeline", "atb.features"):
                monkeypatch.setattr(f"{module}.market_day", lambda: market_day(t))
            run_symbol("MSFT", provider=_Market(price, iv), signal=LogisticSignal.load(ROOT / "data/model.json"),
                       analyst=NoAnalyst(), broker=FakeBroker(), store=None, predlog=log)
        prices = [json.loads(x) for x in (tmp_path / f"{name}_prices.jsonl").read_text().splitlines()]
        return [(p.id, p.entry_ref, p.conviction) for p in log.load()], [(p["date"], p["spot"], p["atm_iv"]) for p in prices]

    morning, close, evening = (ny(2027, 2, 4, 9, 45), 101.0, 0.7), (ny(2027, 2, 4, 16, 30), 106.0, 0.4), (ny(2027, 2, 4, 22, 0), 106.0, 0.4)
    once, twice, early = day("once", close), day("twice", close, evening), day("early", morning, evening)
    assert twice == once and once[0][0][:2] == ("2027-02-04-MSFT-ml", 106.0) and once[1] == [("2027-02-04", 106.0, 0.4)]
    assert early[0][0][:2] == ("2027-02-04-MSFT-ml", 101.0) and early[1] == [("2027-02-04", 101.0, 0.7)]
    assert len(early[0]) == 1 and early[0][0][2] != once[0][0][2]         # another probability, so maybe another trade


# ---- buyback-log: may not exist yet ----

@pytest.mark.parametrize("t,ran_at,job", [
    (utc(2027, 2, 2, 7, 29), None, []), (utc(2027, 2, 2, 7, 30), None, [BUYBACK]), (utc(2027, 2, 2, 13, 0), None, []),
    (utc(2027, 2, 1, 9, 0), None, []), (utc(2027, 2, 6, 9, 0), None, [BUYBACK]), (utc(2027, 2, 7, 9, 0), None, []),   # Mon, Sat, Sun
    (utc(2027, 2, 2, 9, 0), utc(2027, 2, 2, 7, 19), [BUYBACK]), (utc(2027, 2, 2, 9, 0), utc(2027, 2, 2, 7, 20), []),
])
def test_buyback_log(hub, monkeypatch, tmp_path, t, ran_at, job):
    assert ticked(hub, t) == [] and hub.calls == []           # not merged: no error, and GitHub is not even asked
    (tmp_path / BUYBACK).touch()
    monkeypatch.setattr(clock, "WORKFLOWS", tmp_path)
    hub.files[BUYBACK] = {"workflow_dispatch": None}
    if ran_at:
        hub.add(BUYBACK, ran_at)
    assert ticked(hub, t) == job


# ---- next: the chain ----

def goes_on(hub, monkeypatch, run, t) -> bool:
    """Does this clock run start another one at this time?"""
    monkeypatch.setenv("GITHUB_RUN_ID", str(run["id"]))
    monkeypatch.setenv("GITHUB_RUN_NUMBER", str(run["run_number"]))
    hub.t, before = t, len(hub.started)
    clock.next_run()
    return hub.started[before:] == [("clock.yml", None)]


@pytest.mark.parametrize("waited,expect", [(0.3, False), (44, False), (46, True), (60, True), (600, True)])
def test_without_the_timer_the_clock_does_not_start_itself(hub, monkeypatch, capsys, waited, expect):
    t = hub.t
    run = hub.add("clock.yml", t - MINUTE, done=False, tick_ended=t)
    assert goes_on(hub, monkeypatch, run, t + waited * MINUTE) == expect
    out = capsys.readouterr().out
    assert ("::warning title=clock::The 60-minute timer is not set" in out and clock.SETUP in out) != expect


def test_two_chains_become_one(hub, monkeypatch):
    t = hub.t
    old = hub.add("clock.yml", t, done=False, tick_ended=t)
    new = hub.add("clock.yml", t + 30 * MINUTE, done=False, tick_ended=t + 30 * MINUTE)
    assert not goes_on(hub, monkeypatch, old, t + 61 * MINUTE)
    old["done_at"] = t + 61 * MINUTE
    assert goes_on(hub, monkeypatch, new, t + 91 * MINUTE)


def test_a_newer_run_that_was_cancelled_does_not_carry_the_chain(hub, monkeypatch):
    t = hub.t
    run = hub.add("clock.yml", t, done=False, tick_ended=t)
    hub.add("clock.yml", t + 10 * MINUTE, done=True)
    assert goes_on(hub, monkeypatch, run, t + 61 * MINUTE)


@pytest.mark.parametrize("others,expect", [(3, True), (4, False)])
def test_the_last_brake(hub, monkeypatch, others, expect):
    t = hub.t
    run = hub.add("clock.yml", t, done=False, tick_ended=t)
    for i in range(others):
        hub.add("clock.yml", t + (10 + i) * MINUTE, ended="cancelled")          # these count here: a brake must not miss any
    assert goes_on(hub, monkeypatch, run, t + 62 * MINUTE) == expect


def test_switching_the_clock_off_ends_the_chain_without_an_alarm(hub, monkeypatch, capsys):
    t, _ = hub.t, hub.off.add("clock.yml")
    assert not goes_on(hub, monkeypatch, hub.add("clock.yml", t, done=False, tick_ended=t), t + 61 * MINUTE)
    assert "clock.yml is switched off" in capsys.readouterr().out and hub.slept == 0


def test_a_switched_off_job_is_named_and_is_no_error(hub, capsys):
    hub.off.add(PAPER)
    assert ticked(hub) == []
    assert "::warning title=clock::paper-trade.yml is switched off" in capsys.readouterr().out


# ---- when GitHub does not answer ----

def http(code, message="Server Error"):
    return HTTPError("https://api.github.com", code, "x", {}, io.BytesIO(json.dumps({"message": message}).encode()))


PROBLEMS = [http(503), http(403, "API rate limit exceeded"), URLError("no route"), TimeoutError("timed out"), ConnectionResetError(),
            b"<html>", b"", b"[]", b"{}", b'{"workflow_runs": null}', b'{"workflow_runs": [{"run_number": 1}]}',
            b'{"workflow_runs": [{"run_number": 1, "created_at": null, "status": null, "event": null, "actor": null}]}']


@pytest.mark.parametrize("problem", PROBLEMS, ids=repr)
def test_two_bad_answers_are_survived_and_three_are_not(hub, problem):
    hub.broken = [problem] * 2
    assert ticked(hub) == [PAPER] and hub.slept == 25
    hub.all.clear()
    hub.broken = [problem] * 3
    with pytest.raises(clock.GitHubError):
        clock.tick()


def run_main(hub, monkeypatch, word) -> None:
    """As the job calls it, an hour after its tick."""
    run = hub.add("clock.yml", hub.t - 61 * MINUTE, done=False, tick_ended=hub.t - 60 * MINUTE)
    monkeypatch.setenv("GITHUB_RUN_ID", str(run["id"]))
    monkeypatch.setenv("GITHUB_RUN_NUMBER", str(run["run_number"]))
    monkeypatch.setattr(sys, "argv", ["clock.py", word])
    clock.main()


@pytest.mark.parametrize("seconds", [24, 60, 300, 500])
def test_next_outlasts_minutes_without_github(hub, monkeypatch, seconds):
    """A lost tick costs an hour. A lost `next` cost the rest of the day: the schedule's own starts are 6 to 9 hours apart."""
    def down(req, timeout):
        if hub.slept < seconds:
            raise http(503)
        return hub.urlopen(req, timeout)
    monkeypatch.setattr(clock.urllib.request, "urlopen", down)
    run_main(hub, monkeypatch, "next")
    assert hub.started == [("clock.yml", None)]


def test_next_looks_again_before_it_starts_again(hub, monkeypatch):
    """Every start works but every answer is lost. The second round sees the new runs and stops."""
    def deaf(req, timeout):
        out = hub.urlopen(req, timeout)
        if req.data:
            raise TimeoutError("timed out")
        return out
    monkeypatch.setattr(clock.urllib.request, "urlopen", deaf)
    run_main(hub, monkeypatch, "next")
    assert len(hub.started) == 3


def test_the_clock_outlives_the_api_version_of_2022(hub):
    assert ticked(hub, ny(2028, 3, 13, 11, 0)) == [PAPER]


def test_what_cannot_get_better_is_not_tried_again(hub):
    del hub.files[PAPER]
    with pytest.raises(clock.GitHubError, match="404.*Not Found"):
        clock.tick()
    assert len(hub.calls) == 1 and hub.slept == 0


def test_a_start_whose_answer_was_lost_is_only_an_extra_start(hub, monkeypatch):
    def reply_lost(req, timeout):
        out = hub.urlopen(req, timeout)
        if req.data and len(hub.started) == 1:
            raise TimeoutError("timed out")
        return out
    monkeypatch.setattr(clock.urllib.request, "urlopen", reply_lost)
    assert ticked(hub) == [PAPER, PAPER]                    # the second waits for the first: see concurrency in paper-trade.yml


@pytest.mark.parametrize("word,slept,advice", [
    ("tick", 25, "the clock tries again"), ("next", 520, "The clock has stopped.*Actions -> clock -> Run workflow")])
def test_a_failed_run_is_red_says_why_and_never_shows_the_token(hub, monkeypatch, capsys, word, slept, advice):
    hub.broken = [http(503) for _ in range(99)]
    with pytest.raises(SystemExit) as stop:
        run_main(hub, monkeypatch, word)
    out = capsys.readouterr()
    assert stop.value.code == 1 and hub.slept == slept and hub.started == []
    assert re.fullmatch(rf"::error title=clock::GitHub did not do what was asked .*503.*Server Error.*{advice}.*\n", out.out)
    assert TOKEN not in out.out + out.err


# ---- the workflow file ----

def test_the_workflow_file():
    text = (ROOT / ".github/workflows/clock.yml").read_text()
    w = yaml.safe_load(text)
    assert set(w[True]) == {"schedule", "workflow_dispatch"} and w["permissions"] == {"contents": "read", "actions": "write"}
    assert w[True]["schedule"][0]["cron"].split()[0] not in ("0", "15", "30", "45") and w[True]["schedule"][0]["cron"].endswith(" * * * *")
    tick, nxt = w["jobs"]["tick"], w["jobs"]["next"]
    assert "name" not in tick                                       # the script looks it up as "tick"
    assert nxt["needs"] == "tick" and nxt["if"] == "${{ !cancelled() }}"         # a red tick must not stop the chain
    assert nxt["environment"] == {"name": "hourly", "deployment": False} and "environment" not in tick
    for job, word in ((tick, "tick"), (nxt, "next")):
        assert job["steps"][0]["with"]["ref"] == "main"
        assert job["steps"][-1]["run"] == f"python3 scripts/clock.py {word}"
        assert job["steps"][-1]["env"] == {"GITHUB_TOKEN": "${{ github.token }}"}
    assert nxt["timeout-minutes"] >= 15                             # room for its second, third and fourth round
    assert "sleep" not in text and "secrets." not in text and "concurrency:" not in text


# ---- whole weeks with random trouble ----

def play(monkeypatch, seed: int, *, weeks=6, timer=True, trouble=True, first=date(2027, 2, 15)) -> SimpleNamespace:
    """GitHub's schedules start every 2 to 10 hours. With trouble: 1 start in 20 is lost, GitHub is down for 1 tick in
    20 and 1 `next` in 50, a new run is missing from the lists for a while, and sometimes somebody presses Run workflow.
    The weeks include a holiday, a half day if `first` is in November, and a change of the clocks."""
    rng = random.Random(seed)
    monkeypatch.setattr(clock, "print", lambda *a: None, raising=False)
    hub = fake(monkeypatch, utc(first.year, first.month, first.day))
    end, todo, n = hub.t + timedelta(weeks=weeks), [], iter(range(10**9))
    later = lambda t, what, run=None: heapq.heappush(todo, (t, next(n), what, run))
    minutes = lambda lo, hi: rng.uniform(lo, hi) * MINUTE

    def started(run):
        if run["workflow"] == "clock.yml":
            later(run["created"] + minutes(0.1, 1), "tick", run)
        else:
            run["done_at"] = run["created"] + minutes(0.5, 2)
    hub.on_start = started
    hub.lose = lambda workflow: trouble and rng.random() < 0.05
    for what in ("clock.yml", PAPER):
        later(hub.t + minutes(0, 600), what)
    for i in range(weeks * 7):                                      # daily-run as in December 2026: 3 to 12 hours late
        if (day := hub.t + timedelta(days=i)).weekday() < 5:
            later(day + timedelta(hours=21, minutes=35) + minutes(180, 720), DAILY)
    for _ in range(weeks if trouble else 0):
        later(hub.t + minutes(0, weeks * 7 * 1440), "by hand")

    red = 0
    while todo and todo[0][0] < end:
        hub.t, _, what, run = heapq.heappop(todo)
        hub.slow_list = minutes(0, 3) if trouble else timedelta(0)
        if what in hub.files or what == "by hand":
            started(hub.add("clock.yml" if what == "by hand" else what, hub.t, done=False))
            if what in ("clock.yml", PAPER):
                later(hub.t + minutes(120, 600), what)
            continue
        hub.broken = [http(502)] * 99 if trouble and rng.random() < (0.05 if what == "tick" else 0.02) else []
        monkeypatch.setenv("GITHUB_RUN_ID", str(run["id"]))
        monkeypatch.setenv("GITHUB_RUN_NUMBER", str(run["run_number"]))
        try:
            (clock.tick if what == "tick" else clock.next_run)()
        except clock.GitHubError:
            red += 1
        if what == "tick":
            run["tick_ended"] = hub.t
            later(hub.t + (60 * MINUTE if timer else timedelta(0)) + minutes(0.1, 1), "next", run)
        else:
            run["done_at"] = hub.t

    days = [d for i in range(weeks * 7) if (d := first + timedelta(days=i)).weekday() < 5 and d not in US_MARKET_HOLIDAYS]
    when = lambda workflow: [r["created"].astimezone(NY) for r in hub.all if r["workflow"] == workflow]
    passes = Counter(t.date() for t in when(PAPER) if clock.time(9, 30) <= t.time() < clock.time(16))
    today = Counter(t.date() for r in hub.all if r["workflow"] == PAPER and r["event"] == "schedule"
                    and clock.time(9, 30) <= (t := r["created"].astimezone(NY)).time() < clock.time(16))
    final = Counter(t.date() for t in when(DAILY) if t.time() >= clock.time(16))
    clocks = [r["created"] for r in hub.all if r["workflow"] == "clock.yml"]       # in order
    return SimpleNamespace(
        passes=[passes[d] for d in days], without_the_clock=[today[d] for d in days],
        daily_after_close=[final[d] for d in days],
        daily=[sum(market_day(t) == d for t in when(DAILY)) for d in days], red=red, clocks=len(clocks),
        most_in_an_hour=max(bisect_left(clocks, t + HOUR) - i for i, t in enumerate(clocks)),
        by_itself=sum(w == "clock.yml" for w, _ in hub.started), hours=weeks * 168)


SEASONS = [date(2027, 2, 15), date(2027, 10, 25)]       # a holiday and the change to summer time; the change back and a half day


@pytest.mark.parametrize("first", SEASONS, ids=str)
def test_weeks_without_trouble(monkeypatch, first):
    for seed in range(4):
        r = play(monkeypatch, seed, trouble=False, first=first)
        # [1:] because the chain starts some time on the first day. 5 and not 6: a tick soon after a scheduled pass does nothing.
        assert min(r.passes[1:]) >= 5 and min(r.daily_after_close[1:]) >= 1
        # Each season has one weekday holiday. The schedule runs on it too, and that run belongs to the session before.
        assert sum(n > 2 for n in r.daily) <= 1 and max(r.daily) <= 3
        assert r.most_in_an_hour <= 3 and r.red == 0
        assert r.hours * 0.9 < r.clocks < r.hours * 1.3


@pytest.mark.parametrize("first", SEASONS, ids=str)
def test_weeks_with_trouble(monkeypatch, first):
    many = [play(monkeypatch, seed, first=first) for seed in range(4)]
    passes, before = [p for r in many for p in r.passes], [p for r in many for p in r.without_the_clock]
    assert sum(passes) / len(passes) > 4.5 and sum(passes) > 3 * sum(before)
    assert passes.count(0) / len(passes) < 0.03 < before.count(0) / len(before)
    assert max(max(r.daily) for r in many) <= 3 and max(r.most_in_an_hour for r in many) <= 4 and sum(r.red for r in many) > 0


@pytest.mark.parametrize("trouble", [False, True])
def test_weeks_without_the_timer(monkeypatch, trouble):
    """Nothing starts itself. The ticks that GitHub's schedule starts still help a little."""
    for seed in range(5):
        r = play(monkeypatch, seed, timer=False, trouble=trouble)
        assert r.by_itself == 0 and r.most_in_an_hour <= 3
        assert sum(r.passes) > sum(r.without_the_clock)
