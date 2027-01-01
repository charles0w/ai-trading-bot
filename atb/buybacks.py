"""Buyback log: write down every new share buyback the day we see it, and measure it 60 sessions later.

Paper only, and not even paper orders: this file never talks to the trading account. Why it exists and
how to read it: docs/buybacks.md. Two files carry state between runs, both committed:
  data/buybacks.jsonl         one line per announcement
  data/buyback_memory.jsonl   what each company already said (an old plan is repeated in every results
                              release), and which files of the source we have looked at

An announcement's life:  waiting (for the next open) -> open -> closed after 60 sessions   (or -> skipped, lost)
"""

from __future__ import annotations

import io
import json
import os
import random
import re
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from statistics import mean, stdev
from zoneinfo import ZoneInfo

from atb.paper import sessions_since
from trader_core.execution.risk import US_MARKET_HOLIDAYS

LEDGER, MEMORY = "data/buybacks.jsonl", "data/buyback_memory.jsonl"
UNIVERSE, SUMMARY = "data/buyback_universe.txt", "evals/buybacks.md"
NY = ZoneInfo("America/New_York")
START = datetime(2026, 12, 31, 16, 0, tzinfo=NY)      # the research has seen everything before this
HOLD, PEERS, MIN_PRICE = 60, 5, 5.0
COST = {"large": 0.10, "small": 0.30}                 # percent, buying and selling together
LIVE = ("waiting", "open")
PATIENCE = 5                                          # sessions we keep asking for a price that is missing
LAST_MONTH, READ_ON = "2030-12", "15 April 2031"      # of the one number that counts; docs/buybacks.md says why


class Stop(Exception):
    """Something outside is wrong. Nothing was changed; the message says what and why."""


# ---- 1. what the text says. Copied from the research (features/build_eightk.py) without any change in
# what it does: with other rules this would be a test of something else. Do not tidy up. ----

BUY = re.compile(r're-?purchas|buy-?\s?backs?\b|buying back', re.I)
DIV = re.compile(r'dividend|distribution', re.I)      # not used for the flag, but it counts towards the 25 sentences
AUT = re.compile(r'authori[sz]|approv|program|plan\b|announc|increas|expand|new\b|additional', re.I)
UP = re.compile(r'increas|rais|hik|boost|higher|initiat|declar', re.I)
KEY = re.compile(r'purchas|buy-?\s?back|buying back|dividend|distribution', re.I)
CUT = re.compile(r'[.!?;]["”)]*\s+(?=[A-Z"“•(])|\n\s*\n')
MON = {m: i+1 for i, m in enumerate('jan feb mar apr may jun jul aug sep oct nov dec'.split())}
WHEN = re.compile(r'\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+(?:\d{1,2},?\s+)?(?:of\s+)?(20\d\d)|\b(20\d\d)\b', re.I)
SHARE = re.compile(r'\b(shares?|stock|equity|units?|ADSs?|buy-?\s?backs?)\b', re.I)
NEWBUY = re.compile(r"(authori[sz]ed|approved|announced|adopted|authori[sz]es|approves|announces|authori[sz]ation (of|for|to)|increased?|expand(ed|s)?|establish(ed|es)|initiat(ed|es)).{0,160}?(re-?purchase|buy-?\s?back)|"
                    r"(re-?purchase|buy-?\s?back).{0,80}?(authori[sz]ation|program|plan).{0,80}?(was|has been|by) (increased|expanded|approved|authori[sz]ed|an additional)|new .{0,60}(re-?purchase|buy-?\s?back) (authori|program|plan)", re.I)
