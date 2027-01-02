# The clock

GitHub starts scheduled jobs late: in December 2026 by 7.6 hours on a normal day, and by 22 hours at worst. The US
market is open for only 6.5 hours, so a late job can miss the whole day. Jobs that are started through GitHub's API
are not late. So the clock starts the other jobs that way, once an hour, and then starts itself again.

**This has never run for real before the merge.** It was tested against a fake GitHub only. Look at it on the first
two days (see "Does it work?").

## What it starts

| Job | When (New York) | When (California) | How often |
|---|---|---|---|
| paper-trade | 9:30 to 16:00, when the market is open | 6:30 to 13:00 | about every hour |
| daily-run | from 16:20 to midnight, on trading days | from 13:20 | once a day |
| buyback-log, if it exists | 2:30 to 8:00 (summer: 3:30 to 9:00), Tuesday to Saturday | night | once a day |

The jobs keep their own schedules too. So daily-run will often run twice a day. That is fine: the second run changes
nothing that the first one saved. If its own schedule starts so late that the next day's market is already open, it
stops by itself, because it would save that day half finished.

**daily-run's own schedule moved** from 14:35 to 21:35 UTC (16:35 in New York, 17:35 in summer). Started late, it often
ran while the market was open. With a trading pass every hour, calls from such a half day would be bought at once.

**Why daily-run waits for the close.** The first run of a day is final: a later one adds what is missing, but corrects
nothing. In the morning it would save its calls, grades and option prices from an unfinished day. And the model
learned from closing prices.

## Set it up, once (two minutes)

Use the browser. Your repo on github.com:

1. **Settings** (on a phone it may be behind the "..." next to Code, Issues, Actions), then **Environments**.
2. **New environment**, name it `hourly`, **Configure environment**. Is `hourly` already in the list? Then tap it:
   GitHub adds it by itself when the clock runs for the first time, but without the timer.
3. Tick **Wait timer**, type `60`.
4. **Save protection rules**. Leave everything else as it is.
5. **Actions**, then **clock**, then **Run workflow**. Now it runs by itself.

**Without this setup nothing breaks.** The clock then only runs when GitHub's schedule starts it, a few times a day.
Each run shows a yellow note that says how to set the timer.

## Does it work?

- **Actions -> clock:** the newest run is waiting. That is right: it waits for an hour, and no machine is used.
  About an hour later there is a new run, started by github-actions and not by you.
- **Actions -> paper-trade:** on a trading day there is about one run per hour while the market is open.
- **A red clock run:** open it. Is only `tick` red? Then it is no problem, the next run tries again.
  Is `next` red? Then the clock has stopped, because GitHub was down for more than about nine minutes. GitHub's own
  schedule starts it again, usually within some hours. If you do not want to wait: **Run workflow**. Two clocks at once
  become one within about an hour.
- Do not press **Start all waiting jobs** on a clock run. That skips the hour, and the clock then stops until its next start.

**No mail for these runs.** GitHub only mails you about runs that you or the schedule started. If a job fails that
the clock started, it is red under Actions, but no mail comes. So look there once a week.

daily-run is red every day at the moment (January 2027), only because its report to the dashboard fails. Open the run:
if "Run the brain" and "Commit prediction log" are green, the day is saved.

## Stop it

**Actions -> clock -> "..." -> Disable workflow.** A run that is still waiting ends within the hour and starts nothing.
The other jobs go on with their own late schedules, as before.

## Good to know

- **The repo must stay public.** On GitHub's free plan private repos have no wait timer. If you make the repo private,
  the clock notices that the timer is gone and no longer starts itself.
- To stop the trading, do not use the clock. Set `ATB_EXECUTE` to 0, or pause it (see `deploy/README.md`).
- An account check that you start by hand does not count as a trading pass, because GitHub does not tell the clock
  which of the two it was. So after a pass by hand there may be one more. That does no harm.
- Before you switch on the AI analyst (`ATB_ANALYST`), take the two `schedule` lines out of `daily-run.yml`. With two
  runs a day the AI is asked and paid twice, and a stock gets two chances to become a trade.
- If you cancel a daily-run or a pass, the clock starts it again within about an hour. To stop a job for good, disable it.
- The market holidays come from the list in `trader_core/execution/risk.py`. It ends in 2028.
- The code: `.github/workflows/clock.yml` and `scripts/clock.py`. The tests, with whole weeks of random trouble:
  `tests/test_clock.py`.
