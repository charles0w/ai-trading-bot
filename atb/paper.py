"""Paper trading, one pass at a time: settle orders -> close positions -> open new ones.

Runs several times a day on GitHub's throwaway machines, so nothing may live in memory or in
a local database. Two things carry state between passes: data/paper_trades.jsonl (committed)
says what we did and why, and the broker says what is really held. Each pass reconciles them.

What may trade:
  mode "ml"        the ML signal alone (used while the AI analyst is off)
  mode "combined"  only calls where the ML signal and the AI analyst agreed
Everything is one contract, bought at the ask and sold at market, so results include the spread.

A trade's life:  entering -> open -> exiting -> closed      (or entering -> not_filled)
"""

from __future__ import annotations

import json
import os
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from trader_core.config import Config
from trader_core.execution.exit_manager import ExitManager
from trader_core.execution.intent import LONG_CALL, LONG_PUT, TradeIntent
from trader_core.execution.resolver import resolve_contract
from trader_core.execution.risk import PT, US_MARKET_HOLIDAYS, RiskState, approve
from trader_core.execution.sizing import size_position

LEDGER = "data/paper_trades.jsonl"
MIN_ML_PROBABILITY = 0.55        # same bar the two-signal rule uses (signal/intersection.py)
COOLDOWN_DAYS = 45               # one trade per stock per earnings report
CLOSE_BEFORE_EXPIRY_DAYS = 5
MAX_EXIT_SPREAD = 0.25           # wider than this, a midpoint says little about what we would get
LIVE = ("entering", "open", "exiting")
DEAD_ORDER = ("canceled", "expired", "rejected", "done_for_day")


class WouldTrade(Exception):
    """Raised by the dry-run broker in place of sending an order."""