SIZE = re.compile(r"\$\s?[\d.,]+\s?(million|billion|[mb]n?\b)|[\d.,]+ (million )?(additional )?(shares|common|ordinary)|[\d.]+\s?(%|percent)|up to", re.I)
OLDBUY = re.compile(r"remain(s|ing|ed)|previous(ly)?|prior (authori|program)|pursuant to|under (the|its|our|this|a|an|that) |since |to date|cumulative|during the (first|second|third|fourth|quarter|year|three|six|nine|twelve)|as of |forward-looking|may be|notes?\b|debentures?|preferred|factors|settle|average price|accelerated|"
                    r"repurchased|expire|expense|net income|EPS\b|revenue|net sales|proceeds|offering|Australia|ASX", re.I)
UNIT = dict(m=1e6, mm=1e6, mn=1e6, million=1e6, b=1e9, bn=1e9, billion=1e9)
MONEY = re.compile(r"\$\s?([\d,]*\.?\d+)\s?(million|billion|mm|mn|bn|m|b)?\b", re.I)
COUNT = re.compile(r"([\d,]*\.?\d+)\s?(million|billion)?\s(?:additional |outstanding |of its |common |ordinary )*(?:shares|units)", re.I)


def sentences(t: str) -> list[str]:
    """Sentences on a buyback or a payout. Only the text around a key word is split, which makes this quick."""
    out = []; done = 0
    for m in KEY.finditer(t):
        if m.start() < done: continue
        lo = max(done, m.start()-900); c = [x.end() for x in CUT.finditer(t, lo, m.start())]; a = c[-1] if c else lo
        e = CUT.search(t, m.end(), m.end()+900); z = e.start()+1 if e else m.end()+900; done = z
        s = re.sub(r'\s+', ' ', t[a:z]).strip()
        if (BUY.search(s) and AUT.search(s)) or (DIV.search(s) and UP.search(s)): out.append(s)
        if len(out) == 25: break
    return out


def stale(s: str, filed: date, days: int = 50) -> bool:
    """The sentence dates the decision itself to more than `days` before the filing."""
    for m in WHEN.finditer(s):
        if m.group(1):
            if date(int(m.group(2)), MON[m.group(1)[:3].lower()], 28) < filed-timedelta(days): return True
        elif int(m.group(3)) < filed.year: return True
    return False


def amount(x: str, u: str) -> float:
    x = x.replace(',', ''); return float(x)*UNIT.get((u or '').lower(), 1)


def news(sents: str, filed: date) -> str | None:
    """A new or larger buyback: None, or the sizes named ('' when none is), from the sentences of one document."""
    buy = None
    for s in (sents or '').split('\n'):
        if len(s) > 900 or s.count('|') > 8: continue
        if NEWBUY.search(s) and re.search(r'authori|program|plan|board', s, re.I) and SIZE.search(s) and SHARE.search(s) and not OLDBUY.search(s) and not stale(s, filed):
            z = [f'${amount(*m):.0f}' for m in MONEY.findall(s)]+[f'{amount(*m):.0f}' for m in COUNT.findall(s)]
            buy = (buy or '')+''.join(x+' ' for x in z if float(x.strip('$')) >= 1e5)
    return buy


def is_new(sizes: str, now: int, seen: dict) -> bool:
    """Results releases repeat old news. New = a size not named in the last 400 days (or, with no size, nothing
    similar for 100 days), and nothing counted in the last 30 days. `seen` is the company's memory, updated here."""
    z = sizes.split(); fresh = any(now-seen.get(x, -999) > 400 for x in z) if z else now-seen.get('any', -999) > 100
    fresh &= now-seen.get('hit', -999) > 30; seen.update({x: now for x in z}, any=now)
    if fresh: seen['hit'] = now
    return fresh


def flag(texts: list[str], filed: date) -> str | None:
    """One filing: its main document and its EX-99 exhibits, the first 45,000 characters of each.

    The research read texts with an empty line around every headline. This source puts a single line break there,
    and then sentences() glues "Announces $1 Billion Share Repurchase Program" to the line on net income below it,
    which rules both out. So line breaks are doubled first, except where the next line goes on with a small letter
    or a bracket: some documents break their lines in the middle of a sentence."""
    found = [news('\n'.join(sentences(re.sub(r'\n(?![a-z(])', '\n\n', t[:45000]))), filed) for t in texts]
    return None if all(x is None for x in found) else ''.join(x or '' for x in found)


