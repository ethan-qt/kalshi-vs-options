"""How much does it cost to hedge with CME oil options in ordinary months?

The first check covered two very volatile weeks in March and found the planned
hedge cost about 32 cents per $1 contract. This looks at 10 days spread evenly
from April to early October. It never uses the held-back days (from Oct 9), and
never looks at Kalshi's prices.

    python hedge_cost_check.py --estimate    show prices only
    python hedge_cost_check.py               show prices, ask, then download
"""

import argparse
from datetime import date, timedelta

import pandas as pd

import data_check as dc

START, END = date(2026, 4, 1), date(2026, 10, 8)   # END is the last development day
HELD_BACK_FROM = date(2026, 10, 9)
SAMPLE_DAYS = 10
HOURS = [12, 6, 3]
LOOKBACK = 5                                       # minutes of quotes per entry time
WIDTHS = [0.50, 1.00, 2.00]                        # total width of the call or put spread


def trading_days():
    """Days Kalshi listed an oil contract. The list is already saved by data_check."""
    dc.pilot_events()
    tickers = dc.json.loads((dc.DATA / "kalshi" / "events.json").read_text())
    return sorted({d for d in map(dc.ticker_day, tickers) if d and START <= d <= END})


def degraded_days(client):
    """Days Databento says have incomplete CME data. This lookup is free."""
    rows = client.metadata.get_dataset_condition(
        dataset=dc.DATASET, start_date=START - timedelta(days=1), end_date=END)
    return {date.fromisoformat(str(r["date"])[:10]) for r in rows if r["condition"] != "available"}


def pick_days(days, bad):
    """Evenly spaced days, so nobody chooses the ones that look good."""
    usable = [d for d in days if d not in bad and d - timedelta(days=1) not in bad]
    if len(usable) < SAMPLE_DAYS:
        raise SystemExit(f"Only {len(usable)} usable days found.")
    gap = (len(usable) - 1) / (SAMPLE_DAYS - 1)
    picked = [usable[round(i * gap)] for i in range(SAMPLE_DAYS)]
    assert max(picked) < HELD_BACK_FROM
    return picked


def future_request(day, hours, future):
    request = dc.quotes_request(day, hours, LOOKBACK)
    return {**request, "symbols": future, "stype_in": "raw_symbol"}


def latest_quotes(contracts, quotes, moment):
    """Bid and ask per option at the entry time, two-sided quotes only."""
    rows = quotes[pd.to_datetime(quotes["ts_recv"], utc=True) <= moment]
    rows = rows.sort_values("ts_recv").drop_duplicates("instrument_id", keep="last")
    rows = contracts.merge(rows[["instrument_id", "bid_px_00", "ask_px_00"]], on="instrument_id")
    rows = rows[(rows["bid_px_00"] > 0) & (rows["ask_px_00"] >= rows["bid_px_00"])]
    return rows.assign(strike=rows["strike"].round(2), gap=rows["ask_px_00"] - rows["bid_px_00"])


def spread_costs(rows, curve, forward, width):
    """Cents lost to the bid-ask gap per $1 of payoff, for each strike worth 5% to 95%.

    Buying one leg at the ask and selling the other at the bid costs half of each
    leg's gap. The spread pays "width" dollars, so divide by the width.
    """
    gaps = {kind: rows[rows["type"] == kind].set_index("strike")["gap"] for kind in "CP"}
    costs, strike = [], round(forward) - 15.0
    while strike <= forward + 15:
        low, high = round(strike - width / 2, 2), round(strike + width / 2, 2)
        if low in curve.index and high in curve.index:
            fair = (curve[low] - curve[high]) / width
            if dc.FAIR_RANGE[0] <= fair <= dc.FAIR_RANGE[1]:
                both = [(g[low] + g[high]) / 2 / width * 100 for g in gaps.values()
                        if low in g.index and high in g.index]
                if both:
                    costs.append(min(both))   # the cheaper of calls or puts
        strike += 0.50
    return costs