class TradeLog:
    def __init__(self, path: str | Path = LEDGER):
        self.path = Path(path)

    def load(self) -> list[dict]:
        if not self.path.exists():
            return []
        return [json.loads(x) for x in self.path.read_text().splitlines() if x.strip()]

    def save(self, trades: list[dict]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text("".join(json.dumps(t) + "\n" for t in trades))
        os.replace(tmp, self.path)          # a crash mid-write must not lose the history


def sessions_since(day: date, today: date) -> int:
    """Trading sessions after `day`, up to and including `today`."""
    n, d = 0, day
    while d < today:
        d += timedelta(days=1)
        n += d.weekday() < 5 and d not in US_MARKET_HOLIDAYS
    return n


def _buy_id(symbol: str, day: str) -> str:
    return f"atb-buy-{symbol}-{day}"            # readable, so a lost trade can be rebuilt from the broker


def _sell_id(buy_id: str, attempt: int) -> str:
    return f"{buy_id.replace('-buy-', '-sell-', 1)}-{attempt}"


def _underlying(symbol: str) -> str:
    """AAPL260918C00230000 -> AAPL. A plain stock symbol is returned as is."""
    m = re.match(r"^([A-Z.]+)\d?\d{6}[CP]\d{8}$", symbol)        # AAPL1... = adjusted by a split
    return (m.group(1) if m else symbol).replace(".", "")       # options on BRK.B are listed as BRKB


class PaperTrader:
    def __init__(self, broker, log: TradeLog, *, mode: str, cfg: Config | None = None,
                 now: datetime | None = None, say=print):
        self.broker, self.log, self.mode, self.say = broker, log, mode, say
        self.cfg = cfg or Config()
        self.now = now or datetime.now(timezone.utc)
        self.today = self.now.astimezone(PT).date()
        self.trades = log.load()
        self.errors: list[str] = []

    # ---- helpers ----

    def _stamp(self) -> str:
        return self.now.isoformat(timespec="seconds")

    def _each(self, status: str, step) -> None:
        """Run `step` on every trade in `status`. One bad symbol must not stop the others."""
        for t in [x for x in self.trades if x["status"] == status]:
            try:
                step(t)
            except WouldTrade as e:
                self.say(f"  {e}")
            except Exception as e:
                self.errors.append(f"{t['symbol']} ({status}): {type(e).__name__}: {str(e)[:120]}")
            self.log.save(self.trades)

    # ---- 1. settle what earlier passes sent ----

    def _order(self, client_id: str):
        """What became of an order we sent, or None if the broker has never heard of it.
        Looked up by our own id, so it works even when the broker's reply was lost."""
        o = self.broker.find_order_by_client_id(client_id)
        for _ in range(10):                              # someone edited it in the dashboard: follow the new one
            if o is None or o.status != "replaced" or not o.replaced_by:
                break
            o = self.broker.get_order(o.replaced_by)
        return o

    def _settle_entry(self, t: dict) -> None:
        o = self._order(t["id"])
        if o is None:
            if t["submitted_at"][:10] < self._stamp()[:10]:           # not today's: it may just be slow to appear
                t.update(status="not_filled", closed_at=self._stamp())
                self.errors.append(f"{t['symbol']}: the broker has no record of the buy (account reset?)")
            return
        done = o.status == "filled" or o.status in DEAD_ORDER
        if done and o.filled_qty and not o.avg_fill_price:
            return                                       # filled, price not reported yet: ask again next pass
        if done and o.filled_qty:
            t.update(status="open", qty=o.filled_qty, entry_price=o.avg_fill_price, entry_at=self._stamp())
            self.say(f"  bought  {t['occ_symbol']} at ${o.avg_fill_price:.2f}")
        elif done:
            t.update(status="not_filled", closed_at=self._stamp())
            self.say(f"  no fill {t['occ_symbol']} ({o.status})")

    def _close(self, t: dict, price: float | None, reason: str) -> None:
        """price None = we do not know what it sold for, so no result is invented."""
        pnl = pct = None
        if price is not None:
            pnl = round((price - t["entry_price"]) * 100 * t["qty"], 2)
            pct = round((price / t["entry_price"] - 1) * 100, 1)
        t.update(status="closed", exit_price=price, exit_reason=reason, pnl_usd=pnl, pnl_pct=pct, closed_at=self._stamp())
        result = "result unknown" if pnl is None else f"{pct:+.0f}% (${pnl:+,.0f})"
        self.say(f"  closed  {t['occ_symbol']}: {result}, {reason}")

    def _settle_exit(self, t: dict) -> None:
        o = self._order(_sell_id(t["id"], t["exit_attempts"]))
        if o is None:
            # Never arrived, or slow to appear. Same attempt number, so the next pass asks about this sell again.
            t.update(status="open", exit_attempts=t["exit_attempts"] - 1)
            self.errors.append(f"{t['symbol']}: the broker has no record of the sell, will retry")
        elif o.status == "filled" and o.avg_fill_price:
            self._close(t, o.avg_fill_price, t["exit_reason"])
        elif o.status in DEAD_ORDER:
            t.update(status="open")                      # still held: the next step tries again
            self.errors.append(f"{t['symbol']}: sell order {o.status}, will retry")

    def adopt(self) -> None:
        """Buys the broker has under our name but the ledger does not: the reply or the commit was lost."""
        known = {t["id"] for t in self.trades}
        for o in self.broker.recent_orders("atb-buy-", self.now - timedelta(days=COOLDOWN_DAYS)):
            m = re.match(r"^atb-buy-(.+)-(\d{4}-\d\d-\d\d)$", o.client_order_id)
            occ = re.match(r"^.+?(\d{6})([CP])\d{8}$", o.symbol or "")
            if o.client_order_id in known or not m or not occ:
                continue
            self.trades.append({
                "id": o.client_order_id, "prediction_id": None, "mode": self.mode, "symbol": m[1],
                "direction": "up" if occ[2] == "C" else "down", "signal_date": m[2], "conviction": None,
                "occ_symbol": o.symbol, "expiry": datetime.strptime(occ[1], "%y%m%d").date().isoformat(), "qty": 1,
                "status": "entering", "entry_order_id": o.broker_order_id, "submitted_at": f"{m[2]}T00:00:00+00:00",
                "limit_price": o.avg_fill_price or 0.0, "recovered": True})
            self.errors.append(f"{m[1]}: {o.symbol} was bought but never written down; recovered")
        self.log.save(self.trades)

    def settle(self) -> None:
        self._each("entering", self._settle_entry)
        self._each("exiting", self._settle_exit)

    # ---- 2. close what should be closed ----

    def _exit_reason(self, t: dict, price: float) -> str | None:
        return ExitManager(None, self.broker, self.cfg).evaluate(
            {"entry_price": t["entry_price"], "entry_at_utc": t["entry_at"]}, price,
            now_pt=self.now.astimezone(PT), now_utc=self.now)

    def _too_wide(self, t: dict, bid: float, ask: float | None) -> bool:
        """The bid and the ask disagree about selling, and they are too far apart to trust the middle."""
        if not ask:
            return True
        return ask - bid > MAX_EXIT_SPREAD * (bid + ask) / 2 and self._exit_reason(t, bid) != self._exit_reason(t, ask)

    def _gone(self, t: dict, held: dict) -> None:
        """The option is not in the account and we did not sell it."""
        if date.fromisoformat(t["expiry"]) < self.today:
            # Nobody bid for it last time we looked and no shares arrived: it expired worthless,
            # a real -100% that must count. Otherwise (exercised, sold by the broker) we cannot know.
            shares = any(s.replace(".", "") == _underlying(t["symbol"]) for s in held)
            self._close(t, 0.0 if t.get("last_bid") == 0 and not shares else None, "expired")
        elif "missing_since" not in t:
            t["missing_since"] = self._stamp()[:10]
            self.errors.append(f"{t['symbol']}: {t['occ_symbol']} is not at the broker; checking again next session")
            return
        elif t["missing_since"] == self._stamp()[:10]:
            self.say(f"  missing {t['occ_symbol']}: still not at the broker")
            return
        else:
            self._close(t, None, "not_at_broker")
        if t["pnl_usd"] is None:
            self.errors.append(f"{t['symbol']}: {t['occ_symbol']} left the account and we do not know its price. "
                               "If a stock split renamed it, close the renamed option by hand")

    def _maybe_exit(self, t: dict, held: dict) -> None:
        # First: did an earlier pass already sell it and lose the reply? That looks just like a vanished position.
        attempt = t.get("exit_attempts", 0) + 1
        cid = _sell_id(t["id"], attempt)
        if self._order(cid):
            t.update(status="exiting", exit_reason=t.get("exit_reason") or "recovered", exit_attempts=attempt)
            return
        if t["occ_symbol"] not in held:
            self._gone(t, held)
            return
        t.pop("missing_since", None)
        bid, ask = self.broker.get_option_quote(t["occ_symbol"])
        t["last_bid"] = bid or 0                          # what it would really sell for
        t["last_ask"] = ask                               # with the bid: what selling costs. Alpaca keeps no old quotes
        if not bid:
            self.say(f"  hold    {t['occ_symbol']}: nobody is bidding, so it cannot be sold")
            return
        mark = (bid + ask) / 2 if ask else bid
        reason = self._exit_reason(t, mark)
        if (date.fromisoformat(t["expiry"]) - self.today).days <= CLOSE_BEFORE_EXPIRY_DAYS:
            reason = reason or "near_expiry"              # out of time: sell at whatever is bid
        elif reason and self._exit_reason(t, t["entry_price"]) is None and self._too_wide(t, bid, ask):
            self.say(f"  hold    {t['occ_symbol']}: quote {bid:.2f} / {ask or 0:.2f} is too wide to judge")
            return
        if reason is None:
            self.say(f"  hold    {t['occ_symbol']}: {(mark / t['entry_price'] - 1) * 100:+.0f}%")
            return
        t.update(exit_reason=reason, sell_sent_at=self._stamp())        # survives a lost reply
        self.broker.place_order(contract=held[t["occ_symbol"]], side="sell", quantity=t["qty"],
                                order_type="market", client_order_id=cid)
        # Count the attempt only once the order exists. If sending fails half way, the next pass
        # asks for the same id and finds the order instead of selling twice.
        t.update(status="exiting", exit_attempts=attempt)

    def close_positions(self) -> None:
        if not any(t["status"] == "open" for t in self.trades):
            return
        held = {p.occ_symbol: p for p in self.broker.list_positions()}      # if this fails, close nothing
        self._each("open", lambda t: self._maybe_exit(t, held))

    # ---- 3. open new ones ----

    def candidates(self, predictions: list) -> list:
        """Fresh calls for this mode, best first, one per stock."""
        fresh = [p for p in predictions
                 if p.meta.get("component") == self.mode and p.direction in ("up", "down")
                 and (self.mode != "ml" or (p.conviction or 0) >= MIN_ML_PROBABILITY)
                 and sessions_since(date.fromisoformat(p.date), self.today) <= 1]
        out, seen = [], set()
        for p in sorted(fresh, key=lambda p: (p.date, p.conviction or 0), reverse=True):
            if p.symbol not in seen:
                seen.add(p.symbol)
                out.append(p)
        return out

    def _blocked(self, p, held: set[str]) -> str | None:
        if _underlying(p.symbol) in held:
            return "already held"
        for t in self.trades:
            if t["symbol"] != p.symbol:
                continue
            if t["status"] in LIVE:
                return "already trading it"
            if t["status"] == "not_filled":
                if t["submitted_at"][:10] == self._stamp()[:10]:
                    return "tried today"
            elif (self.today - date.fromisoformat(t["signal_date"])).days < COOLDOWN_DAYS:
                return "already traded this report"
        return None

    def _try_entry(self, p) -> str:
        quote = self.broker.underlying_price(p.symbol)
        spot = quote or p.entry_ref
        intent = TradeIntent(underlying=p.symbol, direction=LONG_CALL if p.direction == "up" else LONG_PUT,
                             target_dte=35, strike_rule="ATM", signal_id=p.id, price_ref=None,
                             conviction=p.conviction or 0.0, meta={})
        # Monthly expiries: in the bot's own snapshots 96% of them pass the two liquidity checks
        # below, against 45% of weeklies. One is always 18 to 52 days away.
        c = resolve_contract(self.broker, intent, spot_price=spot, today=self.today,
                             expiry_window_days=18, monthly_first=True)
        if c is None:
            return "no contract listed"
        if c.spread_pct is None:
            return "no two-sided quote"
        if c.open_interest is None:
            return "open interest unknown"
        live = [t for t in self.trades if t["status"] in LIVE]
        exposure = sum((t.get("entry_price") or t["limit_price"]) * 100 * t["qty"] for t in live)
        # What closed today, plus what this pass has just sent to be sold at a loss: that is not booked yet.
        today_pnl = sum(t.get("pnl_usd") or 0 for t in self.trades if (t.get("closed_at") or "")[:10] == self._stamp()[:10])
        today_pnl += sum(min(0.0, t["last_bid"] - t["entry_price"]) * 100 * t["qty"]
                         for t in live if t["status"] == "exiting" and "last_bid" in t)
        ok, why = approve(
            state=RiskState(daily_realized_pnl_usd=today_pnl), now_pt=self.now.astimezone(PT),
            open_position_count=len(live), open_exposure_usd=exposure,
            config_trading_account=self.cfg.trading_account, config_market=self.cfg.market,
            signal_age_seconds=0, spread_pct=c.spread_pct, open_interest=c.open_interest)
        if not ok:
            detail = {"spread_too_wide": f" ({c.spread_pct:.0f}%)", "open_interest_too_low": f" ({c.open_interest})"}
            return why + detail.get(why, "")
        sz = size_position(
            premium_per_share=c.ask, sizing_mode=self.cfg.sizing.mode,
            max_per_trade_usd=self.cfg.trading_account.max_per_trade_usd,
            max_premium_per_contract=self.cfg.sizing.max_premium_per_contract,
            max_capital_usd=self.cfg.trading_account.max_capital_usd,
            current_open_exposure_usd=exposure, broker_buying_power_usd=self.broker.buying_power_usd())
        if sz.contracts == 0:
            return sz.reason
        # One id per stock per day: the broker refuses a repeat, and adopt() can find this order
        # again if we never get to write it down.
        cid = _buy_id(p.symbol, self._stamp()[:10])
        o = self.broker.place_order(
            contract=c, side="buy", quantity=sz.contracts, order_type="limit", limit_price=c.ask, client_order_id=cid)
        self.trades.append({
            "id": cid, "prediction_id": p.id, "mode": self.mode, "symbol": p.symbol, "direction": p.direction,
            "signal_date": p.date, "conviction": p.conviction, "occ_symbol": c.occ_symbol,
            "expiry": c.expiry.isoformat(), "qty": sz.contracts, "status": "entering",
            "entry_order_id": o.broker_order_id, "submitted_at": self._stamp(), "limit_price": c.ask,
            "entry_bid": c.bid, "entry_ask": c.ask, "entry_spread_pct": round(c.spread_pct, 1),
            "open_interest": c.open_interest, "spot_at_entry": quote})
        self.log.save(self.trades)
        return f"ORDER buy {sz.contracts} x {c.occ_symbol} at ${c.ask:.2f} (spread {c.spread_pct:.0f}%)"

    def open_positions(self, predictions: list) -> None:
        todo = self.candidates(predictions)
        if not todo:
            self.say("  no fresh calls strong enough to trade")
            return
        held = {_underlying(p.occ_symbol) for p in self.broker.list_positions()}
        for p in todo:
            try:
                out = self._blocked(p, held) or self._try_entry(p)
            except WouldTrade as e:
                out = str(e)
            except Exception as e:
                out = f"error {type(e).__name__}: {str(e)[:120]}"
                self.errors.append(f"{p.symbol}: {out}")
            self.say(f"  {p.symbol:6} {p.direction:4} {p.conviction or 0:.2f}  {out}")

    def run(self, predictions: list, *, wait=lambda: None) -> None:
        may_buy = True
        try:
            self.adopt()
        except Exception as e:
            # Selling what we know about does not need this list. Buying does: without it we could
            # buy a stock we already bought and failed to write down.
            may_buy = False
            self.errors.append(f"could not look for lost buys, so not buying: {type(e).__name__}: {str(e)[:120]}")
        self.settle()
        self.close_positions()
        if may_buy:
            self.open_positions(predictions)
        if any(t["status"] in ("entering", "exiting") for t in self.trades):
            wait()                       # give marketable orders a moment, then record the fills
            self.settle()

    # ---- 4. for the weekly report: what the stock and the market did ----

    def note_prices(self) -> None:
        """SPY's price for trades opened in this pass, the stock's and SPY's for trades closed in it.
        Call it last: every order is sent and saved by then, so a lookup that fails leaves a gap in
        the report and nothing else. Gaps are not filled later, when the price would be wrong.
        A close with no known result gets none: after a stock split the price would look like a crash.
        Nor does a sell from an earlier day that this pass only found out about: the stock has moved since."""
        opened = [t for t in self.trades if t["submitted_at"] == self._stamp()]
        closed = [t for t in self.trades if t.get("closed_at") == self._stamp() and t.get("pnl_usd") is not None
                  and (t["exit_reason"] == "expired" or t.get("sell_sent_at", "")[:10] == self._stamp()[:10])]
        if not opened and not closed:
            return
        spy = self.broker.underlying_price("SPY")       # None if the lookup fails
        for t in opened:
            t["spy_at_entry"] = spy
        for t in closed:
            t.update(spot_at_exit=self.broker.underlying_price(t["symbol"]), spy_at_exit=spy)
        self.log.save(self.trades)


def summarize(trades: list[dict]) -> dict:
    done = [t for t in trades if t["status"] == "closed" and t.get("pnl_usd") is not None]
    cost = sum(t["entry_price"] * 100 * t["qty"] for t in done)
    held = [t for t in trades if t["status"] in ("open", "exiting") and t.get("last_bid") is not None]
    return {
        # What open trades would lose or make if sold at today's bid. Without it, losers that
        # nobody will buy stay out of sight until they expire.
        "open_pnl_usd": round(sum((t["last_bid"] - t["entry_price"]) * 100 * t["qty"] for t in held), 2),
        "open": sum(t["status"] in LIVE for t in trades), "closed": len(done),
        "no_result": sum(t["status"] == "closed" and t.get("pnl_usd") is None for t in trades),
        "not_filled": sum(t["status"] == "not_filled" for t in trades),
        "winners": sum(t["pnl_usd"] > 0 for t in done),
        "pnl_usd": round(sum(t["pnl_usd"] for t in done), 2),
        "return_on_cost_pct": round(100 * sum(t["pnl_usd"] for t in done) / cost, 1) if cost else None,
        "calls": sum(t["direction"] == "up" for t in done), "puts": sum(t["direction"] == "down" for t in done),
    }
