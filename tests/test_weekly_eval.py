from __future__ import annotations

import sys
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import weekly_eval as we  # noqa: E402


def _row(days_ago, direction="up", entry=100.0, exit_=101.0, comp="ml"):
    ret = (exit_ / entry - 1) * 100 * (1 if direction == "up" else -1)
    return {"date": (date.today() - timedelta(days=days_ago)).isoformat(), "symbol": "X",
            "direction": direction, "status": "graded", "entry_ref": entry, "exit_ref": exit_,
            "correct": ret > 0, "return_pct": ret, "conviction": 0.55, "meta": {"component": comp}}


def test_stall_is_flagged_without_an_llm():
    doc = we.render(we.scorecard([_row(105)]), "_(narrative skipped)_")
    assert "PIPELINE STALLED: no new prediction for 105 days" in doc


def test_fresh_ledger_is_not_flagged():
    assert "STALLED" not in we.render(we.scorecard([_row(3)]), "ok")


def test_always_up_baseline_exposes_a_model_that_only_says_up():
    rows = [_row(3), _row(3), _row(3, exit_=99.0)]
    ml = we.scorecard(rows)["by_component"]["ml"]
    assert ml["hit_rate"] == ml["always_up_hit_rate"] == 0.667


def test_hit_rate_is_not_rounded_twice():
    """130 of 230 is 56.52%. Rounded to 0.565 and then to whole percents it was printed as 56%."""
    doc = we.render(we.scorecard([_row(3)] * 130 + [_row(3, exit_=99.0)] * 100), "ok")
    assert "| ml | 230 | 56.5% | 56.5% |" in doc


def test_down_calls_do_not_inflate_the_baseline():
    ml = we.scorecard([_row(3, direction="down", exit_=99.0)])["by_component"]["ml"]
    assert ml["hit_rate"] == 1.0 and ml["always_up_hit_rate"] == 0.0


def test_empty_ledger_renders():
    assert "STALLED" not in we.render(we.scorecard([]), "NO DATA")


def test_no_ai_mode_never_contacts_anthropic(monkeypatch):
    # The dead key is still in the repo's secrets, so "no key" cannot be what switches it off.
    monkeypatch.delenv("ATB_ANALYST", raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "dead-key")
    monkeypatch.setitem(sys.modules, "anthropic", None)      # any import attempt would fail
    assert we.narrative({}).startswith("_(AI summary is off.")


def test_paper_trades_are_reported_with_a_small_sample_warning(monkeypatch, tmp_path):
    import json
    f = tmp_path / "t.jsonl"
    monkeypatch.setattr(we, "TRADES", f)
    assert we.paper_section() == "No paper trades yet."
    f.write_text("".join(json.dumps({"status": "closed", "pnl_usd": p, "entry_price": 5.0, "qty": 1, "direction": "up"}) + "\n" for p in (250, -150)))
    out = we.paper_section()
    assert "| 2 | 1 | $+100 | +10.0% | 2 / 0 | 0 ($+0) |" in out and "too few to judge" in out
    assert "## Paper trades" in we.render(we.scorecard([_row(3)]), "ok")