def check(day, hours, contracts, quotes, future_quotes):
    moment = dc.entry_time(day, hours)
    row = {"day": day.isoformat(), "hours_before": hours, "oil_price": None, "expected_move": None,
           **{f"cost_{w:.2f}": None for w in WIDTHS}, "strikes": 0, "future_gap": None, "note": ""}
    if contracts.empty or quotes.empty:
        row["note"] = "no option data"
        return row
    calls, puts = dc.option_mids(contracts, quotes, moment)
    curve, forward = dc.call_curve(calls, puts)
    if curve is None:
        row["note"] = "too few two-sided option quotes"
        return row
    shared = calls.index.intersection(puts.index)
    nearest = min(shared, key=lambda k: abs(k - forward))
    # A call plus a put at the current price is roughly the move the market expects
    row["oil_price"], row["expected_move"] = round(forward, 2), round(calls[nearest] + puts[nearest], 2)
    rows = latest_quotes(contracts, quotes, moment)
    for width in WIDTHS:
        costs = spread_costs(rows, curve, forward, width)
        if costs:
            row[f"cost_{width:.2f}"] = round(float(pd.Series(costs).median()), 1)
        if width == WIDTHS[0]:
            row["strikes"] = len(costs)
    if not future_quotes.empty:
        last = future_quotes[pd.to_datetime(future_quotes["ts_recv"], utc=True) <= moment]
        if len(last):
            last = last.sort_values("ts_recv").iloc[-1]
            row["future_gap"] = round(float(last["ask_px_00"] - last["bid_px_00"]), 3)
    return row


def report(rows):
    table = pd.DataFrame(rows)
    dc.REPORTS.mkdir(exist_ok=True)
    table.to_csv(dc.REPORTS / "hedge_cost_check.csv", index=False)
    columns = [f"cost_{w:.2f}" for w in WIDTHS]
    print("\n================ RESULT ================")
    print("Cost to hedge one $1 Kalshi contract with options, in cents, by spread width:\n")
    print(table.to_string(index=False, na_rep="-"))
    print("\nTypical (median) by hours before settlement:")
    print(table.groupby("hours_before")[["expected_move", *columns, "future_gap"]]
          .median(numeric_only=True).sort_index(ascending=False).round(2).to_string())
    print("\nSaved to reports/hedge_cost_check.csv. Kalshi prices were not used.")


def run(client, store, estimate_only=False):
    bad = degraded_days(client)
    days = pick_days(trading_days(), bad)
    print("Days picked:", ", ".join(f"{d:%a %b} {d.day}" for d in days))
    print(f"Skipped as degraded by Databento: {len([d for d in bad if START <= d <= END])}")
    slots = [(d, h) for d in days for h in HOURS if not dc.cme_closed(dc.entry_time(d, h))]
    store.fetch("Step 1 of 3: list of oil options",
                {f"{d}_contracts": dc.contracts_request(d) for d in days}, estimate_only)
    store.fetch("Step 2 of 3: option quotes",
                {f"{d}_quotes_{h}h_5min": dc.quotes_request(d, h, LOOKBACK) for d, h in slots},
                estimate_only)
    if estimate_only:
        print(f"\nEstimate for steps 1 and 2: ${store.quoted:.4f}")
        print("Step 3 (oil futures quotes) is priced after step 1. Nothing was downloaded.")
        return None
    contracts = {d: dc.read_contracts(store.frame(f"{d}_contracts"), d) for d in days}
    futures = {d: c["underlying"].mode()[0] for d, c in contracts.items() if not c.empty}
    store.fetch("Step 3 of 3: oil futures quotes",
                {f"{d}_future_{h}h_5min": future_request(d, h, futures[d])
                 for d, h in slots if d in futures})
    rows = []
    for d, h in slots:
        future = store.frame(f"{d}_future_{h}h_5min") if d in futures else pd.DataFrame()
        rows.append(check(d, h, contracts[d], store.frame(f"{d}_quotes_{h}h_5min"), future))
    report(rows)
    print(f"Spent on Databento so far: ${store.spent():.2f}")
    return rows


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Option hedge cost check")
    parser.add_argument("--estimate", action="store_true", help="show prices, download nothing paid")
    options = parser.parse_args()
    databento = dc.make_client()
    run(databento, dc.Store(databento), options.estimate)
