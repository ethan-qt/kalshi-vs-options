"""Backtest of the frozen rules on the DEVELOPMENT days only (Mar 9 to Oct 8, 2026).

The held-back days (from Oct 9) cannot be loaded by this file. Results here are
for finding mistakes in the code. They are not the final answer.

    python backtest.py --estimate    show prices only, download nothing paid
    python backtest.py               show prices, ask, download, then run the test

Kalshi and the oil volatility index (OVX, from FRED) are free.
"""

import argparse
import io
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta

import numpy as np
import pandas as pd
import requests
from scipy.special import ndtr

import data_check as dc
import smile

# ---- Settings, taken from the frozen rules document ----
FIRST_DAY, LAST_DAY = date(2026, 3, 9), date(2026, 10, 8)
HELD_BACK_FROM = date(2026, 10, 9)
HOURS = [12, 6, 3]
MAIN_HOUR = 6
TRIGGER = 0.01                    # gap needed after all costs, in dollars
OTHER_TRIGGERS = [0.0, 0.02, 0.03]
KALSHI_FEE = 0.07
FUTURES_FEE = 0.01                # per barrel, each way
OPTION_LEG_FEE = 2.50 / 1000      # per barrel: $2.50 per 1,000-barrel contract
RIVAL_RANGE = (0.05, 0.20)
LOOKBACK = 5                      # minutes
RESAMPLES, SEED = 10_000, 42

# Mondays in this window when a US holiday moves the oil report from Wednesday to Thursday
HOLIDAY_MONDAYS = {date(2026, 5, 25), date(2026, 9, 7)}
MONTH_NAMES = ("January February March April May June July August September October "
               "November December").split()
MONTH_CODES = "FGHJKMNQUVXZ"      # CME letter for each delivery month


# ================================================================ days

def allowed(day):
    """The one gate every day passes through before anything is requested."""
    if day >= HELD_BACK_FROM or not FIRST_DAY <= day <= LAST_DAY:
        raise SystemExit(f"{day} is not a development day. The held-back days stay closed.")
    return day


def development_events():
    """{day: Kalshi event} for every development day."""
    dc.pilot_events()             # saves the event list the first time
    events = {}
    for ticker in dc.json.loads((dc.DATA / "kalshi" / "events.json").read_text()):
        day = dc.ticker_day(ticker)
        if day and FIRST_DAY <= day <= LAST_DAY:
            events.setdefault(allowed(day), ticker)
    return dict(sorted(events.items()))


def degraded_days(client):
    rows = client.metadata.get_dataset_condition(
        dataset=dc.DATASET, start_date=FIRST_DAY, end_date=LAST_DAY)
    return {date.fromisoformat(str(r["date"])[:10]) for r in rows if r["condition"] != "available"}


def kalshi_month(markets):
    """(year, month) of the oil contract named in Kalshi's rules, or None if not named.

    Only the main rule text is read: the longer notes mention other months as examples.
    """
    for market in markets:
        found = re.search(rf"\(({'|'.join(MONTH_NAMES)}) (20\d\d) contract\)",
                          market.get("rules_primary") or "")
        if found:
            return int(found[2]), MONTH_NAMES.index(found[1]) + 1
    return None


def future_month(future, day):
    """CLQ6 -> (2026, 8). One-digit years mean the nearest matching year."""
    found = re.fullmatch(r"CL([FGHJKMNQUVXZ])(\d{1,2})", future)
    if not found:
        return None
    year = day.year - day.year % 10 + int(found[2]) if len(found[2]) == 1 else 2000 + int(found[2])
    if year < day.year:
        year += 10
    return year, MONTH_CODES.index(found[1]) + 1


def report_day(day):
    """Is the weekly US oil inventory report (10:30am ET) published this day?"""
    monday = day - timedelta(days=day.weekday())
    return day.weekday() == (3 if monday in HOLIDAY_MONDAYS else 2)


def above_markets(event):
    return [m for m in dc.kalshi_markets(event)
            if m.get("strike_type") == "greater" and m.get("floor_strike") is not None
            and m.get("result") in ("yes", "no")]


# ================================================================ prices

def quotes_name(store, day, hours):
    """The March check already bought a longer window, so use that instead of paying again."""
    longer = f"{day}_quotes_{hours}h"
    return longer if store.path(longer).exists() else f"{day}_quotes_{hours}h_5min"


