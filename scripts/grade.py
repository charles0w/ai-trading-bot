"""Grade matured predictions and print the reliability scorecard.

    cd ~/Desktop/ai-trading-bot && source .venv/bin/activate
    python scripts/grade.py

Grades the THESIS (direction vs realized underlying move). Option P&L net of
premium is tracked separately from paper fills — both feed the go-live gate.
"""

from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:
    from dotenv import load_dotenv
    load_dotenv()
except Exception:
    pass

from atb.data.yfinance_provider import YFinanceProvider
from atb.eval.grading import grade_due
from atb.eval.reliability import summary
from atb.eval.predictions import PredictionLog
from trader_core.execution.risk import market_day


# Index tickers logged bare in the legacy era — yfinance needs the ^ prefix
# (a bare "RUT" returns nothing, leaving the prediction open forever).
_YF_ALIASES = {"RUT": "^RUT", "GSPC": "^GSPC", "VIX": "^VIX", "DJI": "^DJI"}


def close_of(provider, symbol: str, day) -> float | None:
    """None while Yahoo has no price for `day` yet. The call stays open and the next run grades it."""
    bars = provider.daily_bars(_YF_ALIASES.get(symbol, symbol), lookback_days=7)
    return bars[-1].close if bars and bars[-1].day >= day else None


def main() -> None:
    predlog = PredictionLog("data/predictions.jsonl")
    provider = YFinanceProvider()
    day = market_day()
    graded = grade_due(predlog, lambda s: close_of(provider, s, day), asof=day)
    print(f"Newly graded: {len(graded)} {graded}")
    print("Scorecard:")
    print(json.dumps(summary(predlog.load()), indent=2, default=str))


if __name__ == "__main__":
    main()
