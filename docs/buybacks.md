# The buyback log

**In one sentence:** when a company announces a new or larger share buyback, this job writes it down, and
60 trading days later it checks whether the stock did better than five similar stocks.

It is a log, not trading. No orders, no money, and it never touches the paper account. Up to 150 stocks at once
would tie up that account, and shares in a stock would stop the bot's option trades in it.

The results: [evals/buybacks.md](../evals/buybacks.md). Every single announcement: `data/buybacks.jsonl`.

## Why

We tested this on old data. Stocks that announced a buyback did better than similar stocks for the next 60
sessions, before costs:

| | until 2022 | 2023 to 2026 |
|---|---|---|
| small (rank 1,001 to 3,000 by dollars traded) | +0.80% a month | +0.52% a month |
| large (the top 1,000) | +0.36% | +0.33% |

Old data can fool you: whoever tries many ideas finds some that look good by luck. New data cannot, because
nobody has seen it yet. That is why we write everything down from now on.

## How little is proven

- Since 2023 the result is weak: it could be luck (t = 1.9 for the small stocks, 1.2 for the large ones).
- Against SPY the stocks gained little after costs since 2023. "Better than similar stocks" is not "better than an index fund".
- Companies that no longer exist are missing in the old data, which makes old results look better than they were. With them put
  back, the small stocks' gain for 2013 to 2022 fell from +0.55% to about +0.40% a month before costs.
- A simulated small account that bought 20 such stocks since 2023 ended behind SPY in 91 of 100 tries.
- **This log does not see everything.** Its source has the press releases that come with quarterly results, but hardly any
  others. A buyback that stands only in one of those never gets into the log. Counted for January to
  September 2026: of 436 announcements in the research, 394 can be seen here, about nine in ten. So this is a test
  of most of the signal, not all of it. In the old data the visible ones did about as well as all of them.
- Do not buy anything because of this log.

## What counts as success (fixed on 1 January 2027, before any result existed)

**The one number:** the average month after costs, small and large stocks together.

- One month = all announcements bought in that month, each one against its five, minus costs (0.30% for a small
  stock, 0.10% for a large one, buying and selling together).
- **It is read once, on 15 April 2031**, over the 48 months from January 2027 to December 2030. The last of these
  results is there at the end of March; two weeks are in reserve. Later months never count, and the table leaves them out.
- **Success = above zero with a t of at least 2.00 in the table.** Anything else = not proven, and the log is switched off.
- Looking earlier decides nothing. The numbers will look great in some months and terrible in others.

Why 48 months? That is how long it takes if buybacks work as well as they did from 2008 to 2022. Then the chance
to pass is about one in two. If they only work as well as since 2023, it is about one in four, and a t of 2 would take
about 16 years (about 30 for the small stocks alone). Pure luck passes about one time in 20 to 40. So the most
likely end is "not proven", even if the effect is real. This is known now and is no excuse later.

<details><summary>Where these years come from</summary>

The research result was measured again in the way this log does it: every old announcement held for 60 sessions,
against five random stocks of its group, after costs, one average per month of entry. Years until t = 2 =
(2 x spread / average)², in months, divided by 12.

| | average month | spread | months until t = 2 |
|---|---|---|---|
| both, 2023 to 2026 | +0.70% | 4.9% | 194 |
| small, 2023 to 2026 | +0.66% | 6.2% | 358 |
| large, 2023 to 2026 | +0.93% | 5.4% | 132 |
| both, 2008 to 2022 | +1.32% | 4.5% | 47 |

These are results per 60 sessions, so they do not compare with the "a month" numbers above. The research used all
similar stocks instead of five, and rebalanced daily. That is steadier: by its measure the small stocks need about 12 years.
</details>

## How to read the table

- **Waiting:** seen, but the stock market has not opened since. **Open:** the 60 sessions are running. **Closed:** measured.
- **Skipped:** under $5 or no price on the first day. The research left those out too.
- **Lost:** bought, but at the end our price source no longer knew the stock. There should be hardly any.
- **Against its five:** the stock minus the average of five random stocks of the same size. This takes the mood of the
  market out. +2% means: two points better than its five. Some have fewer than five: those under $5 or without a price are left out.
- **Lost by being later:** the research could buy 30 minutes after the news. We only know it when our job runs,
  sometimes a day later. This line shows what that costs, for the announcements whose exact time is known (about 6 in 10).
- **Months:** how many months of buying have results so far. Only those up to December 2030 count.
- **t of the months:** how far the average is from zero, compared with how much it jumps around. Below 2 = could be luck.
- The first closed results appear in early April 2027.

## When it turns red

The message says what is wrong in plain words. Nothing is lost: the next run catches up. A late entry is written
down as a late entry, never as the earlier one.

- **The source cannot be read, is old, or has changed.** It is somebody's free dataset
  ([ZipLime/sec-8k-events](https://huggingface.co/datasets/ZipLime/sec-8k-events)) and may end one day. Once it
  paused for 11 days. You need to do nothing: what is already in the log is still measured, even while the job is red. If the
  source stays dead, wait until "open" and "waiting" in the table are 0, then switch the job off.
- **Prices are missing.** The job asks again on the next 5 trading days before it goes on without a stock. It is red
  only if most stocks are missing at once, and then it gives nobody up.
- **The list of stocks is for last year, or the new one looks wrong.** Every January the job builds a new one by itself. By hand:
  `python scripts/buyback_log.py --universe`.

## How to stop it

GitHub, tab **Actions**, **buyback-log** on the left, the **...** button, **Disable workflow**. Nothing else depends on it.

## Details

- What counts as a new buyback is decided by the same rules as in the research, word for word. One thing is done to the text
  first: a line break becomes an empty line unless the sentence goes on, because the research text had empty lines around headlines and this source does not. An old plan that a
  company mentions again in its results does not count. That is why `data/buyback_memory.jsonl` remembers what each
  company said in the last 400 days. It was filled from the research data on 1 January 2027.
- The first row can only come from a filing after 31 December 2026, 16:00 New York time.
- Bought at the official open after the job saw the filing, sold at the open 60 sessions later, dividends included. If a stock stops
  trading, its last price counts, and the row says so. Same for the five.
- The five are drawn with the filing's own number as the seed, so anybody can draw them again. A stock with a
  buyback of its own in the last 60 sessions cannot be drawn.
- Two share classes (GOOG and GOOGL) = one announcement, counted for the one that trades more.
- The source states some filing times 4 or 5 hours too late, and for about one in four it never knows better. Our entry
  does not use them. The "later than the research" line uses only the times the source marks as certain.
