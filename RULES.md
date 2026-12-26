# Backtest rules

Frozen Dec 23, 2026, before any results were seen, so a good result can't come from picking the best-looking test afterwards. Later changes are listed at the bottom with a reason.

## Questions

1. **Accuracy:** do CME oil options that expire the same day predict Kalshi's daily oil contracts better than OVX?
2. **Profit:** after all costs, does trading the gap and hedging it with oil futures make money? This question alone decides whether the project moves to paper trading.

## Days

| Set | Dates (2026) | Days | Purpose |
|---|---|---|---|
| Development | Mar 9 to Oct 8 | up to 150 | Build and debug the code |
| Held back | Oct 9 to Dec 22 (later extended, see the bottom) | up to 50 (now 150) | Opened once, for the final answer |

- **Main market:** Kalshi daily WTI oil (KXWTI), "above" contracts only.
- **Control:** Kalshi S&P 500 4:00pm contracts (KXINXU) against SPXW options. It checks the code and does not count toward pass or fail.
- **Drop a day** if CME has no option expiring that day, if Kalshi and the option use different oil contract months, if the ICE and CME settlement prices fall on opposite sides of a traded strike, or if Databento marks the data as degraded.

## Fair value

C(K) is read from one smooth SVI curve fitted through every strike's quote, giving tighter quotes more weight. Below the current oil price, calls are built from puts.

```
fair value = [C(K - 0.01) - C(K + 0.01)] / 0.02
hedge size = [fair(K - 0.25) - fair(K + 0.25)] / 0.50     barrels per Kalshi contract
```

For the S&P 500, the 0.01 and 0.25 steps become 0.1 and 5 points.

## Which trades count

- **Entry times:** 6 hours before settlement is the main test. 12 and 3 hours are checks. The control uses 6 and 3 hours before 4:00pm.
- **Same minute:** both quotes come from the same minute. No last-trade prices.
- **Usable quotes:** a Kalshi bid and ask no more than 10 cents apart, at least 5 two-sided option quotes on each side of the oil price, and a fair value from 5% to 95%.
- **Trigger:** the gap must be at least 1 cent after every cost. Triggers of 0, 2 and 3 cents are checks only.
- **Direction:** if Kalshi is cheap, buy Yes and sell futures. If it is expensive, buy No and buy futures.
- **Exit:** hold to settlement and never adjust the hedge. One trade per strike per entry time.
- **Scoring:** hedged with futures (main), unhedged, and hedged with a $1-wide option spread. Each day's trades are averaged first.

## Costs

| Cost | Rule |
|---|---|
| Kalshi price | Buy at the ask, sell at the bid |
| Kalshi fee | 0.07 x price x (1 - price) for oil, 0.035 for the S&P 500 |
| Futures price | Half the bid-ask gap when entering, and again when exiting |
| Futures fees | $0.01 per barrel each way (assumed) |
| Option spread (side check) | Each leg at the ask or bid, plus $2.50 per leg |

Limit orders are never assumed to fill.

## Pass, fail or inconclusive

Judged on hedged profit after costs, 6 hours before settlement, on the held-back days only.

- **Pass** (paper trade next) needs all five:
  1. Average profit is above zero.
  2. The 95% range, from resampling whole days, stays above zero.
  3. At least 20 held-back days had a trade.
  4. The average is also above zero at 12 and 3 hours.
  5. It beats a simple rival on the same days: selling every contract priced from 5 to 20 cents.
- **Inconclusive:** average profit is above zero but a check fails. Keep recording, then retest once on 100 new days.
- **Fail:** average profit is zero or below. Stop the trading idea and write up the findings.

Accuracy is scored separately with the Brier score, the average squared miss between a forecast and the 0-or-1 outcome.

## Changes before freezing

Made after two data checks that did not look at any gap between Kalshi and the options.

- The hedge moved from options to futures, because an option spread typically cost 6.5 cents per $1 contract. The limit set beforehand was 5 cents.
- Fair value comes from a smooth curve instead of single quotes.
- A 24-hour entry time was dropped, because Kalshi had almost no usable quotes that early.
- Days with degraded data are dropped.

