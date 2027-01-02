# Two rules for funds, tested on paper

Next to the option trades, the bot tests two simple rules. Each one buys shares of one fund for about **$10,000 of
paper money**, holds them for a few days and sells. No real money is involved.

- **SPY dips:** buy the US stock market right after a short fall, sell on the bounce. (SPY is a fund that holds the 500
  biggest US companies.)
- **Bonds at month end:** own US government bonds only for the last five trading days of each month. (TLT is a fund
  of *long* ones: the US pays them back in 20 years or more.)

**Neither is a way to get rich.** At this size each is worth a few hundred dollars a year, if it works at all. The tests
show whether the bot can follow a rule exactly, and what it costs to trade a little late.

A *session* is a day on which the stock market is open.

## Rule 1: SPY dips

- **Buy** in the session after SPY fell sharply for a day or two, while it is still in a long rise. Exactly: the 2-day
  RSI closes below 10, and the price is above its average of the last 200 days. (RSI compares recent rises with recent
  falls. 0 means only falls.)
- **Sell** in the session after SPY closes above its average of the last 5 days.
- **How often:** about nine times a year.
- **Why this rule:** of six popular rules for when to hold the market, only this one passed our test. In 2009-2026,
  after it was published, it earned 0.24% per trade more than a normal stretch of the same length.
- **How little it proves:** that is t = 1.8, so luck is not ruled out. (t compares a result with its own uncertainty.
  2 is a hint, 3 is good.) It did better before 2009, in the years it was designed on. It is in the market 11% of the
  time, so the extra is about $200 a year. After about 180 trades, some 20 years, there is an even chance that an edge
  this small reaches t = 2.

## Rule 2: bonds at month end

- **Buy** TLT in the fifth-last session of every month. **Sell** it at the close of the last one. The price does not
  matter, only the date.
- **The first dates:** buy on January 25, 2027, sell on January 29. Then February 22 and 26, then March 24 and 31.
- **Why it could work:** at month end the big bond indexes are put together again. Funds that follow them have to buy
  long bonds on those days, whatever they cost.
- **What we found:** from 2002 to 2022, these five sessions earned 0.27% a month after taking out TLT's own move that
  month, and after costs (t = 3.0). That is no lead over holding TLT all month: in those years the five sessions
  earned 0.31% above cash and the whole month 0.33%. The gain is to earn about the same in five days. Since 2023 it
  was 0.26% (t = 1.2, partly because that is only 47 months). Without the four best of them it would be about zero.
- **How little it proves:** this is no discovery. The pattern was published before, and we only repeated it. It is
  worth $250 to $380 a year at this size. Paper trading would need 8 to 18 years for an even chance of t = 2, and 17
  to 41 years for t = 3. The worst month lost 5.1%.
- **The closing price matters.** Sold at the open of the last day instead, the rule would not have passed in the years
  to 2022. (Since 2023 the last day has lost a little on average. The rule stays as it was tested.) So on that day the
  bot sends a *market-on-close* order. It waits, and is filled in the auction at 16:00 New York time.

**Not known yet:** does Alpaca's paper account really pay the official closing price? Look at the first sales. In
`data/bond_trades.jsonl`, `exit_price` is what we got and `rule_exit` is the official close.

**If the closing order fails,** that run is red, and the next one sells at once with an ordinary order. You need to do
nothing. The bot also sells at once from 15:45 on, because Alpaca says it refuses closing orders after 15:50, and in a
later session if no run came on the last day. A sale on the first day of the new month looks about 0.4% worse than it is: TLT's
price drops that day because it pays a dividend. We get the dividend, but it is not counted here.

## How both run

- The hourly `paper-trade` job does the option trades first and saves them. Then comes SPY (`atb/dip.py`), then the
  bonds (`atb/bonds.py`). An error in one does not stop the others. It turns the run red at the end.
- If the bot could not buy on the right day, it writes the trade down as **missed**. It does not join late.
- Some things are shared. Both tests together can tie up about $20,000 of the paper account, which the option trades
  then cannot use. With $45,000 or more in the account that should not matter. And while the bot holds SPY or TLT
  shares, the option trader buys no options on that fund.
- The bond rule needs the market holidays. The list is in `trader_core/execution/risk.py` and ends with 2028. After that
  the run turns red and says so, and no bonds are bought or sold until somebody adds the next year.

## Where to look

- **The weekly report**, `evals/latest.md`: one paragraph for each rule. How many trades, how many missed, what we made
  on average, and what the rule made at official prices. The gap between the last two is what trading late costs.
  For SPY it also shows what a normal stretch of the same length makes. For the bonds it is the plain change in price.
  That includes what bonds did that month anyway, so do not compare it with the 0.27% above.
- **Every single trade:** `data/dip_trades.jsonl` and `data/bond_trades.jsonl`.
- **Right now:** Actions → paper-trade → the newest run. It says for each rule whether it is *in* or *out*. On the last day of the
  month, "waiting for the sale" is fine: the bonds are sold at 16:00. The next session writes it down.

## Stop it

- **Let it finish, buy nothing new:** on GitHub, Add file → Create new file, name it `data/paused.flag`, write any word in
  it and commit. This also stops new option trades. What is open is still sold. To go on, delete the file.
- **Switch one off:** repo Settings → Variables → `ATB_DIP` = `off` for SPY, `ATB_BONDS` = `off` for the bonds. That rule
  then does nothing at all, so it does not sell either. If it holds shares at that moment, every run says so. `on` starts
  it again.
- **If you sell its shares by hand:** on the same day, also set `"status"` to `"closed"` in the line of that trade, in the
  file above. Do not delete the line: the bot would find its old purchase at Alpaca again. If you forget, and the account
  holds other shares of that fund, the bot stays red and sells none of them. One exception: if it is exactly the same
  number of shares, the bot takes them for its own and sells them.