def latest(frame, moment):
    """Last quote per instrument in the 5 minutes up to the entry time. Never later."""
    if frame.empty:
        return frame
    stamp = pd.to_datetime(frame["ts_recv"], utc=True)
    rows = frame[(stamp <= moment) & (stamp > pd.Timestamp(moment) - pd.Timedelta(minutes=LOOKBACK))]
    rows = rows.sort_values("ts_recv").drop_duplicates("instrument_id", keep="last")
    return rows[(rows["bid_px_00"] > 0) & (rows["ask_px_00"] >= rows["bid_px_00"])]


def option_quotes(contracts, frame, moment):
    rows = latest(frame, moment)
    if rows.empty or contracts.empty:
        return pd.DataFrame(columns=["type", "strike", "bid", "ask"])
    rows = contracts.merge(rows[["instrument_id", "bid_px_00", "ask_px_00"]], on="instrument_id")
    rows = rows.rename(columns={"bid_px_00": "bid", "ask_px_00": "ask"})
    return (rows.assign(strike=rows["strike"].astype(float).round(2), type=rows["type"].astype(str))
            [["type", "strike", "bid", "ask"]].drop_duplicates(["type", "strike"]))


def load_ovx():
    """Oil volatility index by date. The request itself ends on the last development day."""
    path = dc.DATA / "ovx.csv"
    if not path.exists():
        answer = requests.get("https://fred.stlouisfed.org/graph/fredgraph.csv", timeout=60, params={
            "id": "OVXCLS", "cosd": str(FIRST_DAY - timedelta(days=14)), "coed": str(LAST_DAY)})
        answer.raise_for_status()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(answer.text)
    table = pd.read_csv(io.StringIO(path.read_text()), na_values=".").dropna()
    return {date.fromisoformat(d): float(v) for d, v in table.itertuples(index=False)}


def ovx_chance(forward, strike, volatility, hours):
    sd = volatility / 100 * np.sqrt(hours / smile.YEAR_HOURS)
    return float(ndtr(np.log(forward / strike) / sd - sd / 2))


def spread_quotes(rows, strike):
    """What a $1-wide call spread around the strike can be sold and bought for, or (None, None).

    A put spread gives the same payoff, so the better of the two is used.
    """
    low, high = round(strike - 0.5, 2), round(strike + 0.5, 2)
    quotes = rows.set_index(["type", "strike"])
    sell, buy = [], []
    if ("C", low) in quotes.index and ("C", high) in quotes.index:
        a, b = quotes.loc[("C", low)], quotes.loc[("C", high)]
        sell.append(a["bid"] - b["ask"])
        buy.append(a["ask"] - b["bid"])
    if ("P", low) in quotes.index and ("P", high) in quotes.index:
        a, b = quotes.loc[("P", low)], quotes.loc[("P", high)]
        sell.append(1 - (b["ask"] - a["bid"]))
        buy.append(1 - (b["bid"] - a["ask"]))
    return (max(sell), min(buy)) if sell else (None, None)


# ================================================================ one row per strike

def day_rows(day, markets, contracts, future_id_frames, quote_frames, cme_settle, ovx):
    """Everything known about each strike at each entry time, plus the final outcome."""
    rows, notes = [], {}
    earlier = [d for d in ovx if d < day]
    volatility = ovx[max(earlier)] if earlier else np.nan
    for hours in HOURS:
        moment = dc.entry_time(day, hours)
        options = option_quotes(contracts, quote_frames[hours], moment)
        curve, why = smile.fit(options) if len(options) else (None, "no option quotes")
        if curve is None:
            notes[hours] = why
            continue
        future = latest(future_id_frames[hours], moment)
        if future.empty:
            notes[hours] = "no futures quote"
            continue
        future = future.iloc[-1]
        for market in markets:
            strike = round(float(market["floor_strike"]) + 0.01, 2)
            quote = dc.kalshi_quote(dc.kalshi_candles(market["ticker"], day), moment)
            if not dc.kalshi_usable(quote):
                continue
            sell, buy = spread_quotes(options, strike)
            rows.append({
                "day": day, "hours": hours, "ticker": market["ticker"], "strike": strike,
                "kalshi_bid": quote["bid"], "kalshi_ask": quote["ask"],
                "fair": float(curve.fair(strike)), "barrels": max(float(curve.barrels(strike)), 0.0),
                "ovx_fair": ovx_chance(curve.forward, strike, volatility, hours),
                "future_bid": float(future["bid_px_00"]), "future_ask": float(future["ask_px_00"]),
                "spread_sell": sell, "spread_buy": buy, "cme_settle": cme_settle,
                "won": int(market["result"] == "yes"), "report_day": report_day(day)})
        if not any(r["hours"] == hours for r in rows):
            notes[hours] = "no usable Kalshi quotes"
    return rows, notes


