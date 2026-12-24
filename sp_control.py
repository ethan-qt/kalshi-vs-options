"""S&P 500 control: does the method agree with Kalshi on a market where it should?

Kalshi's 4:00pm S&P 500 contracts (KXINXU) and SPXW options that expire the same
day both settle on the index's closing value, and both markets are busy. If the
code finds big gaps here, the code is probably wrong. This does not count toward
the oil project's pass or fail, and uses development days only.

    python sp_control.py --estimate    show prices only, download nothing paid
    python sp_control.py               show prices, ask, download, then run the check
"""

import argparse
import io
import warnings
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

import numpy as np
import pandas as pd
import requests

import backtest as bt
import data_check as dc
import smile

SERIES, DATASET = "KXINXU", "OPRA.PILLAR"
HOURS = [6, 3]                    # before the 4:00pm ET close: 10:00am and 1:00pm
KALSHI_FEE = 0.035
STEP, SHIFT = 0.1, 5.0            # index points, from the rules
STRIKE_GAP, REACH = 5, 0.05       # request every 5 points, 5% each side of the index
OPTION_FEE = 1.50 / 100           # assumed: $1.50 per option, $100 per index point

# ---- What counts as agreeing, set on Dec 23, 2026 before any S&P result was seen ----
MAX_TYPICAL_GAP, MAX_AVERAGE_GAP = 0.03, 0.02
OFFSETS = [-10, -5, -3, -2, -1, 0, 1, 2, 3, 5, 10]        # minutes


def close_time(day):
    return datetime(day.year, day.month, day.day, 16, tzinfo=dc.ET)


def entry_time(day, hours):
    return close_time(day) - timedelta(hours=hours)       # same day, so no clock change


def weekdays():
    days = (bt.FIRST_DAY + timedelta(days=i) for i in range((bt.LAST_DAY - bt.FIRST_DAY).days + 1))
    return [bt.allowed(d) for d in days if d.weekday() < 5]


def kalshi_markets(day):
    """Settled "at or above" contracts for the 4pm close, or [] on a market holiday."""
    event = f"{SERIES}-{day:%y}{day:%b}{day:%d}H1600".upper()
    try:
        found = dc.kalshi_markets(event)
    except requests.HTTPError as error:
        if error.response is None or error.response.status_code != 404:
            raise
        found = []
    return [m for m in found if m.get("strike_type") == "greater_or_equal"
            and m.get("floor_strike") is not None and m.get("result") in ("yes", "no")]


def option_symbol(day, kind, strike):
    """SPXW call at 6800 on Mar 11, 2026 -> 'SPXW  260311C06800000'."""
    return f"{'SPXW':<6}{day:%y%m%d}{kind}{round(strike * 1000):08d}"


def read_symbol(symbol):
    return symbol[12], int(symbol[13:]) / 1000


def quotes_request(day, hours, markets):
    # Kalshi listed these strikes the evening before, so their middle hides no future information
    center = float(np.median([m["floor_strike"] for m in markets]))
    low, high = (STRIKE_GAP * round(center * x / STRIKE_GAP) for x in (1 - REACH, 1 + REACH))
    moment = entry_time(bt.allowed(day), hours).astimezone(dc.UTC)
    return {"dataset": DATASET, "schema": "cbbo-1m", "stype_in": "raw_symbol",
            "symbols": [option_symbol(day, kind, k) for kind in "CP"
                        for k in range(low, high + 1, STRIKE_GAP)],
            "start": moment - timedelta(minutes=bt.LOOKBACK), "end": moment + timedelta(seconds=1)}


def option_quotes(frame, day, moment):
    empty = pd.DataFrame(columns=["type", "strike", "bid", "ask"])
    if frame.empty:
        return empty
    rows = bt.latest(frame[frame["symbol"].astype(str).str[6:12] == f"{day:%y%m%d}"], moment)
    if rows.empty:
        return empty
    parts = [read_symbol(s) for s in rows["symbol"].astype(str)]
    return pd.DataFrame({"type": [p[0] for p in parts], "strike": [p[1] for p in parts],
                         "bid": rows["bid_px_00"].to_numpy(float),
                         "ask": rows["ask_px_00"].to_numpy(float)}).drop_duplicates(["type", "strike"])


def index_quote(options, forward):
    """Bid and ask for the index itself: a call bought and a put sold at the nearest strike."""
    calls = options[options["type"] == "C"].set_index("strike")
    puts = options[options["type"] == "P"].set_index("strike")
    k = min(calls.index.intersection(puts.index), key=lambda x: abs(x - forward))
    return (k + calls.loc[k, "bid"] - puts.loc[k, "ask"], k + calls.loc[k, "ask"] - puts.loc[k, "bid"])


def candles(ticker, day):
    window = (entry_time(day, max(HOURS)) - timedelta(minutes=dc.LOOKBACK_MIN), close_time(day))
    return dc.kalshi_candles(ticker, day, SERIES, window)


def middle(quote):
    return (quote["bid"] + quote["ask"]) / 2


