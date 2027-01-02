from __future__ import annotations

import http.client
import io
import statistics
import time
import urllib.error
import urllib.request
from datetime import date

import pytest

from atb.data.finnhub_provider import FinnhubProvider
from atb.data.provider import MarketDataProvider, PriceBar

EARNINGS_ROWS = [
    {"actual": 1.2, "estimate": 1.0},
    {"actual": 0.9, "estimate": 1.0},
    {"actual": 1.1, "estimate": 1.0},
    {"actual": 1.0, "estimate": 0.9},
]
CALENDAR = [
    {"date": "2026-03-10", "epsActual": 1.1, "epsEstimate": 1.0},
    {"date": "2026-06-10", "epsActual": 1.3, "epsEstimate": 1.0},   # latest <= asof
    {"date": "2026-09-10", "epsActual": None, "epsEstimate": 1.1},  # future / no actual
]


def _fetch(path, params):
    if path == "/stock/earnings":
        return EARNINGS_ROWS
    if path == "/calendar/earnings":
        return {"earningsCalendar": CALENDAR}
    if path == "/quote":
        return {"c": 123.4}
    return None


class FakePrice:
    def daily_bars(self, symbol, *, lookback_days=500):
        return [PriceBar(date(2026, 6, 16), 1, 1, 1, 100.0, 1_000)]

    def latest_price(self, symbol):
        return 100.0

    def option_chain(self, symbol, *, expiry, option_type):
        return []


def _provider(price=None):
    return FinnhubProvider(api_key="test", price_provider=price, fetch_json=_fetch)


def test_satisfies_provider_protocol():
    assert isinstance(_provider(FakePrice()), MarketDataProvider)


def test_a_refused_surprise_history_does_not_lose_the_report():
    def fetch(path, params):
        if path == "/stock/earnings":
            raise urllib.error.HTTPError(path, 403, "Forbidden", {}, None)
        return _fetch(path, params)
    ev = FinnhubProvider(api_key="test", price_provider=None, fetch_json=fetch).recent_earnings("NVDA", asof=date(2026, 6, 16))
    assert ev.day == date(2026, 6, 10) and ev.eps_actual == 1.3 and ev.sue is None


def test_recent_earnings_picks_latest_and_computes_sue():
    ev = _provider().recent_earnings("NVDA", asof=date(2026, 6, 16))
    assert ev is not None
    assert ev.day == date(2026, 6, 10)          # most recent <= asof with an actual
    assert ev.eps_actual == 1.3 and ev.eps_estimate == 1.0
    expected_sue = 0.3 / statistics.stdev([0.2, -0.1, 0.1, 0.1])
    assert abs(ev.sue - expected_sue) < 1e-9


def test_recent_earnings_none_when_no_calendar():
    p = FinnhubProvider(api_key="test", fetch_json=lambda path, params:
                        {"earningsCalendar": []} if path == "/calendar/earnings" else [])
    assert p.recent_earnings("NVDA", asof=date(2026, 6, 16)) is None


def _fetch_factory(earnings_rows, calendar):
    def f(path, params):
        if path == "/stock/earnings":
            return earnings_rows
        if path == "/calendar/earnings":
            return {"earningsCalendar": calendar}
        return None
    return f


def test_sue_none_when_surprise_stdev_is_zero():
    # identical past surprises -> stdev 0 -> SUE must be None, not inf/huge
    rows = [{"actual": 1.0, "estimate": 0.9}] * 3
    cal = [{"date": "2026-06-10", "epsActual": 1.3, "epsEstimate": 1.0}]
    p = FinnhubProvider(api_key="t", fetch_json=_fetch_factory(rows, cal))
    ev = p.recent_earnings("NVDA", asof=date(2026, 6, 16))
    assert ev.sue is None


def test_sue_clipped_to_range():
    # tiny (but >floor) stdev + big surprise -> raw SUE ~35 -> clipped to 10
    rows = [{"actual": 1.10, "estimate": 1.00}, {"actual": 1.12, "estimate": 1.00}]
    cal = [{"date": "2026-06-10", "epsActual": 1.5, "epsEstimate": 1.0}]
    p = FinnhubProvider(api_key="t", fetch_json=_fetch_factory(rows, cal))
    ev = p.recent_earnings("NVDA", asof=date(2026, 6, 16))
    assert ev.sue == 10.0


def test_latest_price_prefers_realtime_quote_over_price_provider():
    # /quote is fresher than the price provider's daily bars (which can go a
    # day stale when yfinance serves a NaN close) — quote wins when available
    p = _provider(FakePrice())
    assert p.latest_price("NVDA") == 123.4
    assert len(p.daily_bars("NVDA")) == 1  # bars still delegate