def day_number(public_at: datetime) -> int:
    """The research counts days on its own calendar: the last session before the first open at which the
    filing was public for 30 minutes."""
    t = public_at.astimezone(NY)
    d = t.date() + timedelta(days=t.time().replace(microsecond=0) > time(9))
    while True:
        d -= timedelta(days=1)
        if d.weekday() < 5 and d not in US_MARKET_HOLIDAYS:
            return (d - date(1970, 1, 1)).days


# ---- 2. the source: ready-made tables on huggingface.co, so that nobody has to ask the SEC itself ----

class Remote(io.RawIOBase):
    """A file on the server, read piece by piece: of a parquet file we only need some columns."""

    def __init__(self, piece, size: int):
        self.piece, self.size, self.at = piece, size, 0

    def readable(self): return True
    def seekable(self): return True
    def tell(self): return self.at

    def seek(self, n, whence=0):
        self.at = n + (0, self.at, self.size)[whence]
        return self.at

    def readinto(self, b):
        n = min(len(b), self.size - self.at)
        if n > 0:
            b[:n] = self.piece(self.at, self.at + n - 1)
            self.at += n
        return max(n, 0)


class Source:
    """One dataset on huggingface.co, held at one version so that an update cannot mix old and new files."""

    def __init__(self, repo: str = "ZipLime/sec-8k-events"):
        import requests
        from requests.adapters import HTTPAdapter
        from urllib3.util import Retry
        self.repo, self.http, self._error = repo, requests.Session(), requests.RequestException
        self.http.mount("https://", HTTPAdapter(max_retries=Retry(
            5, backoff_factor=2, status_forcelist=(429, 500, 502, 503, 504))))
        self.version = self.get(f"api/datasets/{repo}").json().get("sha")

    def get(self, url: str, **headers):
        try:
            r = self.http.get(url if "://" in url else f"https://huggingface.co/{url}", headers=headers, timeout=60)
            r.raise_for_status()
            return r
        except (self._error, ValueError) as e:
            raise Stop(f"cannot read {self.repo} on huggingface.co ({type(e).__name__}: {str(e)[:120]})") from e

    def files(self, folder: str) -> list[tuple[str, str, int]]:
        """(path, id of the contents, size). The id changes when the contents do, whatever the file is called."""
        out, url = [], f"api/datasets/{self.repo}/tree/{self.version}/{folder}"
        while url:
            r = self.get(url)
            out += [(f["path"], f["oid"][:16], f["size"]) for f in r.json() if f["path"].endswith(".parquet")]
            url = r.links.get("next", {}).get("url")
        return out

    def open(self, path: str, size: int):
        import pyarrow.parquet as pq

        def piece(a, b):
            r = self.get(f"datasets/{self.repo}/resolve/{self.version}/{path}", Range=f"bytes={a}-{b}")
            if r.status_code != 206 or len(r.content) != b - a + 1:
                raise Stop(f"huggingface.co sent something else than the piece of {path} we asked for")
            return r.content
        return pq.ParquetFile(Remote(piece, size))


def columns(f, names: list[str]):
    missing = set(names) - set(f.schema_arrow.names)
    if missing:
        raise Stop(f"the source has changed its columns: {', '.join(sorted(missing))} missing")
    return f.read(columns=names)


DOC = ["accession_no", "cik", "document_type", "accepted_at", "knowledge_date", "url", "text"]
EXH = ["accession_no", "exhibit_id", "exhibit_type", "accepted_at", "text"]


