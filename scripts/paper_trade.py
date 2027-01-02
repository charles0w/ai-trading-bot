"""One paper-trading pass. .github/workflows/paper-trade.yml runs it every hour; it stops at once when the market is closed.

    python scripts/paper_trade.py            # show what it would do; sends and saves nothing
    python scripts/paper_trade.py --execute  # place PAPER orders
    python scripts/paper_trade.py --check    # read-only: test every call a trade depends on

Trades the ML signal alone while ATB_ANALYST=off, and only ML+AI agreement when it is on.
When that is done and saved, the two tests on funds have their turn: SPY dips (atb/dip.py), if ATB_DIP is empty
or "on", then bonds at month end (atb/bonds.py), if ATB_BONDS is.
The broker is hard-wired to Alpaca's paper account. There is no live mode here.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from datetime import date, datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:
    from dotenv import load_dotenv
    load_dotenv()
except Exception:
    pass

from atb import dip
from atb.bonds import BondTrader
from atb.chain_snapshots import DEFAULT_PATH as SNAPSHOTS, ChainSnapshots
from atb.eval.predictions import PredictionLog
from atb.paper import LEDGER, LIVE, PaperTrader, TradeLog, WouldTrade, sessions_since, summarize
from trader_core.broker.alpaca_client import AlpacaBroker
from trader_core.execution.intent import LONG_CALL, TradeIntent
from trader_core.execution.resolver import resolve_contract

FUND_TESTS = (dip.DipTrader, BondTrader)


class DryBroker:
    """Real prices, no orders."""

    def __init__(self, broker):
        self._b = broker

    def __getattr__(self, name):
        return getattr(self._b, name)

    def place_order(self, **k):
        raise WouldTrade(f"dry run: would {k['side']} {k['quantity']} x {k['contract'].occ_symbol}")

    def place_share_order(self, symbol, side, quantity, client_order_id, at_close=False):
        raise WouldTrade(f"dry run: would {side} {quantity} x {symbol}{' at the close' * at_close}")


class DryLog(TradeLog):
    def save(self, trades):
        pass


def holdings(broker, trades: list[dict], fund_trades=()) -> str:
    """Everything in the account, shares too. The bot never sells what is not in its records, so say which."""
    ours = {t["occ_symbol"] for t in trades if t["status"] in LIVE}

    def whose(p) -> str:
        if p.occ_symbol in ours:
            return ""
        for test in FUND_TESTS:
            shares = sum(t.get("qty") or 0 for t in fund_trades if t["status"] in LIVE and t["id"].startswith(test.buy_id))
            if p.occ_symbol == test.symbol and shares and p.quantity > 0:
                extra = p.quantity - shares
                return f" ({test.name})" if extra <= 0 else f" ({test.name} {shares}, not managed by the bot {extra})"
        return " (not managed by the bot)"
    return ", ".join(f"{p.quantity} x {p.occ_symbol}{whose(p)}" for p in broker.list_positions()) or "none"


def is_on(test) -> bool:
    """Only "on" means on. Somebody who types 0 or "stop" wants it to stop."""
    return (os.environ.get(test.switch) or "on").strip().lower() in ("on", "1")


def fund_pass(test, broker, log: TradeLog) -> tuple[list[dict], list[str]]:
    """One of the two tests on funds. The option trades are done and saved by now, and whatever goes wrong
    here only comes back as text. Returns (its trades, its errors)."""
    on, word, name = is_on(test), os.environ.get(test.switch), f"{test.symbol} {test.name}"
    if not on and word.strip().lower() != "off":
        print(f"::warning title=paper trade::{test.switch} is {word!r}. Only 'on' runs the {name}, so it is off.")
    try:
        trader = test(broker, log)
        if on:
            trader.run(wait=lambda: time.sleep(3))
            return trader.rows, trader.errors
        if any(t["status"] in LIVE for t in trader.rows):
            print(f"::warning title=paper trade::The {name} has an open trade but {test.switch} is off, so nothing will sell it. "
                  f"If you sold it by hand, set its status to \"closed\" in {test.ledger}")
        return trader.rows, []
    except Exception as e:                      # off must be quiet, even with a damaged history
        return [], [f"{name}: {type(e).__name__}: {str(e)[:160]}"] if on else []


def daily_run_is_missing(today: date, calls: list) -> str | None:
    """GitHub sometimes never starts a job, and a job that never started cannot turn red. The daily run
    saves prices every session, so old prices mean it is gone, and with it every new trade. If it saved
    calls but no prices it did run, and is red itself."""
    saved = [r.get("date") or "" for r in ChainSnapshots(SNAPSHOTS)._rows()] + [c.date for c in calls]
    newest = max(saved, default="")
    if newest and sessions_since(date.fromisoformat(newest), today) > 2:        # 1 is normal, 2 is one missed day
        return f"daily-run has saved nothing since {newest}, so there are no new calls to trade. Start it by hand after the close (after 1:20 pm in California)"
    return None


def check(broker) -> None:
    """Read-only. Exercises every call a trade depends on, so a problem shows up before earnings season."""
    bad = []

    def probe(name, get, ok):
        try:
            v = get()
            good = ok(v)
        except Exception as e:
            v, good = f"{type(e).__name__}: {str(e)[:160]}", False
        print(f"CHECK {'ok  ' if good else 'FAIL'} {name}: {v}")
        if not good:
            bad.append(name)
        return v if good else None

    def atm_call(spot):
        intent = TradeIntent(underlying="SPY", direction=LONG_CALL, target_dte=35, strike_rule="ATM", signal_id="check")
        return resolve_contract(broker, intent, spot_price=spot, today=date.today(), expiry_window_days=18, monthly_first=True)

    probe("options level is 2 or higher", broker.options_level, lambda v: v >= 2)
    probe("has buying power", lambda: broker.buying_power_usd() > 0, bool)
    probe("positions in the account", lambda: holdings(broker, TradeLog(LEDGER).load(), [
        t for test in FUND_TESTS for t in dip.load(TradeLog(test.ledger))]), lambda v: True)
    probe("market clock", broker.market_is_open, lambda v: v in (True, False))
    probe("an unknown order reads as never sent", lambda: broker.find_order_by_client_id("atb-check-none"), lambda v: v is None)
    probe("our orders in the last week", lambda: len(broker.recent_orders("atb-", datetime.now(timezone.utc) - timedelta(days=7))), lambda v: True)
    spot = probe("SPY price", lambda: broker.underlying_price("SPY"), bool)
    if spot:
        probe("SPY option with price and open interest", lambda: atm_call(spot), lambda c: c and c.ask and c.open_interest is not None)
    options_work, broken = not bad, []
    for test in filter(is_on, FUND_TESTS):
        if not probe(f"{test.symbol} daily closes for the {test.name}",
                     lambda test=test: dip.describe(*test.read(broker, datetime.now(timezone.utc))), bool):
            broken.append(f"{test.symbol} {test.name}")
    if bad and options_work:
        sys.exit(f"::error::The {' and the '.join(broken)} would not work yet: {', '.join(bad)}. The option trades are not affected.")
    if bad:
        sys.exit(f"::error::Paper trading would not work yet: {', '.join(bad)}")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--execute", action="store_true")
    ap.add_argument("--check", action="store_true")
    args = ap.parse_args()

    broker = AlpacaBroker(os.environ["ALPACA_API_KEY"], os.environ["ALPACA_SECRET_KEY"], paper=True)
    if args.check:
        check(broker)
        return
    try:
        is_open = broker.market_is_open()
    except Exception as e:
        # Red is this bot's only alarm. A blip at 4 am, when there was nothing to do, must not use it up.
        now = datetime.now(timezone.utc)
        idle = now.weekday() >= 5 or not 13 <= now.hour < 21
        print(f"::{'notice' if idle else 'error'} title=paper trade::Alpaca's clock did not answer: {type(e).__name__}: {str(e)[:120]}")
        sys.exit(0 if idle else 1)
    mode = "ml" if (os.environ.get("ATB_ANALYST") or "off") == "off" else "combined"
    print(f"market open: {is_open} | trading on: {mode} | {'PAPER ORDERS ON' if args.execute else 'dry run'}")
    Log = TradeLog if args.execute else DryLog
    log = Log(LEDGER)
    if not is_open:
        print(f"nothing to do until it opens; {sum(t['status'] in LIVE for t in log.load())} trade(s) live")
        return
    trader = PaperTrader(broker if args.execute else DryBroker(broker), log, mode=mode)
    calls = []
    try:
        calls = PredictionLog("data/predictions.jsonl").load()
    except Exception as e:              # selling does not need them
        trader.errors.append(f"could not read the predictions, so not buying: {type(e).__name__}: {str(e)[:120]}")
    try:
        trader.run(calls, wait=lambda: time.sleep(20))
    except Exception as e:              # still print the summary and a readable error
        trader.errors.append(f"pass stopped early: {type(e).__name__}: {str(e)[:160]}")
    try:                                # after the orders, whatever happened to them
        trader.note_prices()
        trader.errors += filter(None, [daily_run_is_missing(trader.today, calls)])
    except Exception as e:              # only information: it must not cost the other tests their turn
        trader.errors.append(f"{type(e).__name__} after the option trades: {str(e)[:160]}")
    fund_trades = []
    for test in FUND_TESTS:             # the option trades are saved by now
        rows, problems = fund_pass(test, trader.broker, Log(test.ledger))
        fund_trades += rows
        trader.errors += problems
    try:
        print("positions in the account:", holdings(broker, trader.trades, fund_trades))
    except Exception as e:              # only information: it must not turn a good pass red
        print(f"positions in the account: could not read them: {type(e).__name__}: {str(e)[:120]}")
    print("SUMMARY", summarize(trader.trades))
    if not args.execute and any(t["status"] in LIVE for t in trader.trades + fund_trades):
        print("::warning title=paper trade::Trades are open but ATB_EXECUTE is off, so nothing will sell them.")
    for e in trader.errors:
        print(f"::{'error' if args.execute else 'notice'} title=paper trade::{e}")
    if trader.errors and args.execute:
        sys.exit(1)             # the workflow still commits the ledger, then shows red


if __name__ == "__main__":
    main()