## Changes after freezing

All on Dec 23, 2026, unless another date is given.

- **Held-back set extended from 50 to 150 days, decided by Ethan before any held-back day was opened.** It now covers the first 150 Kalshi oil days from Oct 9, 2026, expected to end around May 18, 2027. It is still opened only once, and the pass, fail and inconclusive rules are unchanged. Reason: 50 days would probably be inconclusive.
- **Details the rules left open, set before any result was seen.** A CME quote counts if it was updated in the 5 minutes before entry; a Kalshi quote stands until it changes, for up to 30 minutes. An entry time is skipped if the curve implies impossible chances or misses more than 40% of the central option quotes. The rival's price is the middle of the bid and ask; it sells at the bid with the same hedge and costs.
- **Code fix after the first development run.** The contract-month rule now also drops a day when Kalshi and CME settle more than $0.05 apart. This removed one day, Jun 15, and moved the main result from 1.50 to 1.34 cents.
- **Control standards, set before any S&P 500 result was seen.** The typical gap must be 3 cents or less, the average gap within 2 cents of zero, and prices must line up best within 1 minute of the same time. The control's hedge is a same-day call and put that act like the index, and it has no option-spread score.
- **Control code fix after its first run.** It wrongly dropped 44 days by using oil's $0.05 settlement limit on an index near 7,500. A day is now dropped only if Kalshi and the official close disagree on a strike. All three checks passed before and after.
- **Dec 26, 2026: settlement time, early-settlement days and two-event days, decided by Ethan before any held-back data was downloaded or tested.** The Kalshi check read only event names, dates, times and rule wording with the numbers hidden. Separately, Claude's web searches showed another site's wins and losses on six Kalshi oil contracts from Nov 3 to 10, 2026, some public odds, and a Dec 24 oil price. None of it was used in these decisions. Reason: Kalshi moved its closing time from 2:30pm to 6:30pm ET from the Dec 18, 2026 event, and Nov 3, 2026 has two events. The rules did not cover either case.
  1. **Settlement time.** "Settlement" means the time CME publishes for that day's oil settlement, normally 2:30pm ET. It does not mean Kalshi's closing time. Entry times are still counted back from settlement.
  2. **Early or no settlement.** A day is dropped if CME's calendar shows an early oil settlement or none, such as Dec 24, 2026. This is decided from the calendar, never from prices. Dropped days still count toward the 150, as before.
  3. **Two events on one day.** Use the regular daily event, whose name ends in its closing hour. For Nov 3, 2026 that is KXWTI-26NOV0314.
  4. **Before and after the change.** Results for days before Dec 18, 2026 and for days from Dec 18 on are also reported separately, for information only. This cannot change pass, fail or inconclusive.
  5. **Settlement check.** The $0.05 limit is unchanged. The report also says on how many days Kalshi's and CME's settlement prices differ at all.
  6. **Stop condition.** If Kalshi says these contracts settle on anything other than the daily settlement price, stop and ask Ethan before opening any held-back data.
  7. **Evidence for rule 1.** Kalshi's API links KXWTI to contract_terms/COMMODITIES.pdf and names ICE as the source (API answer saved Dec 4, 2026, before the closing time changed). That document defines "settlement price" as the source agency's official daily settlement or closing price, but gives no clock time, so 2:30pm ET is inferred from CME's normal schedule and not confirmed by Kalshi. The Dec 18 to 24, 2026 contracts still say "daily settlement price". Kalshi's support chat did not answer the question on Dec 26, 2026.

## Before the final test

- [ ] Refresh the saved event list, which stops at Dec 24, 2026.
- [ ] Confirm CME's holiday calendar and oil settlement times on CME's own site. The dates found so far come from other sites.
- [ ] Drop the days when CME settles oil early or not at all.
- [ ] Choose the right event on any day with two.
- [ ] Check that KXWTI still links to COMMODITIES.pdf and that the contract rules still say "daily settlement price".
