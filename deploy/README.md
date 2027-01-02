# Daily automation (launchd)

Runs the bot every market weekday at 07:30 PT: grade matured predictions → scan
recent reporters → run the brain over the universe. **It never places orders.**

## Install

```bash
cp deploy/com.charles.atb-daily.plist ~/Library/LaunchAgents/
chmod +x scripts/run_daily.sh
launchctl load ~/Library/LaunchAgents/com.charles.atb-daily.plist
launchctl start com.charles.atb-daily          # run once now to test
tail -f logs/daily.log                          # watch output
```

This job only makes and grades predictions. Paper orders come from one place, the
`paper-trade` workflow on GitHub (see below). If this Mac already runs the job, `git pull`
first: the old script could place orders that nothing would sell.

## Heads-up (same TCC gotcha as eod-recap)

launchd jobs can be blocked from a Desktop-resident repo by macOS privacy (TCC):
if `logs/daily.log` stays empty after a scheduled run, grant **Full Disk Access
to `/bin/bash`** (System Settings → Privacy & Security → Full Disk Access). The
Mac must also be awake at 07:30 (AC power / `caffeinate`) for the run to fire.

## Uninstall

```bash
launchctl unload ~/Library/LaunchAgents/com.charles.atb-daily.plist
rm ~/Library/LaunchAgents/com.charles.atb-daily.plist
```

## What it does (scripts/run_daily.sh)

1. `grade.py` — grade predictions whose horizon elapsed; update the scorecard.
2. `scan.py` — list liquid names that just reported (PEAD candidates).
3. `run_once.py` — features → signal → AI analyst → intersection → log prediction,
   per symbol.

The AI analyst is **off by default**: ML predictions are logged and graded, and no AI
key is needed. Set `ATB_ANALYST=anthropic` (a repo Variable on GitHub, or in `.env`) to
turn it on.

Everything appends to `logs/daily.log`; predictions go to `data/predictions.jsonl`.

**Dates:** a run is dated by the last US session that has opened. GitHub starts it up to 22 hours
late, so a run at 01:50 UTC on Friday still counts as Thursday.

**Red run, "stocks skipped":** those stocks got no prediction that day. Run daily-run again
before the next market open to fill the gap. Nothing is logged twice.

## Paper trading (GitHub: `.github/workflows/paper-trade.yml`)

Runs every hour against the Alpaca **paper** account. Each pass records fills,
closes what should be closed, then opens new trades.

- **On/off:** repo Settings → Variables → `ATB_EXECUTE` = `1`. Anything else is a dry run,
  which also stops **selling**. To wind down, use the pause flag and leave this at `1` until
  nothing is open.
- **What trades:** the ML signal alone at 55%+ while the analyst is off; only calls where
  both agree when it is on. One at-the-money monthly
  contract each, one trade per stock per earnings report.
- **What is refused:** bid-ask spread over 15%, fewer than 100 open contracts, over $5,000.
  Buying also stops at 50 open trades, at $100,000 in open trades, and for the rest of a day that lost $10,000.
- **When it sells:** +50%, −30%, 25 days, or 5 days before expiry. It waits if nobody is bidding
  or the quote is too wide to judge. An option that expires worthless counts as −100%.
- **Stock splits:** a split renames the option. The run goes red and that one must be closed by hand.
- **Pause new trades, keep managing open ones:** commit an empty `data/paused.flag`
  (`git add -f`).
- **History:** `data/paper_trades.jsonl`; totals are in the weekly report.
- **Is the model any good?** Almost every call is "up", so profit alone mostly shows the market.
  The weekly report also gives each result minus the same bet on SPY. Above zero beats the market.
- **Test it hard before changing `atb/paper.py`:** `python tests/season_sim.py 1000` plays 1,000 random seasons
  with outages, lost replies and splits against a fake broker, and compares the bot's records with the truth (half a minute).
- **"daily-run has saved nothing since ...":** the daily job did not run, or failed, two sessions in a row.
  Actions → daily-run. If the last run is red, open it and read the error. If not, press Run workflow.
  Without it there are no new calls to trade.
- **Check the account without trading:** Actions → paper-trade → Run workflow, leaving the box ticked.
- **"Not managed by the bot":** the check, and every pass while the market is open, lists what the account
  holds, shares included. Anything with this label is not in the bot's records. It never sells it, and leaves
  that stock alone until you close it by hand.
  If the same run is red because the reply to a buy was lost, wait for the next run: it finds that option and takes it over.

## Analysts' forecasts (only while the repo is private)

`data/estimates.jsonl` records what analysts expect before each report, and when the report is due. Nobody gives
that away afterwards, and it is what the bot needs to measure a real surprise. Finnhub's free plan is for personal
use, so the daily job writes the file only if the repo is private: Settings → General → Change visibility. GitHub
gives private repos 2,000 free minutes a month. The two jobs here need about 1,000.

## Tests

`.github/workflows/tests.yml` runs all tests on every pull request. Green check: safe to merge as far as the
tests can tell. Red cross: open "Details", read the last lines, and do not merge yet.

## Updating packages

`requirements.txt` holds the exact version of every package the workflows install. Nothing changes until
that file changes, so update when you want to, not when a package author does. Once every few months is fine:

```bash
python3.12 -m venv /tmp/new && source /tmp/new/bin/activate
pip install alpaca-py anthropic finnhub-python yfinance pandas python-dotenv pytest pyyaml   # the newest of each
python -m pytest                                                                             # all must pass
pip freeze -r requirements.txt > /tmp/new.txt && mv /tmp/new.txt requirements.txt
```

Then open a pull request. After merging, run the account check above once: the tests never talk to the real
Alpaca or Yahoo. If Yahoo changes its site, `daily-run` can fail until `yfinance` is updated this way.