def new_filings(src, parts: dict[str, str], today: date, say=print) -> tuple[list[dict], dict[str, str]]:
    """(filings since the last run and a few days before it, what to remember about the source's files).

    Each update of the source adds one small file per folder, but files were also rewritten and renumbered
    before. So names mean nothing here: we look at the newest filing in each file we do not know yet, and read
    the files that reach into the time since the last run. A file we never saw may fill an old gap, so for those
    we go back further. Reading a filing twice does no harm."""
    import pyarrow.compute as pc
    listing = {folder: src.files(f"data/{folder}") for folder in ("documents", "exhibits")}
    # The last run ended where the folder that is further behind ended. If one of them pauses and goes on later,
    # we still need the files of the other one from the time in between.
    start = max(parts.values(), default=str(START.date()))
    last = date.fromisoformat(min(max((parts[oid] for _, oid, _ in files if parts.get(oid)), default=start)
                                  for files in listing.values()))
    now, todo = {}, {folder: [] for folder in listing}
    for folder, files in listing.items():
        for path, oid, size in files:
            if oid not in parts:
                top = pc.max(columns(src.open(path, size), ["accepted_at"])[0]).as_py()
                # Not later than today: one filing with a wrong year would make all later files look old.
                now[oid] = str(min(top.astimezone(NY).date(), today)) if top else ""
            else:
                now[oid] = parts[oid]
            if now[oid] >= str(last - timedelta(days=3 if oid in parts else 45)):
                todo[folder].append((path, size))
        # Six days, because after Christmas the newest filing is five days old and nothing is wrong.
        newest = max((now[oid] for _, oid, _ in files), default="")
        if not newest or (today - date.fromisoformat(newest)).days > 6:
            raise Stop(f"the source has had nothing new in its {folder} since {newest or 'the beginning'}")
    if sum(size for x in todo.values() for _, size in x) > 1e9:
        raise Stop("the source is stored in a new way: one run would have to download more than 1 GB")

    filings, broken = {}, set()
    for path, size in todo["documents"]:
        for r in columns(src.open(path, size), DOC).to_pylist():
            if all(r[k] for k in DOC[:5]):
                filings[r["accession_no"]] = r | {"texts": {"": r["text"]} if r["text"] else {}}
            else:
                broken.add(r["accession_no"])
    if broken:                                          # a few must not stop the log, and nobody can repair them
        say(f"::warning title=buyback log::{len(broken)} filings without a time, form or company were left out: {sorted(map(str, broken))[:5]}")
    if 2 * (len(broken) + sum(not r["texts"] for r in filings.values())) > len(filings) + len(broken):
        raise Stop("most filings in the source have no text, time, form or company")
    for path, size in todo["exhibits"]:
        t = columns(src.open(path, size), EXH)
        for r in t.filter(pc.starts_with(t["exhibit_type"], "EX-99")).to_pylist():
            if r["text"] and r["accession_no"] in filings:
                filings[r["accession_no"]]["texts"][r["exhibit_id"]] = r["text"]
    # Most of the news is in press releases. On every day of 2026 at least one filing in 20 had one.
    days = {}
    for r in filings.values():
        days.setdefault(r["accepted_at"].astimezone(NY).date(), []).append(any(r["texts"].keys() - {""}))
    for d, has in days.items():
        if d >= last - timedelta(days=3) and len(has) >= 100 and not any(has):
            raise Stop(f"none of the {len(has)} filings of {d} in the source has a press release")
    return list(filings.values()), now


def exact_times(src, ids: list[str]) -> dict[str, tuple[datetime, datetime]]:
    """When the SEC accepted these filings, and when they were public, as far as that is certain. Otherwise the
    source guesses, often 4 or 5 hours too late. A day or two after the filing about three in four are certain."""
    import pyarrow as pa
    import pyarrow.compute as pc
    out = {}
    for path, _, size in src.files("data/filings") if ids else ():
        f = src.open(path, size)
        s = f.metadata.row_group(0).column(f.schema_arrow.names.index("accession_no")).statistics
        if f.num_row_groups == 1 and s and not any(s.min <= i <= s.max for i in ids):
            continue
        t = columns(f, ["accession_no", "accepted_at", "knowledge_date", "acceptance_zone_basis"])
        for r in t.filter(pc.is_in(t["accession_no"], pa.array(ids))).to_pylist():
            if r["acceptance_zone_basis"] == "edgar_feed_stated_offset":
                out[r["accession_no"]] = (r["accepted_at"], r["knowledge_date"])
    return out