# ================================================================ trades

def fee(price):
    return KALSHI_FEE * price * (1 - price)


def score(rows, side):
    """Profit in dollars per $1 Kalshi contract. side = +1 buys Yes, -1 buys No."""
    side = pd.Series(side, index=rows.index)
    price = rows["kalshi_ask"].where(side > 0, rows["kalshi_bid"])
    unhedged = side * (rows["won"] - price) - fee(price)

    middle = (rows["future_bid"] + rows["future_ask"]) / 2
    gap = rows["future_ask"] - rows["future_bid"]
    hedge_cost = rows["barrels"] * (gap + 2 * FUTURES_FEE)      # half the gap in, half out
    futures = -side * rows["barrels"] * (rows["cme_settle"] - middle) - hedge_cost

    payoff = (rows["cme_settle"] - (rows["strike"] - 0.5)).clip(0, 1)
    sell, buy = rows["spread_sell"].astype(float), rows["spread_buy"].astype(float)
    spread = (sell - payoff).where(side > 0, payoff - buy) - 2 * OPTION_LEG_FEE
    return pd.DataFrame({
        "side": side, "expected": side * (rows["fair"] - price) - fee(price) - hedge_cost,
        "hedged": unhedged + futures, "unhedged": unhedged, "option_hedged": unhedged + spread})


def tradable(table):
    return table[table["fair"].between(*dc.FAIR_RANGE)]


def find_trades(table, trigger=TRIGGER):
    """At most one trade per strike and entry time, on whichever side looks cheap."""
    rows = tradable(table)
    yes, no = score(rows, 1), score(rows, -1)
    best = yes.where(yes["expected"] >= no["expected"], no)
    # Rounding guard: a gap of exactly the trigger counts
    return rows.join(best)[best["expected"] >= trigger - 1e-9]


def rival_trades(table, days):
    """Sell every contract priced from 5 to 20 cents, on the same days, with the same hedge."""
    middle = (table["kalshi_bid"] + table["kalshi_ask"]) / 2
    rows = table[middle.between(RIVAL_RANGE[0] - 1e-9, RIVAL_RANGE[1] + 1e-9)
                 & table["day"].isin(days)]
    return rows.join(score(rows, -1))


def split_days(table, trades, ice):
    """Days when the ICE and CME prices land on opposite sides of a strike that was traded."""
    if trades.empty:
        return set()
    return set(trades[(trades["day"].map(ice) >= trades["strike"])
                      != (trades["cme_settle"] >= trades["strike"])]["day"])


# ================================================================ statistics

def day_range(daily):
    """Average over days, with a 95% range from resampling whole days."""
    daily = np.asarray(pd.Series(daily, dtype=float).dropna())
    if len(daily) == 0:
        return np.nan, np.nan, np.nan
    picks = np.random.default_rng(SEED).integers(0, len(daily), (RESAMPLES, len(daily)))
    low, high = np.percentile(daily[picks].mean(axis=1), [2.5, 97.5])
    return daily.mean(), low, high


def summary_row(label, trades, column="hedged"):
    trades = trades.dropna(subset=[column])
    average, low, high = day_range(trades.groupby("day")[column].mean() * 100)
    return {"test": label, "days": trades["day"].nunique(), "trades": len(trades),
            "avg_cents": average, "low": low, "high": high}


def accuracy(table):
    rows = tradable(table)
    out = []
    for hours, group in rows.groupby("hours"):
        middle = (group["kalshi_bid"] + group["kalshi_ask"]) / 2
        misses = pd.DataFrame({"day": group["day"], "options": (group["fair"] - group["won"]) ** 2,
                               "ovx": (group["ovx_fair"] - group["won"]) ** 2,
                               "kalshi": (middle - group["won"]) ** 2}).groupby("day").mean()
        line = {"hours": hours, "days": len(misses), "strikes": len(group),
                **misses.mean().round(4).to_dict()}
        for other in ("ovx", "kalshi"):
            _, low, high = day_range(misses["options"] - misses[other])
            line[f"options_minus_{other}"] = f"{low:+.4f} to {high:+.4f}"
        out.append(line)
    return pd.DataFrame(out).sort_values("hours", ascending=False)