def test_latest_price_falls_back_to_price_provider_when_quote_fails():
    def broken_quote(path, params):
        if path == "/quote":
            raise RuntimeError("finnhub down")
        return _fetch(path, params)
    p = FinnhubProvider(api_key="test", price_provider=FakePrice(),
                        fetch_json=broken_quote)
    assert p.latest_price("NVDA") == 100.0

    empty_quote = lambda path, params: {} if path == "/quote" else _fetch(path, params)
    p2 = FinnhubProvider(api_key="test", price_provider=FakePrice(),
                         fetch_json=empty_quote)
    assert p2.latest_price("NVDA") == 100.0


# --- busy weeks: the call limit and the row limit ---

HANG_UPS = [http.client.RemoteDisconnected("no reply"), http.client.IncompleteRead(b"{"), b"<html>back soon</html>"]


@pytest.mark.parametrize("problem", [429, 503, None, *HANG_UPS])
def test_waits_for_the_call_limit_to_reset(monkeypatch, problem):
    """Finnhub answers 429 until the minute is over. Giving up sooner silently loses the stock for the day."""
    clock = [0.0]
    monkeypatch.setattr(time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s))

    def urlopen(req, timeout):
        if clock[0] < reset:
            if isinstance(problem, bytes):
                return io.BytesIO(problem)
            if isinstance(problem, Exception):
                raise problem
            raise urllib.error.HTTPError(req.full_url, problem, "", {}, None) if problem else urllib.error.URLError("no route")
        return io.BytesIO(b'{"c": 5}')
    monkeypatch.setattr(urllib.request, "urlopen", urlopen)

    reset = 60
    assert FinnhubProvider(api_key="t")._http_fetch("/quote", {}) == {"c": 5}
    reset = float("inf")                    # a real outage must end before the 30-minute job limit, for all stocks together
    p, start = FinnhubProvider(api_key="t"), clock[0]
    for _ in range(40):
        with pytest.raises((OSError, http.client.HTTPException, ValueError)):
            p._http_fetch("/quote", {})
    assert clock[0] - start <= 600


def test_a_bad_key_fails_at_once(monkeypatch):
    def urlopen(req, timeout):
        raise urllib.error.HTTPError(req.full_url, 401, "", {}, None)
    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(time, "sleep", lambda s: pytest.fail("waited for a key that will never work"))
    with pytest.raises(urllib.error.HTTPError):
        FinnhubProvider(api_key="t")._http_fetch("/quote", {})


def test_calendar_asks_again_for_days_that_were_cut_off():
    """Real shape of Nov 2026: newest first, at most N rows, no sign that the oldest days are missing."""
    days = [f"2026-11-{d:02d}" for d in (2, 3, 4, 5, 6)]
    rows = [{"date": d, "symbol": f"{s}{d[-1]}", "epsActual": 1.0} for d in reversed(days) for s in "ABC"]
    calls = []

    def fetch(path, params):
        calls.append(params)
        return {"earningsCalendar": [r for r in rows if params["from"] <= r["date"] <= params["to"]][:7]}
    got = FinnhubProvider(api_key="t", fetch_json=fetch).earnings_calendar(date(2026, 11, 1), date(2026, 11, 6))
    assert sorted(r["symbol"] for r in got) == sorted(r["symbol"] for r in rows)      # all of them, none twice
    assert len(calls) <= 5


@pytest.mark.parametrize("busiest", ["2026-11-04", "2026-11-06"])
def test_a_day_that_fills_a_whole_reply_does_not_hide_the_days_before_it(busiest):
    days = [f"2026-11-{d:02d}" for d in (2, 3, 4, 5, 6)]
    rows = [{"date": d, "symbol": f"{i}-{d[-1]}"} for d in reversed(days) for i in range(9 if d == busiest else 3)]
    got = FinnhubProvider(api_key="t", fetch_json=lambda path, q: {
        "earningsCalendar": [r for r in rows if q["from"] <= r["date"] <= q["to"]][:7]}).earnings_calendar(date(2026, 11, 1), date(2026, 11, 6))
    assert {r["date"] for r in got} == set(days)


def test_an_empty_second_reply_does_not_remove_what_the_first_one_had():
    replies = [[{"date": "2026-11-03", "symbol": "B"}, {"date": "2026-11-02", "symbol": "A"}], []]
    p = FinnhubProvider(api_key="t", fetch_json=lambda path, q: {"earningsCalendar": replies.pop(0)})
    assert [r["symbol"] for r in p.earnings_calendar(date(2026, 11, 1), date(2026, 11, 3))] == ["B", "A"]
