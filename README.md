# ai-trading-bot

A bot that trades options on paper, by itself, and a serious attempt to find out whether it should ever touch real money.

**Status, January 2027:** running on GitHub every trading day, on an Alpaca **paper** account. **Not funded, and on the evidence so far it should not be.** The machinery works. The edge is not there.

## What it does

| When | Job | What happens |
|---|---|---|
| every trading day | [`daily-run`](.github/workflows/daily-run.yml) | grades old predictions, finds companies that just reported earnings, predicts the next five sessions for each, and saves that day's option prices |
| every hour, while the market is open | [`paper-trade`](.github/workflows/paper-trade.yml) | books what was filled, sells what is due, buys one option for each strong new call |
| all the time, once set up | [`clock`](.github/workflows/clock.yml) | starts the other jobs on time, because GitHub's own schedule runs hours late ([how](docs/clock.md)) |
| every week | [`weekly-eval`](.github/workflows/weekly-eval.yml) | writes a [report](evals/latest.md): every result next to the same bet on SPY |

The idea it trades is an old one: after an earnings surprise, a stock is said to keep drifting the same way for a while. A small model (logistic regression on five numbers) turns that into a probability. At 55% or more the bot buys one at-the-money monthly call or put. It sells at +50%, at -30%, after 25 days, or five days before the option expires.

A language model can be switched on as a second opinion. Then a trade needs both to agree. It is off by default: on 40 graded calls its opinion was wrong more often than right, and it costs money.

## Does it work?

Every claim was tested with rules written down before the results. Details and numbers are in [evals-project](https://github.com/charles0w/evals-project/blob/main/research/README.md).

| Question | Answer |
|---|---|
| Do the live calls beat the market? | No sign of it. Last season's 33 reports came out 1.12% behind the same bet on SPY, give or take at least 1.46% |
| Does the model rank stocks well in years it was not trained on? | No. In 2008-2022 its favorites did worse than its least favorites |
| Is there drift after earnings? | Not that we could find in large companies. A hint in smaller ones, too small to pay for trading |
| Would another exit rule help? | No, neither on modelled prices nor on real ones |
| What does a trade earn on real option prices since 2024? | About nothing: +0.7% of the money paid, give or take 6% |
| Should it pick the cheaper options? | No answer yet: too few of these options trade often enough. Nothing so far hints at a gain |
| Did any other signal pass? | About 100 tests, and three are worth following on paper: share buybacks, buying SPY after a short dip, and long Treasury bonds at month end. All three are small |

**The gate.** Real money needs a clear edge over SPY after costs, on paper, on new data. The default answer is "do not fund". A well-tested "no" that saves money is a good result for this project.

## What may be worth reading here

- **A trading job on machines that forget everything.** Every run starts on a fresh computer, can start hours late, and can die half way. Orders carry ids made from the trade itself, so a lost reply or a lost file never buys twice: [`atb/paper.py`](atb/paper.py).
- **Testing it by playing seasons.** [`tests/season_sim.py`](tests/season_sim.py) plays random earnings seasons with outages, lost replies and stock splits against a fake broker, and compares the bot's books with the truth.
- **Grading without fooling yourself.** One count per earnings report, always next to SPY, and a red run when something silently stops: [`scripts/weekly_eval.py`](scripts/weekly_eval.py).
- **Two tests on real option prices that can only read:** [`research/real_options.py`](research/real_options.py) and [`research/cheap_options.py`](research/cheap_options.py).
- **A clock on a platform without one.** A job that waits for free and then starts itself again: [`scripts/clock.py`](scripts/clock.py).

## Where things are

| Path | What |
|---|---|
| `atb/` | the brain: data, features, the model, the analyst, predictions and grading |
| `trader_core/` | the hands: broker, contract choice, risk limits, sizing |
| `scripts/` | what the jobs run |
| `data/` | the model, every prediction, every paper trade, daily option prices |
| `evals/` | weekly reports |
| `deploy/README.md` | **how to run it, switch it off, and read its errors** |
| `docs/` | design notes and decisions, oldest to newest |
| `morning-watch-*`, `eod-recap-*`, `journal/` | notes from May to July 2026, before the bot could run by itself |

## Run it yourself

```bash
python3.12 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python -m pytest                        # no keys and no internet needed
python tests/season_sim.py 100          # 100 random seasons against a fake broker
```

Live prices and paper orders need free keys from Alpaca (paper account) and Finnhub, as `ALPACA_API_KEY`, `ALPACA_SECRET_KEY` and `FINNHUB_API_KEY` in a `.env` file. `python scripts/paper_trade.py --check` then tests the account without trading. Without `--execute` nothing is ever ordered, and there is no live-money mode in this repo.

## What this is not

Not advice, not a product, not for intraday trading, and not proof that language models can trade.

Personal research project, not open source.