# ---- 3. the files ----

def load(path) -> list[dict]:
    p = Path(path)
    return [json.loads(x) for x in p.read_text().splitlines() if x.strip()] if p.exists() else []


def save(path, rows: list[dict]) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text("".join(json.dumps(r) + "\n" for r in rows))
    os.replace(tmp, p)                                  # a crash mid-write must not lose the history


def load_memory(path=MEMORY) -> tuple[dict, dict]:
    """(company -> what it said and on which day, file of the source -> its newest filing)"""
    rows = load(path)
    return {r["cik"]: r["seen"] for r in rows if "cik" in r}, {r["file"]: r["newest"] for r in rows if "file" in r}


def save_memory(memory: dict, parts: dict, today: date, path=MEMORY) -> None:
    old = (today - date(1970, 1, 1)).days - 430         # is_new() looks back 400 days
    kept = {c: {k: d for k, d in seen.items() if d > old} for c, seen in memory.items()}
    save(path, [{"cik": c, "seen": kept[c]} for c in sorted(kept) if kept[c]]
         + [{"file": f, "newest": d} for f, d in sorted(parts.items(), key=lambda x: (x[1], x[0]))])


class Universe:
    """The stocks that count this year. File: one header line, then "symbol group cik[,cik]", most traded first."""

    def __init__(self, path=UNIVERSE, year: int = 0):
        head, *lines = Path(path).read_text().splitlines()
        self.year, self.listed = int(re.search(r"year (\d{4})", head)[1]), re.search(r"prices to (\S+)", head)[1]
        if year and self.year != year:
            raise Stop(f"the list of stocks ({path}) is for {self.year}. Build the one for {year}: "
                       "python scripts/buyback_log.py --universe (about 480 MB, a few minutes)")
        self.stocks, self.company = [], {}
        for symbol, group, ciks in map(str.split, lines):
            self.stocks.append((symbol, group, ciks.split(",")[0]))
            for c in ciks.split(","):                   # two share classes: the more traded one stands for the company
                self.company.setdefault(c, self.stocks[-1])


# ---- 4. write down what is new ----

def log_new(rows: list[dict], memory: dict, filings: list[dict], uni: Universe, seen_at: datetime) -> list[dict]:
    """Adds the new announcements to `rows` and returns them."""
    known, new = {r["id"] for r in rows}, []
    for f in sorted(filings, key=lambda f: (f["knowledge_date"], f["accession_no"])):
        if f["document_type"] != "8-K":                 # corrections (8-K/A) are not news
            continue
        sizes = flag(list(f["texts"].values()), f["accepted_at"].astimezone(NY).date())
        if sizes is None:
            continue
        symbol, group, key = uni.company.get(f["cik"], (None, None, f["cik"]))
        # Remember it for every company, also those outside the list: they may be on next year's.
        before = dict(seen := memory.setdefault(key, {}))
        fresh = is_new(sizes, day_number(f["knowledge_date"]), seen)
        seen.update({k: d for k, d in before.items() if d > seen[k]})       # an older filing that arrives late
        if fresh and symbol and f["accepted_at"] > START and f["accession_no"] not in known:
            new.append({"id": f["accession_no"], "symbol": symbol, "group": group, "cik": key,
                        "sizes": " ".join(dict.fromkeys(sizes.split())), "accepted_at": iso(f["accepted_at"]),
                        "public_at": iso(f["knowledge_date"]), "seen_at": iso(seen_at), "status": "waiting",
                        "listed": uni.listed, "url": f["url"]})
            known.add(f["accession_no"])
    rows += new
    today = seen_at.astimezone(NY).date()
    busy = {r["cik"] for r in rows if sessions_since(at(r["seen_at"]).astimezone(NY).date(), today) <= HOLD}
    for r in new:
        pool = sorted(s for s, g, c in uni.stocks if g == r["group"] and c not in busy)
        r["five"] = random.Random(r["id"]).sample(pool, PEERS)      # the same id always draws the same five
    return new