def score(rows, side):
    """Profit per $1 contract, alone and hedged with same-day options that act like the index."""
    price = rows["kalshi_ask"] if side > 0 else rows["kalshi_bid"]
    fee = KALSHI_FEE * price * (1 - price)
    mid, gap = (rows["index_bid"] + rows["index_ask"]) / 2, rows["index_ask"] - rows["index_bid"]
    cost = rows["units"] * (gap / 2 + 2 * OPTION_FEE)     # settles in cash, so no cost to exit
    unhedged = side * (rows["won"] - price) - fee
    return pd.DataFrame({"side": side, "expected": side * (rows["fair"] - price) - fee - cost,
                         "unhedged": unhedged,
                         "hedged": unhedged - side * rows["units"] * (rows["close"] - mid) - cost})


def find_trades(table):
    yes, no = score(table, 1), score(table, -1)
    best = yes.where(yes["expected"] >= no["expected"], no)
    return table.join(best)[best["expected"] >= bt.TRIGGER - 1e-9]


def agreement(table):
    """Gap = Kalshi's middle price minus the options' fair value, in cents."""
    out = []
    for hours, g in table.groupby("hours"):
        gap = (g["kalshi_mid"] - g["fair"]) * 100
        brier = pd.DataFrame({"day": g["day"], "options": (g["fair"] - g["won"]) ** 2,
                              "kalshi": (g["kalshi_mid"] - g["won"]) ** 2}).groupby("day").mean()
        out.append({"hours": hours, "days": g["day"].nunique(), "strikes": len(g),
                    "typical_gap": gap.abs().median(), "average_gap": gap.mean(),
                    "within_3c_%": (gap.abs() <= 3).mean() * 100,
                    "options_miss": brier["options"].mean(), "kalshi_miss": brier["kalshi"].mean()})
    return pd.DataFrame(out).sort_values("hours", ascending=False)


def timing(table):
    """Typical gap if Kalshi's price is read some minutes earlier or later. Best should be 0."""
    whole = table.dropna(subset=[f"at_{o}" for o in OFFSETS])
    return {o: ((whole[f"at_{o}"] - whole["fair"]).abs().mean() * 100) for o in OFFSETS}


def verdict(agree, clock):
    return {f"Typical gap is {MAX_TYPICAL_GAP * 100:.0f} cents or less at both times":
                (agree["typical_gap"] <= MAX_TYPICAL_GAP * 100).all(),
            f"Average gap is within {MAX_AVERAGE_GAP * 100:.0f} cents of zero at both times":
                (agree["average_gap"].abs() <= MAX_AVERAGE_GAP * 100).all(),
            "Prices line up best within 1 minute of the same time": abs(min(clock, key=clock.get)) <= 1}


def load_closes():
    """The index's official closes, to confirm what Kalshi settled on. Free, from FRED."""
    path = dc.DATA / "sp500.csv"
    if not path.exists():
        answer = requests.get("https://fred.stlouisfed.org/graph/fredgraph.csv", timeout=60, params={
            "id": "SP500", "cosd": str(bt.FIRST_DAY), "coed": str(bt.LAST_DAY)})
        answer.raise_for_status()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(answer.text)
    table = pd.read_csv(io.StringIO(path.read_text()), na_values=".").dropna()
    return {bt.date.fromisoformat(d): float(v) for d, v in table.itertuples(index=False)}


def report(table, dropped, notes, total, spent):
    agree, clock, trades = agreement(table), timing(table), find_trades(table)
    dc.REPORTS.mkdir(exist_ok=True)
    table.to_csv(dc.REPORTS / "sp_control_strikes.csv", index=False)
    lines = [bt.summary_row(f"{h}h, {name}", trades[trades["hours"] == h], name)
             for h in HOURS for name in ("hedged", "unhedged")]
    text = ["S&P 500 CONTROL, development days only. It checks the method, not the oil idea.", "",
            f"Weekdays: {total}. Dropped: {len(dropped)}. Tested: {table['day'].nunique()}."]
    text += [f"  {n:>3}  {why}" for why, n in pd.Series(dropped, dtype=object).value_counts().items()]
    text += ["Entry times skipped on the remaining days:"]
    text += [f"  {n:>3}  {what}" for what, n in pd.Series(notes, dtype=object).value_counts().items()] or ["  none"]
    text += ["", "AGREEMENT, in cents (gap = Kalshi minus options; miss = average squared miss):", "",
             agree.round(3).to_string(index=False), "",
             "TIMING, average gap in cents if Kalshi is read this many minutes earlier (-) or later (+):",
             "  " + "  ".join(f"{o:+d}: {v:.2f}" for o, v in clock.items()), "",
             "PROFIT, in cents per $1 contract after costs (side information):", "",
             pd.DataFrame(lines).round(2).to_string(index=False, na_rep="-"), "", "Does the method hold up?"]
    text += [f"  {'yes' if ok else 'NO ':<4}{name}" for name, ok in verdict(agree, clock).items()]
    text += ["", f"Spent on Databento so far: ${spent:.2f}"]
    (dc.REPORTS / "sp_control_summary.txt").write_text("\n".join(text) + "\n")
    print("\n================ RESULT ================\n" + "\n".join(text))
    print("\nSaved in the reports folder, starting with sp_control_summary.txt")