def results(table):
    """(profit table, accuracy table, trades at the main trigger)."""
    trades = find_trades(table)
    main = trades[trades["hours"] == MAIN_HOUR]
    at_main = table[table["hours"] == MAIN_HOUR]
    lines = [summary_row(f"MAIN: {MAIN_HOUR}h, futures hedge", main),
             summary_row(f"{MAIN_HOUR}h, no hedge", main, "unhedged"),
             summary_row(f"{MAIN_HOUR}h, option hedge", main, "option_hedged")]
    lines += [summary_row(f"{h}h, futures hedge", trades[trades["hours"] == h])
              for h in HOURS if h != MAIN_HOUR]
    lines += [summary_row(f"{MAIN_HOUR}h, trigger {t * 100:.0f}c", find_trades(at_main, t))
              for t in OTHER_TRIGGERS]
    lines += [summary_row("Rival: sell 5-20c", rival_trades(at_main, set(main["day"]))),
              summary_row("Side: oil report days", main[main["report_day"].astype(bool)]),
              summary_row("Side: other days", main[~main["report_day"].astype(bool)])]
    return pd.DataFrame(lines), accuracy(table), trades


def checks(profit):
    """The rules' five checks. On development days they are only a preview."""
    p = profit.set_index("test")
    main, rival = p.iloc[0], p.loc["Rival: sell 5-20c"]
    others = [p.loc[f"{h}h, futures hedge", "avg_cents"] for h in HOURS if h != MAIN_HOUR]
    return {"1. Average profit above zero": main["avg_cents"] > 0,
            "2. Whole 95% range above zero": main["low"] > 0,
            "3. At least 20 days with a trade": main["days"] >= 20,
            "4. Above zero at 12h and 3h too": all(x > 0 for x in others),
            "5. Beats the simple rival": not main["avg_cents"] <= rival["avg_cents"]
                                         and not np.isnan(main["avg_cents"])}


# ================================================================ run

def write_report(table, dropped, notes, total_days, spent):
    profit, brier, trades = results(table)
    dc.REPORTS.mkdir(exist_ok=True)
    table.to_csv(dc.REPORTS / "backtest_strikes.csv", index=False)
    trades.to_csv(dc.REPORTS / "backtest_trades.csv", index=False)
    pd.DataFrame(sorted(dropped.items()), columns=["day", "reason"]).to_csv(
        dc.REPORTS / "backtest_dropped_days.csv", index=False)
    text = ["DEVELOPMENT DAYS ONLY. For finding mistakes, not the final answer.", "",
            f"Kalshi days: {total_days}. Dropped: {len(dropped)}. Tested: {table['day'].nunique()}."]
    text += [f"  {n:>3}  {why}" for why, n in pd.Series(dropped, dtype=object).value_counts().items()]
    text += ["", "Entry times skipped on the remaining days:"]
    text += [f"  {n:>3}  {h}h: {why}" for (h, why), n in
             pd.Series([(h, w) for day in notes.values() for h, w in day.items()],
                       dtype=object).value_counts().items()] or ["  none"]
    text += ["", "PROFIT, in cents per $1 contract after all costs (low/high = 95% range):", "",
             profit.round(2).to_string(index=False, na_rep="-"), "",
             "ACCURACY, average squared miss (lower is better). A range fully below zero",
             "means options were reliably better than the other forecast:", "",
             brier.to_string(index=False), "", "The five checks, as a preview:"]
    text += [f"  {'yes' if ok else 'NO ':<4}{name}" for name, ok in checks(profit).items()]
    text += ["", f"Spent on Databento so far: ${spent:.2f}"]
    (dc.REPORTS / "backtest_summary.txt").write_text("\n".join(text) + "\n")
    print("\n================ RESULT ================\n" + "\n".join(text))
    print("\nSaved in the reports folder, starting with backtest_summary.txt")


def read_kalshi(events):
    """Free. Four requests at a time; everything is saved, so this is slow only once."""
    with ThreadPoolExecutor(4) as pool:
        markets = dict(zip(events, pool.map(above_markets, events.values())))
        jobs = [(m["ticker"], day) for day, found in markets.items() for m in found
                if not (dc.DATA / "kalshi" / "candles" / f"{m['ticker']}.json").exists()]
        if jobs:
            print(f"\nReading {len(jobs)} Kalshi price histories (free)...", flush=True)
            progress = dc.Progress(len(jobs))
            for i, _ in enumerate(pool.map(lambda job: dc.kalshi_candles(*job), jobs), 1):
                if i % 50 == 0 or i == len(jobs):
                    progress.done = i - 1
                    progress.step("Kalshi")
    return markets