def iso(t: datetime) -> str:
    return t.astimezone(timezone.utc).isoformat(timespec="seconds")


def at(s: str) -> datetime:
    return datetime.fromisoformat(s)


# ---- 5. prices ----

def alpaca_bars(client):
    """bars(symbols, first day, "raw" or "all", day on which these were their names) -> {symbol: {day: (open, close)}}.
    "all" = adjusted for splits and dividends. The day lets Alpaca follow a company that changed its ticker."""
    from alpaca.common.exceptions import APIError
    from alpaca.data.enums import Adjustment, DataFeed
    from alpaca.data.requests import StockBarsRequest
    from alpaca.data.timeframe import TimeFrame

    def bars(symbols, first: date, adjustment: str, listed: str) -> dict:
        names, out = {s.replace("-", "."): s for s in symbols}, {}           # BRK-B is BRK.B at Alpaca
        todo = [sorted(names)[i:i + 100] for i in range(0, len(names), 100)]
        while todo:
            some = todo.pop()
            try:
                # SIP = all exchanges, so the official open. A free account may not see its last 15 minutes.
                got = client.get_stock_bars(StockBarsRequest(
                    symbol_or_symbols=some, timeframe=TimeFrame.Day, start=datetime.combine(first, time(), NY),
                    end=datetime.now(timezone.utc) - timedelta(minutes=16), adjustment=Adjustment(adjustment),
                    feed=DataFeed.SIP, asof=listed)).data
            except APIError as e:
                if e.status_code not in (400, 422):
                    raise
                if len(some) > 1:                       # one name it does not know spoils the whole request
                    todo += [some[::2], some[1::2]]
                continue
            for s, bs in got.items():                   # a daily bar is stamped midnight in New York
                out[names.get(s, s)] = {b.timestamp.astimezone(NY).date(): (float(b.open), float(b.close)) for b in bs}
        return out
    return bars


def growth(b: dict, first: date, last: date) -> tuple[float, date | None]:
    """(percent from open to open, None), or up to the last close if the stock stopped trading, and when."""
    if last in b:
        return 100 * (b[last][0] / b[first][0] - 1), None
    end = max(d for d in b if d < last)
    return 100 * (b[end][1] / b[first][0] - 1), end


