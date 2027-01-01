"""The short run of season_sim.py. For a long one: python tests/season_sim.py 1000"""
from __future__ import annotations

import random
from collections import Counter

import pytest

import season_sim
from atb import paper
from atb.paper import PaperTrader
from season_sim import FAULTS, play
from trader_core.execution import risk
from trader_core.execution.exit_manager import ExitManager
from trader_core.execution.sizing import SizingDecision

SEASONS = 150


def test_records_match_the_truth_whatever_goes_wrong():
    happened, said = Counter(), ""
    for seed in range(SEASONS):
        w = play(seed)
        assert not w.problems, f"see it happen: python tests/season_sim.py 1 {seed}"
        happened += w.count
        said += "\n".join(w.diary)
    # If one of these no longer happens, this test has stopped testing something.
    rare = ["half day", "buy sent after the close", "sell sent after the close", "split", "our option was split",
            "expired: worthless", "expired: exercised", "expired: sold by the broker"]
    assert [x for x in [*FAULTS, *rare] if not happened[x]] == []
    assert [x for x in ("paused_by_user", "daily_loss_breach", "max_open_positions") if x not in said] == []


REAL_CLOSE, REAL_GONE, REAL_ENTRY = PaperTrader._close, PaperTrader._gone, PaperTrader._settle_entry


def _waiting_means_not_filled(self, t):
    if self._order(t["id"]).status == "accepted":
        t.update(status="not_filled", closed_at=self._stamp())
    REAL_ENTRY(self, t)


def _always_filled_at_the_limit(self, t):
    t.update(status="open", entry_price=t["limit_price"], entry_at=self._stamp())


def _gone_without_an_alarm(self, t, held):
    REAL_GONE(self, t, held)
    self.errors.clear()


# Break the bot on purpose. Each line: what the season must notice, and the piece of the bot to replace.
@pytest.mark.parametrize("problem,where,piece,broken", [
    ("bought without looking for lost buys first", PaperTrader, "adopt", lambda self: None),
    ("bought but not in the history", PaperTrader, "_settle_entry", _waiting_means_not_filled),
    ("wrong buy", PaperTrader, "_settle_entry", _always_filled_at_the_limit),
    ("a trade that never happened", PaperTrader, "_settle_entry", _always_filled_at_the_limit),
    ("two live options on one stock", PaperTrader, "_blocked", lambda self, call, held: None),
    ("bought the same report twice", paper, "COOLDOWN_DAYS", 10),
    ("bought without a fresh call", paper, "sessions_since", lambda day, today: 0),
    ("bought a stock another bot holds", paper, "_underlying", lambda symbol: symbol),
    ("bought while paused", risk, "is_paused", lambda: False),
    ("bought after the daily loss limit", paper, "RiskState", lambda **k: risk.RiskState()),
    ("too many positions", paper, "approve", lambda **k: risk.approve(**{**k, "open_position_count": 0})),
    ("wrong size", paper, "size_position", lambda **k: SizingDecision(2, 0.0, "ok")),
    ("sold what we do not have", paper, "_sell_id", lambda buy_id, attempt: f"{buy_id}-{random.random()}"),
    ("sold for no reason", ExitManager, "evaluate", lambda *a, **k: "bored"),
    ("should have been sold", ExitManager, "evaluate", lambda *a, **k: None),
    ("stuck", PaperTrader, "_settle_exit", lambda self, t: None),
    ("wrong result", PaperTrader, "_close", lambda self, t, price, why: REAL_CLOSE(self, t, t.get("last_bid"), why)),
    ("invented a result", PaperTrader, "_close", lambda self, t, price, why: REAL_CLOSE(self, t, price or 0.0, why)),
    ("hid a total loss", PaperTrader, "_close", lambda self, t, price, why: REAL_CLOSE(self, t, price or None, why)),
    ("lost a result without an alarm", PaperTrader, "_gone", _gone_without_an_alarm),
    ("thinks a position is gone that is not", PaperTrader, "_maybe_exit", lambda self, t, held: self._gone(t, held)),
    ("a bug inside the bot", PaperTrader, "_exit_reason", lambda self, t, price: 1 / 0),
    ("wrong total in the report", season_sim, "summarize", lambda trades: {"pnl_usd": 0.0}),
])
def test_a_broken_bot_is_noticed(monkeypatch, problem, where, piece, broken):
    monkeypatch.setattr(where, piece, broken)
    assert any(p.startswith(problem) for seed in range(SEASONS) for p in play(seed).problems)