def run(client, store, estimate_only=False):
    events = development_events()
    total_days, dropped, notes = len(events), {}, {}
    print(f"Development days: {min(events)} to {max(events)} ({total_days} days)")
    bad = degraded_days(client)
    dropped.update({d: "Databento marks the data as degraded" for d in events if d in bad})
    live = [d for d in events if d not in dropped]

    store.fetch("Step 1 of 2: list of oil options",
                {f"{d}_contracts": dc.contracts_request(allowed(d)) for d in live}, estimate_only)

    def quote_requests(days):
        return {quotes_name(store, d, h): dc.quotes_request(allowed(d), h, LOOKBACK)
                for d in days for h in HOURS if not dc.cme_closed(dc.entry_time(d, h))}

    if estimate_only:
        store.fetch("Step 2 of 2: option quotes", quote_requests(live), True)
        print(f"\nEstimate: ${store.quoted:.2f}, plus a few cents for futures prices, which can only")
        print("be priced after step 1. Nothing was downloaded.")
        return None

    markets = read_kalshi({d: events[d] for d in live})
    contracts, futures = {}, {}
    for day in live:
        contracts[day] = dc.read_contracts(store.frame(f"{day}_contracts"), day)
        if contracts[day].empty:
            dropped[day] = "no CME option expires that day"
        elif not markets[day]:
            dropped[day] = "no settled Kalshi contracts"
        else:
            futures[day] = str(contracts[day]["underlying"].mode()[0])
            named = kalshi_month(markets[day])
            if named and named != future_month(futures[day], day):
                dropped[day] = "different oil contract months"
    live = [d for d in live if d not in dropped]

    needed = quote_requests(live)
    for d in live:
        needed[f"{d}_settlement"] = dc.settlement_request(allowed(d), futures[d])
        for h in HOURS:
            if not dc.cme_closed(dc.entry_time(d, h)):
                needed[f"{d}_future_{h}h_5min"] = {**dc.quotes_request(allowed(d), h, LOOKBACK),
                                                   "symbols": futures[d], "stype_in": "raw_symbol"}
    store.fetch("Step 2 of 2: option quotes, futures quotes, settlement prices", needed)

    ovx, rows, ice = load_ovx(), [], {}
    print("\nFitting the option curves and testing (free)...", flush=True)
    progress = dc.Progress(len(live))
    for day in live:
        ice[day] = dc.number(markets[day][0].get("expiration_value"))
        cme = dc.read_settlement(store.frame(f"{day}_settlement"), day)
        if cme is None or ice[day] is None:
            dropped[day] = "no settlement price"
        elif abs(cme - ice[day]) > dc.SETTLE_TOLERANCE:
            # Checked even when Kalshi names the right month: on Jun 15 its rules said July,
            # but it settled at $76.05 while July oil settled at $80.75
            dropped[day] = ("Kalshi settled on a different contract's price" if kalshi_month(markets[day])
                            else "different oil contract months")
        else:
            def frames(name_for):
                return {h: store.frame(name_for(h)) if store.path(name_for(h)).exists()
                        else pd.DataFrame() for h in HOURS}
            found, notes[day] = day_rows(
                day, markets[day], contracts[day], frames(lambda h: f"{day}_future_{h}h_5min"),
                frames(lambda h: quotes_name(store, day, h)), cme, ovx)
            rows += found
        progress.step(str(day))
    if not rows:
        raise SystemExit("No usable strikes were found.")
    table = pd.DataFrame(rows)
    for day in split_days(table, find_trades(table), ice):
        dropped[day] = "ICE and CME prices on opposite sides of a traded strike"
        notes.pop(day, None)
    table = table[~table["day"].isin(dropped)].reset_index(drop=True)
    write_report(table, dropped, notes, total_days, store.spent())
    return table


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Backtest on the development days")
    parser.add_argument("--estimate", action="store_true", help="show prices, download nothing paid")
    options = parser.parse_args()
    databento = dc.make_client()
    run(databento, dc.Store(databento), options.estimate)