def in_parallel(work, jobs, label):
    """Free Kalshi requests, four at a time, with a counter."""
    results, progress = [], dc.Progress(len(jobs)) if jobs else None
    with ThreadPoolExecutor(4) as pool:
        for i, result in enumerate(pool.map(lambda job: work(*job), jobs), 1):
            results.append(result)
            if i % 50 == 0 or i == len(jobs):
                progress.done = i - 1
                progress.step(label)
    return results


def run(client, store, estimate_only=False):
    days = weekdays()
    print(f"Days: {min(days)} to {max(days)} ({len(days)} weekdays, development only)")
    print("\nReading Kalshi's contract lists (free)...", flush=True)
    markets = dict(zip(days, in_parallel(kalshi_markets, [(d,) for d in days], "Kalshi lists")))
    conditions = client.metadata.get_dataset_condition(
        dataset=DATASET, start_date=bt.FIRST_DAY, end_date=bt.LAST_DAY)
    bad = {bt.date.fromisoformat(str(r["date"])[:10]) for r in conditions if r["condition"] != "available"}
    dropped, notes = {}, {}
    for day in days:
        if not markets[day]:
            dropped[day] = "no Kalshi contracts (market holiday)"
        elif day in bad:
            dropped[day] = "Databento marks the data as degraded"
    live = [d for d in days if d not in dropped]
    ready = store.fetch("S&P 500 option quotes", {
        f"{d}_spxw_{h}h_5min": quotes_request(d, h, markets[d]) for d in live for h in HOURS}, estimate_only)
    if estimate_only and not ready:
        print(f"\nEstimate: ${store.quoted:.2f} in total. Nothing was downloaded.")
        return None

    print("\nFitting the option curves (free)...", flush=True)
    fits, wanted, progress = {}, {}, dc.Progress(len(live))
    for day in live:
        for h in HOURS:
            options = option_quotes(store.frame(f"{day}_spxw_{h}h_5min"), day, entry_time(day, h))
            curve, why = (smile.fit(options, STEP, SHIFT, tick=0.025) if len(options)
                          else (None, "no option quotes"))
            if curve is None:
                notes[(day, h)] = f"{h}h: {why}"
                continue
            fits[(day, h)] = curve, index_quote(options, curve.forward)
            for m in markets[day]:
                if dc.FAIR_RANGE[0] <= curve.fair(m["floor_strike"]) <= dc.FAIR_RANGE[1]:
                    wanted[m["ticker"]] = day
        progress.step(str(day))
    print("\nReading Kalshi price histories (free)...", flush=True)
    in_parallel(candles, list(wanted.items()), "Kalshi prices")

    closes, rows = load_closes(), []
    for (day, h), (curve, (index_bid, index_ask)) in fits.items():
        settled = dc.number(markets[day][0].get("expiration_value"))
        if settled is None or day not in closes:
            dropped[day] = "no closing value"
            continue
        # Since July 2026 Kalshi's value is often a fraction of a point off the official close.
        # That only matters if it puts a strike on the other side.
        if any((m["result"] == "yes") != (closes[day] >= m["floor_strike"]) for m in markets[day]):
            dropped[day] = "Kalshi and the official close disagree on a strike"
            continue
        moment, before = entry_time(day, h), len(rows)
        for m in markets[day]:
            strike = float(m["floor_strike"])
            fair = float(curve.fair(strike))
            if not dc.FAIR_RANGE[0] <= fair <= dc.FAIR_RANGE[1]:
                continue
            history = candles(m["ticker"], day)
            quote = dc.kalshi_quote(history, moment)
            if not dc.kalshi_usable(quote):
                continue
            row = {"day": day, "hours": h, "ticker": m["ticker"], "strike": strike, "fair": fair,
                   "kalshi_bid": quote["bid"], "kalshi_ask": quote["ask"], "kalshi_mid": middle(quote),
                   "units": max(float(curve.barrels(strike)), 0.0), "index_bid": index_bid,
                   "index_ask": index_ask, "close": closes[day], "won": int(m["result"] == "yes")}
            for offset in OFFSETS:
                other = dc.kalshi_quote(history, moment + timedelta(minutes=offset))
                row[f"at_{offset}"] = middle(other) if dc.kalshi_usable(other) else np.nan
            rows.append(row)
        if len(rows) == before:
            notes[(day, h)] = f"{h}h: no usable Kalshi quotes"
    if not rows:
        raise SystemExit("No usable strikes were found.")
    table = pd.DataFrame(rows)
    notes = {k: v for k, v in notes.items() if k[0] not in dropped}
    report(table, dropped, notes, len(days), store.spent())
    return table


if __name__ == "__main__":
    # Not every 5-point strike exists every day; Databento warns about each missing one
    warnings.filterwarnings("ignore", message=r"(?is).*resolv.*")
    parser = argparse.ArgumentParser(description="S&P 500 control")
    parser.add_argument("--estimate", action="store_true", help="show prices, download nothing paid")
    options = parser.parse_args()
    databento = dc.make_client()
    run(databento, dc.Store(databento), options.estimate)
