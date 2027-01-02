from __future__ import annotations

from datetime import date

from atb.eval.grading import directional_return_pct, grade, grade_due
from atb.eval.judge import Judge, parse_judge
from atb.eval.predictions import Prediction, PredictionLog
from atb.eval.reliability import brier, calibration_buckets, expectancy, hit_rate, summary


# --- prediction log roundtrip ---

def test_predictionlog_roundtrip(tmp_path):
    log = PredictionLog(tmp_path / "p.jsonl")
    log.append(Prediction(id="a", date="2026-06-10", symbol="NVDA", direction="up",
                          horizon_days=5, entry_ref=200.0, conviction=0.7))
    log.append(Prediction(id="b", date="2026-06-11", symbol="SPY", direction="down",
                          horizon_days=5, entry_ref=740.0, conviction=0.6))
    assert len(log.load()) == 2
    assert log.update("a", status="graded", correct=True, return_pct=3.0)
    reloaded = {p.id: p for p in log.load()}
    assert reloaded["a"].status == "graded" and reloaded["a"].correct is True
    assert reloaded["b"].status == "open"


# --- legacy schema normalization (2026-07 vault-mirror seed) ---

def test_load_normalizes_legacy_rows(tmp_path):
    # real shape from the morning-watch-era log: `ticker` key, string
    # conviction, extra fields — used to raise TypeError in load()
    legacy = {"id": "2026-07-08-XLF", "date": "2026-07-08", "ticker": "XLF",
              "direction": "down", "horizon_days": 5, "entry_ref": 54.97,
              "rationale": "r", "signals": ["mover:XLF-1.93%"],
              "conviction": "low", "status": "graded",
              "graded_date": "2026-07-13", "exit_ref": 56.07,
              "correct": False, "return_pct": 2.0, "entry_ref_source": "yfinance"}
    path = tmp_path / "p.jsonl"
    path.write_text(__import__("json").dumps(legacy) + "\n")
    log = PredictionLog(path)
    (p,) = log.load()
    assert p.symbol == "XLF"
    assert p.conviction is None                      # honest: not fabricated
    assert p.meta["conviction_label"] == "low"       # label preserved
    assert p.meta["signals"] == ["mover:XLF-1.93%"]  # extras preserved
    assert p.meta["entry_ref_source"] == "yfinance"
    # metrics that do arithmetic on conviction must not crash on legacy rows
    assert brier([p]) is None
    assert summary([p])["n_graded"] == 1
    # update() rewrites in the new schema and stays loadable
    assert log.update(p.id, exit_ref=56.10)
    (p2,) = log.load()
    assert p2.symbol == "XLF" and p2.meta["conviction_label"] == "low"


# --- grading ---

def test_grade_up_and_down():
    assert grade("up", 100, 110) == (True, 10.0)
    assert grade("down", 100, 90) == (True, 10.0)
    assert grade("up", 100, 90) == (False, -10.0)
    assert directional_return_pct("long_put", 100, 90) == 10.0


def test_grade_due_only_matured(tmp_path):
    log = PredictionLog(tmp_path / "p.jsonl")
    log.append(Prediction(id="old", date="2026-06-05", symbol="NVDA", direction="up",
                          horizon_days=5, entry_ref=100.0))
    log.append(Prediction(id="new", date="2026-06-16", symbol="SPY", direction="up",
                          horizon_days=5, entry_ref=100.0))
    graded = grade_due(log, lambda s: 110.0, asof=date(2026, 6, 17))
    assert graded == ["old"]
    rows = {p.id: p for p in log.load()}
    assert rows["old"].status == "graded" and rows["old"].correct is True
    assert rows["new"].status == "open"


# --- reliability ---

def test_a_stock_split_is_not_graded_as_a_crash(tmp_path, capsys):
    log = PredictionLog(tmp_path / "p.jsonl")
    for symbol, entry in (("SPLIT", 400.0), ("MERGED", 12.0), ("TWO", 200.0), ("HALF", 50.0), ("COIN", 57.5), ("CRASH", 160.0)):
        log.append(Prediction(id=symbol, date="2026-06-10", symbol=symbol, direction="up", horizon_days=5, entry_ref=entry, conviction=0.6))
    assert grade_due(log, lambda s: 100.0, asof=date(2026, 6, 16)) == ["COIN", "CRASH"]       # +74% and -38% are real moves
    assert capsys.readouterr().out.count("A stock split?") == 4
    assert [p.status for p in log.load()] == ["open"] * 4 + ["graded"] * 2
    # weeks later the split stock has risen into the allowed range: still not graded, and no note every day for good
    assert grade_due(log, lambda s: 300.0, asof=date(2026, 7, 11)) == [] and not capsys.readouterr().out


def test_a_call_that_never_gets_a_closing_price_is_named(tmp_path, capsys):
    log = PredictionLog(tmp_path / "p.jsonl")
    log.append(Prediction(id="2026-06-10-GONE", date="2026-06-10", symbol="GONE", direction="up", horizon_days=5, entry_ref=100.0))
    for day, named in ((16, False), (19, False), (20, True), (30, True)):
        assert grade_due(log, lambda s: None, asof=date(2026, 6, day)) == []
        assert ("::warning title=not graded::" in (out := capsys.readouterr().out) and "2026-06-10-GONE" in out) == named
    assert grade_due(log, lambda s: 110.0, asof=date(2026, 7, 10)) == ["2026-06-10-GONE"]           # day 30 is the last chance


def _graded(direction, entry, exit_, conv):
    correct, ret = grade(direction, entry, exit_)
    return Prediction(id="x", date="2026-06-10", symbol="S", direction=direction,
                      horizon_days=5, entry_ref=entry, conviction=conv,
                      status="graded", exit_ref=exit_, correct=correct, return_pct=ret)


def test_reliability_metrics():
    preds = [
        _graded("up", 100, 110, 0.8),   # correct +10
        _graded("up", 100, 95, 0.7),    # wrong -5
        _graded("down", 100, 90, 0.6),  # correct +10
    ]
    assert abs(hit_rate(preds) - 2 / 3) < 1e-9
    assert abs(expectancy(preds) - (10 - 5 + 10) / 3) < 1e-9
    assert brier(preds) is not None
    assert summary(preds)["n_graded"] == 3


def test_calibration_buckets():
    preds = [_graded("up", 100, 110, 0.85), _graded("up", 100, 120, 0.82)]
    buckets = calibration_buckets(preds)
    assert buckets and buckets[0]["n"] == 2 and buckets[0]["hit_rate"] == 1.0


# --- judge ---

def test_judge_parses_scores():
    raw = '{"faithfulness":0.9,"completeness":0.8,"calibration":0.7,"actionability":0.6,"overall":0.78,"rationale":"ok"}'
    js = Judge(lambda prompt: raw, provider="ollama").score("analysis", "data")
    assert js.overall == 0.78 and js.rubric["faithfulness"] == 0.9


def test_judge_unparseable_is_zero():
    assert parse_judge("no json here").overall == 0.0