def settle(rows: list[dict], bars, exact, now: datetime, say=print) -> list[str]:
    """Waiting -> open once the first open after seen_at is history, open -> closed 60 sessions later.
    Which days had a session is read from SPY's prices, so no calendar can be wrong and no run can be late.
    One bad night at Alpaca must not cost an announcement: while a price is missing we ask again for PATIENCE
    sessions (the days of entry and exit stay the same), and only then go on without it."""
    today, errors = now.astimezone(NY).date(), []
    for listed in sorted({r["listed"] for r in rows if r["status"] in LIVE}):       # one list of names per year
        mine = [r for r in rows if r["status"] in LIVE and r["listed"] == listed]
        since = min(at(r[k]).astimezone(NY).date() for r in mine for k in ("public_at", "seen_at"))
        days = sorted(d for d in bars(["SPY"], since - timedelta(days=10), "raw", listed).get("SPY", {}) if d < today)
        if not days:
            raise ValueError("Alpaca sent no prices for SPY")

        def first_open(t: datetime, wait: timedelta) -> date | None:
            return next((d for d in days if datetime.combine(d, time(9, 30), NY) - wait >= t), None)

        def ask(symbols: set, first: date, adjustment: str) -> dict:
            """Nothing if most stocks are missing: then the fault is not theirs, and nobody may be given up. (Late in
            the year two of six can really be gone: the list of stocks is from January.)"""
            got = bars(symbols, first, adjustment, listed)
            if 2 * len(symbols - set(got)) > len(symbols):
                errors.append(f"Alpaca sent prices for only {len(symbols & set(got))} of {len(symbols)} stocks; trying again next time")
                return {}
            return got

        def too_early(r: dict, missing: list, d: date) -> bool:
            wait = bool(missing) and sum(x > d for x in days) < PATIENCE
            if wait:
                say(f"  {r['symbol']}: no price for {' '.join(missing)} on {d} yet; asking again next time")
            return wait

        entering = [(r, d) for r in mine if r["status"] == "waiting"
                    and (d := first_open(at(r["seen_at"]) + timedelta(seconds=1), timedelta(0)))]
        if entering:
            try:
                times = exact([r["id"] for r, _ in entering])
            except Stop as e:                           # only needed to show what being late costs
                errors.append(f"{e}. So it stays unknown what being late costs for {len(entering)} announcements")
                times = {}
            raw = ask({s for r, _ in entering for s in (r["symbol"], *r["five"])}, min(d for _, d in entering), "raw")
            for r, d in entering if raw else ():
                price = {s: raw.get(s, {}).get(d, (0,))[0] for s in (r["symbol"], *r["five"])}
                if too_early(r, [s for s in price if not price[s]], d):
                    continue
                if r["id"] in times:
                    r["accepted_at"], r["public_at"] = map(iso, times[r["id"]])
                    r["time_certain"] = True
                r.update(entry_day=str(d), entry_price=price[r["symbol"]],
                         five=[s for s in r["five"] if price[s] >= MIN_PRICE], drawn=r["five"])
                why = ("no price on the day of the entry" if not r["entry_price"] else "under $5" if r["entry_price"] < MIN_PRICE
                       else "none of the five had a price of $5" if not r["five"] else "")
                r.update(status="skipped", why=why) if why else r.update(status="open")
                say(f"  {r['status']:8}{r['symbol']} on {d} at ${r['entry_price']:.2f} {why}")

        # The research bought at the first open 30 minutes after the filing. What we lost by being later is its
        # result minus ours. Only where the time of the filing is certain.
        leaving = [(r, date.fromisoformat(r["entry_day"]), first_open(at(r["public_at"]), timedelta(minutes=30)), days[i])
                   for r in mine if r["status"] == "open"
                   and (i := days.index(date.fromisoformat(r["entry_day"])) + HOLD) < len(days)]
        if leaving:
            adj = ask({s for r, *_ in leaving for s in (r["symbol"], *r["five"], "SPY")},
                      min(min(a, early) for _, a, early, _ in leaving), "all")
        for r, a, early, z in leaving if leaving and adj else ():
            six = (r["symbol"], *r["five"])
            if too_early(r, [s for s in six if not {a, z} <= adj.get(s, {}).keys()], z):
                continue
            five = [s for s in r["five"] if a in adj.get(s, {})]
            if len(five) < len(r["five"]):              # Alpaca no longer knows one of them, not even its past
                r.update(five=five, no_prices=[s for s in six if a not in adj.get(s, {})])
            if not five or a not in adj.get(r["symbol"], {}):
                r.update(status="lost", why="no prices to close it with", exit_day=str(z), closed_at=iso(now))
                say(f"  lost    {r['symbol']}: {r['why']}")
                continue

            def against_five(first):
                return growth(adj[r["symbol"]], first, z)[0] - mean(growth(adj[s], first, z)[0] for s in five)
            own, _ = growth(adj[r["symbol"]], a, z)
            gone = {s: str(e) for s in (r["symbol"], *five) if (e := growth(adj[s], a, z)[1])}
            certain = r.get("time_certain") and all(early in adj[s] for s in (r["symbol"], *five))
            r.update(status="closed", exit_day=str(z), research_day=str(early), ret_pct=round(own, 3), vs_five_pct=round(against_five(a), 3),
                     vs_spy_pct=round(own - growth(adj["SPY"], a, z)[0], 3), closed_at=iso(now),
                     late_pct=round(against_five(early) - against_five(a), 3) if certain else None)
            if gone:
                r["stopped_trading"] = gone
            say(f"  closed  {r['symbol']}: {own:+.1f}%, against its five {r['vs_five_pct']:+.1f}")
    return errors


