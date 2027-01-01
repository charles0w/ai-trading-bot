"""Run the brain once over a universe (live, on your Mac).

    cd ~/Desktop/ai-trading-bot && source .venv/bin/activate
    pip install alpaca-py yfinance anthropic python-dotenv
    # .env needs: ALPACA_API_KEY/SECRET, FINNHUB_API_KEY
    #   (ANTHROPIC_API_KEY only with --analyst anthropic)
    python scripts/run_once.py                       # dry run over default universe
    python scripts/run_once.py --symbols NVDA,SPY    # specific names
    python scripts/run_once.py --execute             # by hand only: buys, but nothing will sell it (see atb/paper.py)

Dry run by default — logs predictions + prints decisions but places no orders.
"""

from __future__ import annotations

import argparse
import os
import sys
import traceback
from datetime import timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:
    from dotenv import load_dotenv
    load_dotenv()
except Exception:
    pass

from atb.data.finnhub_provider import FinnhubProvider
from atb.data.yfinance_provider import YFinanceProvider
from atb.eval.predictions import PredictionLog
from atb.llm import anthropic_completion
from atb.pipeline import run_symbol
from atb.signal.llm_analyst import LLMAnalyst, NoAnalyst
from atb.signal.logistic import LogisticSignal
from atb.signal.pead_model import PeadHeuristicModel
from atb.store_sqlite import SQLiteStore
from trader_core.broker.alpaca_client import AlpacaBroker
from trader_core.execution.risk import market_day

MODEL_PATH = "data/model.json"


def _load_signal():
    if os.path.exists(MODEL_PATH):
        print(f"(using trained model: {MODEL_PATH})")
        return LogisticSignal.load(MODEL_PATH)
    print("(no trained model found — using heuristic v0; run scripts/train_model.py)")
    return PeadHeuristicModel()

def _load_analyst(mode: str):
    """"off" needs no key and no anthropic package. It is not an outage, so it raises no alarm."""
    if mode == "off":
        print("(AI analyst: off. ML predictions are logged and graded; paper-trade.yml trades the strong ones.)")
        return NoAnalyst()
    return LLMAnalyst(anthropic_completion())


def _turn_red_later(flag: str) -> None:
    """The workflow's last step turns the run red on this, after the day's data is saved."""
    if os.environ.get("GITHUB_ENV"):
        with open(os.environ["GITHUB_ENV"], "a") as f:
            f.write(f"{flag}=1\n")


DEFAULT_UNIVERSE = ["AAPL", "MSFT", "NVDA", "AMZN", "META", "GOOGL", "TSLA", "SPY", "QQQ"]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbols", default=",".join(DEFAULT_UNIVERSE))
    ap.add_argument("--execute", action="store_true", help="buy on the paper account by hand; paper-trade.yml will not manage or sell it")
    ap.add_argument("--with-scan", action="store_true",
                    help="append liquid names that reported earnings in the last 8 days "
                         "(the PEAD candidates scan.py surfaces) — without this, unattended "
                         "runs only ever see the default universe and miss the strategy's "
                         "actual setups")
    ap.add_argument("--analyst", default=os.environ.get("ATB_ANALYST") or "off",
                    help="off (default: ML only, no AI key) or anthropic")
    args = ap.parse_args()
    if args.analyst not in ("off", "anthropic"):    # argparse does not check defaults from the environment
        ap.error(f"--analyst / ATB_ANALYST must be 'off' or 'anthropic', not {args.analyst!r}")

    key, secret = os.environ["ALPACA_API_KEY"], os.environ["ALPACA_SECRET_KEY"]
    provider = FinnhubProvider(price_provider=YFinanceProvider())

    symbols = [s.strip().upper() for s in args.symbols.split(",") if s.strip()]
    lost = []           # a stock we could not score today. Its chance to trade may be gone, so never skip it quietly.
    if args.with_scan:
        from atb.universe import LIQUID
        today = market_day()
        try:
            cal, problem = provider.earnings_calendar(today - timedelta(days=8), today), "came back empty"
        except Exception as e:      # the stocks we always follow can still be saved
            cal, problem = [], f"failed: {type(e).__name__}: {str(e)[:80]}"
        if not cal:
            lost.append(f"everyone who reported (the earnings calendar {problem})")
        reporters = sorted({it["symbol"] for it in cal
                            if it.get("symbol") in LIQUID and it.get("epsActual") is not None})
        late = sorted({it["symbol"] for it in cal if it.get("symbol") in LIQUID and it["symbol"] not in reporters
                       and (it.get("date") or "9") <= (today - timedelta(days=3)).isoformat()})
        if late:        # the trading window is 5 days, so these are about to be missed
            print(f"::warning title=no result yet (nothing to do)::Due to report 3 or more days ago, but Finnhub shows no earnings: {', '.join(late)}")
        added = [s for s in reporters if s not in symbols]
        if added:
            print(f"(scan: +{len(added)} recent reporters: {','.join(added)})")
        symbols += added  # signal's entry_window (1-5d) gates the out-of-window ones
    signal = _load_signal()
    analyst = _load_analyst(args.analyst)
    broker = AlpacaBroker(key, secret, paper=True)
    store = SQLiteStore("data/atb.db")
    predlog = PredictionLog("data/predictions.jsonl")

    print(f"{'SYMBOL':8} {'DECISION':10} REASON / DETAIL")
    llm_errors = []
    for sym in symbols:
        try:
            d = run_symbol(sym, provider=provider, signal=signal, analyst=analyst,
                           broker=broker, store=store, predlog=predlog, execute=args.execute)
            detail = d.reason
            if d.reason == "no_spot":           # Yahoo or Finnhub sent no price
                lost.append(sym)
            if d.extra.get("llm_error"):
                llm_errors.append(d.extra["llm_error"])
            if d.intent:
                detail += f"  {d.intent.direction} conv={d.intent.conviction:.2f}"
                if d.contract:
                    detail += f"  {d.contract.occ_symbol}"
            print(f"{sym:8} {d.decision:10} {detail}")
        except Exception as e:  # one bad symbol shouldn't kill the run
            print(f"{sym:8} {'error':10} {type(e).__name__}: {str(e)[:80]}")
            traceback.print_exc()  # full trace to stderr/log for pinpointing
            lost.append(sym)

    if llm_errors:
        # GitHub renders ::error:: on the run page. Exit stays 0 so the workflow
        # still commits the ML predictions and chain snapshots.
        print(f"::error title=LLM analyst down::{len(llm_errors)}/{len(symbols)} symbols had no "
              f"analyst. ML calls were still logged, but no trade can fire. First error: {llm_errors[0]}")
        # Without this an LLM-only outage would look healthy, because ML rows keep arriving.
        _turn_red_later("LLM_DOWN")
    if lost:
        print(f"::error title=stocks skipped::No data today for: {', '.join(lost)}. Everything else was saved.")
        _turn_red_later("STOCKS_SKIPPED")


if __name__ == "__main__":
    main()
