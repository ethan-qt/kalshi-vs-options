# Kalshi vs. Options: Daily Oil Contracts

Kalshi lists contracts that pay $1 if oil settles above a set price that day. CME oil options that expire the same day imply their own chance of the same event. This project compares the two and asks two questions:

1. **Accuracy:** do same-day options predict the outcome better than Kalshi's own price, or than OVX (a 30-day oil volatility index)?
2. **Profit:** after all costs, does trading the gap and hedging it with oil futures make money?

The test rules were written down and frozen before any results were seen ([RULES.md](RULES.md)). The numbers below cover the **development days only** (Mar 9 to Oct 8, 2026). The 150 trading days from Oct 9 on are held back for one final test, expected in May 2027, and have not been opened, so **these results are preliminary**.

## Key findings

1. **No clear profit.** Six hours before settlement, the main test made 1.3 cents per $1 contract after costs, with a 95% range of -2.7 to +5.2 cents (96 days, 323 trades). The true average could easily be zero.
2. **Options didn't add much.** The main test about tied a simple rival that sells every contract priced from 5 to 20 cents without using options to pick trades (+1.3 cents).
3. **Options weren't reliably more accurate.** All three forecasts scored about the same. At 6 hours, the average squared miss was 0.137 for options, 0.136 for OVX and 0.139 for Kalshi.
4. **Kalshi's oil prices ran high.** They averaged 2.0 cents above the options and were higher on 86% of days, so most trades (86%) bet against Kalshi's price.
5. **That gap shrank.** It averaged 4.2 cents in March and 1.2 cents in September. This was noticed after seeing the data, so it is a clue and not a tested result.
6. **The method agrees with Kalshi where it should.** On S&P 500 contracts, a busy market used as a control, the typical gap was 0.6 cents, compared with 1.8 cents in oil. Prices matched best at exactly the same minute.
7. **Hedging with options was too expensive.** Crossing the quotes on a $1-wide option spread typically cost 6.5 cents per $1 contract, more than the edge being tested. Futures cost about 1 cent but remove less of the luck.

![Average profit with 95% ranges](charts/profit.png)

![Oil gap by month](charts/oil_gap_by_month.png)

### Profit after costs, development days

| Test | Days with a trade | Average (cents) | 95% range |
|---|---|---|---|
| **6 hours before, futures hedge (main)** | 96 | **+1.3** | -2.7 to +5.2 |
| 6 hours before, no hedge | 96 | +1.1 | -5.4 to +7.7 |
| 6 hours before, option hedge | 96 | -8.2 | -10.7 to -5.9 |
| 12 hours before, futures hedge | 113 | +1.6 | -1.8 to +4.9 |
| 3 hours before, futures hedge | 75 | +5.0 | 0.0 to +9.9 |
| Simple rival, 6 hours before | 88 | +1.3 | -2.3 to +4.6 |

The 3-hour result only just clears zero and is one of several tests, so it is weak evidence. Full output is in [reports/backtest_summary.txt](reports/backtest_summary.txt) and [reports/sp_control_summary.txt](reports/sp_control_summary.txt).

## How it works

**1. Match the two markets.** Kalshi's "above $80.49" pays when oil settles at $80.50 or higher, so it is compared with option strike 80.50. Both prices are read at the same minute, 12, 6 and 3 hours before the 2:30pm ET settlement.

**2. Fit one smooth curve.** Single option quotes often contradict their neighbors, so an SVI volatility curve is fitted through all of them, giving tighter quotes more weight.

**3. Read the chance from the curve.** C(K) is the price of a call option at strike K:

```
fair value = [C(K - 0.01) - C(K + 0.01)] / 0.02
hedge size = [fair(K - 0.25) - fair(K + 0.25)] / 0.50     barrels per contract
```

**4. Trade only if the gap beats the costs by 1 cent.** If Kalshi is cheap, buy Yes and sell oil futures. If it is expensive, buy No and buy futures. Hold to settlement.

**5. Charge every cost.** Kalshi's bid-ask gap and fee, and the futures bid-ask gap and fees.

**6. Score by day.** Each day's trades are averaged first, then whole days are resampled 10,000 times to get the 95% range.

## How to run

Needs Python 3.10 or newer and a [Databento](https://databento.com) key. Kalshi and FRED data are free.

```
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python -m pytest -q                  # free, offline, made-up data

python data_check.py                 # 10-day check that both markets line up
python hedge_cost_check.py           # what an option hedge would cost
python backtest.py --estimate        # show prices, download nothing paid
python backtest.py                   # the oil backtest
python sp_control.py                 # the S&P 500 control
python make_charts.py                # redraw the charts
```

Put the key in a `.env` file as `DATABENTO_API_KEY=...`. Every paid step shows its price and waits for you to type `yes`, and the scripts stop at a $25 total. All the runs behind these results cost $7.83.

## Project layout

```
data_check.py         Kalshi and Databento downloads, price checks, 10-day data check
hedge_cost_check.py   cost of hedging with options on 10 evenly spaced days
smile.py              SVI curve fit, fair value and hedge size
backtest.py           the oil backtest; refuses any held-back day
sp_control.py         the S&P 500 control
make_charts.py        the charts above
tests/                offline tests on made-up markets with known answers
reports/              text summaries of the results
RULES.md              the frozen rules, with every later change
```

Raw prices are not included, because they come from paid or licensed sources. The scripts download them again.

## Limitations

- **These are development results.** The final answer comes from the held-back days.
- **The sample is small.** With about 100 trading days, only a fairly large edge would stand out from luck.
- **Trade size is unknown.** Kalshi's price history doesn't show how many contracts were available, so real trades might get worse prices.
- **The hedge is partial.** One futures trade, never adjusted, removes only some of the luck.
- **Settlement can surprise.** On Jun 15, Kalshi's rules named July oil, but it settled at $76.05 while July oil settled at $80.75 on CME. That day is excluded.
- **Some entry times were skipped** because option quotes were too thin or the curve didn't fit. The counts are in the reports.
- **The period isn't fully unseen.** [kalshi-oil-vol](https://github.com/Praise17html/kalshi-oil-vol), a public project, had already reported results for overlapping dates.

This is a research project, not investment advice.

Ethan Qian-Tsuchida, Cornell University (Dyson '30), [github.com/ethan-qt](https://github.com/ethan-qt)