# ---- 6. the summary ----

def months(rows: list[dict]) -> list[float]:
    """The average result after costs of each calendar month of entry. Announcements come in waves and move
    together, so a month counts as one observation, however many announcements it has. Months after the last one
    that was agreed on do not count: a single early result of January 2031 could turn the answer around."""
    by = {}
    for r in rows:
        if r["entry_day"][:7] <= LAST_MONTH:
            by.setdefault(r["entry_day"][:7], []).append(r["vs_five_pct"] - COST[r["group"]])
    return [mean(v) for v in by.values()]


def t_value(x: list[float]) -> float | None:
    return mean(x) / (stdev(x) / len(x) ** 0.5) if len(x) > 2 and stdev(x) > 0 else None


def summary(rows: list[dict]) -> str:
    def pct(x):
        return "-" if x is None else f"{x:+.2f}%"

    out = ["# Buyback log", "", "What this is and how to read it: [docs/buybacks.md](../docs/buybacks.md). No money and no orders involved.", "",
           "| | small stocks | large stocks | both |", "|---|---|---|---|"]
    sides = [[r for r in rows if r["group"] in g] for g in (("small",), ("large",), ("small", "large"))]
    done = [[r for r in s if r["status"] == "closed"] for s in sides]

    def line(name, f, of):
        out.append(f"| {name} | " + " | ".join(str(f(x)) for x in of) + " |")
    line("Announcements", len, sides)
    for status in ("waiting", "open", "closed", "skipped", "lost"):
        line(f"... {status}", lambda s: sum(r["status"] == status for r in s), sides)
    for name, key in (("Average result after 60 sessions", "ret_pct"), ("... against its five", "vs_five_pct"),
                      ("... against SPY", "vs_spy_pct"), ("Lost by being later than the research", "late_pct")):
        line(name, lambda s: pct(mean(v) if (v := [r[key] for r in s if r[key] is not None]) else None), done)
    line("Against its five, after costs", lambda s: pct(mean(r["vs_five_pct"] - COST[r["group"]] for r in s) if s else None), done)
    line("Months", lambda s: len(months(s)), done)
    line("Average month, after costs", lambda s: pct(mean(m) if (m := months(s)) else None), done)
    line("t of the months", lambda s: "-" if (t := t_value(months(s))) is None else f"{t:.2f}", done)
    gone = sum(r["symbol"] in r.get("stopped_trading", ()) for r in done[2])
    out += ["", f"Stopped trading before the 60 sessions were over: {gone}.", "",
            f"**The number that counts is the average month in the column \"both\". It is read once, on {READ_ON}. Until then it "
            "decides nothing, however good or bad it looks.**", "",
            # Worked out from the research, measured the way this log measures (see docs/buybacks.md).
            "How long until a t of 2 can be expected? At the pace of 2023 to 2026 about 16 years for both groups together, and "
            "about 30 for the small stocks alone. At the better pace of 2008 to 2022, about 4 years. So this log alone will "
            "most likely not prove anything soon.", ""]
    return "\n".join(out)


def write_summary(rows: list[dict], path=SUMMARY) -> None:
    p, text = Path(path), summary(rows)
    if not p.exists() or p.read_text() != text:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
