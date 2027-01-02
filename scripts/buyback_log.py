"""One pass of the buyback log. .github/workflows/buyback-log.yml runs it; docs/buybacks.md explains it.

    python scripts/buyback_log.py              # write down new announcements, measure old ones
    python scripts/buyback_log.py --settle     # only measure
    python scripts/buyback_log.py --universe   # build this year's list of stocks; does nothing if it is there

No orders, no trading account. It needs the Alpaca keys for prices only.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:
    from dotenv import load_dotenv
    load_dotenv()
except Exception:
    pass

from atb import buybacks as b

# Subsidiaries that file together with their listed parent. The source then names only the subsidiary.
JOINT = {"CTVA": "0000030554", "TXNM": "0000081023", "EIX": "0000092103", "CMS": "0000201533", "ETR": "0000007323",
         "ES": "0000013372", "AEE": "0000100826,0000018654", "WEC": "0000107815"}


def build_universe(year: int, path=b.UNIVERSE, prices: str | None = None) -> None:
    """The rule of the research: rank all stocks by the median daily dollar volume of the year before.
    The first 1,000 are "large", the next 2,000 "small" if they trade at least $1 million a day."""
    import pandas as pd
    import pyarrow as pa
    import pyarrow.compute as pc
    import pyarrow.parquet as pq
    src, last = b.Source("defeatbeta/yahoo-finance-data"), year - 1
    files = {Path(p).name: (p, size) for p, _, size in src.files("data/US")}

    def table(name, cols):
        return b.columns(src.open(*files[f"{name}.parquet"]), cols).to_pandas()

    if not prices:
        prices = pa.BufferReader(src.get(f"datasets/{src.repo}/resolve/{src.version}/{files['stock_prices.parquet'][0]}").content)
    f, some = pq.ParquetFile(prices), []
    for g in range(f.num_row_groups):                   # 38 million rows: keep only last year's
        t = f.read_row_group(g, columns=["symbol", "report_date", "open", "close", "volume"])
        d = t["report_date"]
        keep = pc.and_(pc.greater_equal(d, f"{last}-01-01"), pc.less_equal(d, f"{last}-12-31"))
        some.append(t.filter(keep).to_pandas().astype({"open": float, "close": float, "volume": float}))
    px = pd.concat(some, ignore_index=True)
    px = px[(px.close > 0) & (px.open > 0)]
    newest = px.report_date.max()
    if newest < f"{last}-12-28":
        raise b.Stop(f"the price file ends on {newest}, so {last} is not complete yet. Try again tomorrow")
    px["dollars"] = px.close * px.volume
    x = px.groupby("symbol").agg(dollars=("dollars", "median"), n=("close", "size"), last=("report_date", "max")).reset_index()
    x = x[(x.n >= 200) & x.symbol.isin(table("stock_tailing_eps", ["symbol"]).symbol)]       # funds report no earnings
    x = x.sort_values(["dollars", "symbol"], ascending=[False, True]).head(3000).reset_index(drop=True)
    x["group"] = ["large" if i < 1000 else "small" for i in x.index]
    x = x[(x.group == "large") | (x.dollars >= 1e6)]

    about = table("stock_profile", ["symbol", "industry", "long_business_summary"]).set_index("symbol")
    ciks = table("stock_sec_filing", ["symbol", "cik"]).drop_duplicates()
    ciks = ciks.assign(cik=ciks.cik.astype(str).str.zfill(10)).groupby("symbol").cik.agg(lambda c: ",".join(sorted(c)))
    close, lines, every = dict(list(px[px.symbol.isin(x.symbol)].groupby("symbol").close)), [], set(px.symbol)
    week = sorted(px.report_date.unique())[-5]
    for s, group, ended in zip(x.symbol, x.group, x["last"]):
        text, industry = (str(v) for v in about[["long_business_summary", "industry"]].reindex([s]).iloc[0])
        c = close[s]
        odd = (re.search(r"-(P.?|WS?|WT.?|UN?|RI?|RT)$", s) or len(s) == 5 and s[4] in "WRULMNOP" and s[:4] in every     # warrants, units
               or re.search(r"(?i)\bis an? [^.]{0,60}(closed[- ]end(ed)?|exchange[- ]traded|mutual)\b[^.]{0,40}\bfund", text[:250])
               or industry == "Shell Companies" and re.search(r"(?i)blank check|effect(ing)? a merger|special purpose acquisition", text)
               # an empty shell before its merger sits at the $10 it holds in cash
               or 9.5 <= c.median() <= 11 and c.quantile(.95) / c.quantile(.05) <= 1.12 and c.pct_change().std() < .0075)
        # Four letters and F, Y, Q or D: with few exceptions (RYAAY) not listed on an exchange, so Alpaca has no
        # price. They are foreign and file no 8-K. No price in the last week of the year: taken over or renamed.
        if group == "small" and odd or s not in ciks or re.fullmatch(r"[A-Z]{4}[FYQD]", s) or ended < week:
            continue
        lines.append(f"{s} {group} {ciks[s]}{',' + JOINT[s] if s in JOINT else ''}")
    # A bad day of the price source must not decide what we watch for a year. From 2026 to 2027, 91% stayed.
    large, old = sum(" large " in x for x in lines), {s for s, *_ in b.Universe(path).stocks} if Path(path).exists() else set()
    stayed = len(old & {x.split()[0] for x in lines})
    if large < 900 or len(lines) - large < 1500 or stayed < 0.7 * len(old):
        raise b.Stop(f"the new list of stocks looks wrong: {large} large, {len(lines) - large} small, {stayed} of {len(old)} from the old list. "
                     "The old one was kept")
    head = f"# year {year}, ranked by dollar volume, prices to {newest} (source: huggingface.co/datasets/{src.repo}). symbol, group, company numbers at the SEC"
    Path(path).write_text("\n".join([head, *lines]) + "\n")
    print(f"{path}: {len(lines)} stocks for {year}")


def main(argv=None, now: datetime | None = None, source=b.Source, bars=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--settle", action="store_true")
    ap.add_argument("--universe", action="store_true")
    ap.add_argument("--prices", help="a local copy of stock_prices.parquet, for --universe")
    a = ap.parse_args(argv)
    now = now or datetime.now(timezone.utc)
    today = now.astimezone(b.NY).date()

    def alarm(text) -> int:
        print(f"::error title=buyback log::{text}")
        return 1

    code, rows, src = 0, b.load(b.LEDGER), None
    try:
        if a.universe:
            try:
                b.Universe(year=today.year)
            except (b.Stop, FileNotFoundError):
                build_universe(today.year, prices=a.prices)
            return 0
        if not a.settle:
            uni, src = b.Universe(year=today.year), source()
            memory, parts = b.load_memory()
            try:
                filings, parts = b.new_filings(src, parts, today)
            except b.Stop:
                raise
            except Exception as e:                      # a broken file, or a column that holds something else now
                raise b.Stop(f"the source is not what it was ({type(e).__name__}: {str(e)[:150]})") from e
            new = b.log_new(rows, memory, filings, uni, now)
            # The log first: if we are stopped between the two, the next run finds the announcement in the log and
            # does not write it twice. The other way round it would be lost.
            b.save(b.LEDGER, rows)
            b.save_memory(memory, parts, today)
            print(f"{len(filings)} filings read, newest {max(parts.values())}, {len(new)} new announcements")
            for r in new:
                print(f"  new     {r['symbol']} ({r['group']}): {r['sizes'] or 'no size'}, public {r['public_at']}, against {' '.join(r['five'])}")
    except b.Stop as e:
        if a.universe:
            return alarm(e)
        # What is already in the log is measured all the same: that takes prices only.
        code, src = alarm(f"{e}. So nothing new was written down. The next run that works catches up"), None

    live = [r for r in rows if r["status"] in b.LIVE]
    keys = os.environ.get("ALPACA_API_KEY"), os.environ.get("ALPACA_SECRET_KEY")
    if live and not bars and not all(keys):
        code = alarm(f"no Alpaca keys, so no prices: {len(live)} announcements wait for their next step. What was new is written down")
    elif live:
        try:
            if not bars:
                from alpaca.data.historical.stock import StockHistoricalDataClient

                from trader_core.broker.alpaca_client import _impatient
                bars = b.alpaca_bars(_impatient(StockHistoricalDataClient(*keys)))
            for e in b.settle(rows, bars, (lambda ids: b.exact_times(src, ids)) if src else (lambda ids: {}), now):
                code = alarm(e)
        except Exception as e:                          # what is written down stays; the next run does this step again
            code = alarm(f"prices: {type(e).__name__}: {str(e)[:200]}")
        b.save(b.LEDGER, rows)
    else:
        print("no announcement is waiting for a price")
    b.write_summary(rows)
    return code


if __name__ == "__main__":
    sys.exit(main())
