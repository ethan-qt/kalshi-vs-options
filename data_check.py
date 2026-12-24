"""10-day data check for the Kalshi vs CME oil options project.

What it answers: can both markets be lined up at the same minute, on the same
oil contract month, with usable quotes, and what does the data cost?

It never compares Kalshi's price with the options price. That comparison is the
actual test, and the rules must be frozen before anyone sees it.

    python data_check.py --estimate    show prices only, download nothing paid
    python data_check.py               show prices, ask, then download

Kalshi data is free and needs no key. Databento data costs money: every request
is priced first, nothing is downloaded until you type "yes", and the script
refuses to go past BUDGET_USD in total. Downloads are kept, so re-runs are free.
"""

import argparse
import csv
import json
import random
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import requests

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
REPORTS = ROOT / "reports"

ET = ZoneInfo("America/New_York")
UTC = timezone.utc

# ---- Settings, taken from the rules document ----
FIRST_DAY = date(2026, 3, 9)       # first development day
PILOT_DAYS = 10
FULL_DAYS = 200                    # used only to project the full cost
BUDGET_USD = 25.00                 # total for this script, across all runs
ENTRY_HOURS = [24, 12, 6, 3]       # hours before the 2:30pm ET settlement
SETTLE_HOUR, SETTLE_MINUTE = 14, 30
MAX_KALSHI_SPREAD = 0.10
FAIR_RANGE = (0.05, 0.95)
STEP = 0.25                        # option strikes are $0.25 apart
LOOKBACK_MIN = 30                  # how far back to look for the latest quote
SETTLE_TOLERANCE = 0.05            # Kalshi (ICE) vs CME settlement, in dollars
WORKERS = 8                        # Databento downloads running at once
PRICE_WORKERS = 3                  # price checks have a stricter speed limit

KALSHI = "https://external-api.kalshi.com/trade-api/v2"
SERIES = "KXWTI"
DATASET = "GLBX.MDP3"
# CME product code for each weekday's oil option; the week number is added after
WEEKDAY_CODE = {0: "ML", 1: "NL", 2: "WL", 3: "XL", 4: "LO"}
MONTHS = {m: i + 1 for i, m in enumerate(
    "JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split())}


# ================================================================ dates

def option_parent(day):
    """CME code for the oil option expiring on this day, e.g. WL2.OPT = 2nd Wednesday."""
    return f"{WEEKDAY_CODE[day.weekday()]}{(day.day - 1) // 7 + 1}.OPT"


def settle_time(day):
    return datetime(day.year, day.month, day.day, SETTLE_HOUR, SETTLE_MINUTE, tzinfo=ET)


def entry_time(day, hours):
    """Real elapsed hours before settlement, so clock changes are handled."""
    return (settle_time(day).astimezone(UTC) - timedelta(hours=hours)).astimezone(ET)


def cme_closed(moment):
    """CME oil is closed from Friday 5pm to Sunday 6pm ET, and 5pm to 6pm on weekdays."""
    weekday, hour = moment.weekday(), moment.hour
    return (weekday == 5 or (weekday == 6 and hour < 18) or (weekday == 4 and hour >= 17)
            or hour == 17)


# ================================================================ Kalshi (free)

def cached_json(path, fetch):
    if path.exists():
        return json.loads(path.read_text())
    data = fetch()
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(data))
    temp.replace(path)
    return data


def kalshi_get(path, params):
    for attempt in range(7):
        try:
            response = requests.get(KALSHI + path, params=params, timeout=30)
        except (requests.ConnectionError, requests.Timeout):
            time.sleep(2 ** attempt)
            continue
        if response.status_code == 429 or response.status_code >= 500:
            time.sleep(2 ** attempt)
            continue
        response.raise_for_status()
        time.sleep(0.15)  # stay polite to a free service
        return response.json()
    raise SystemExit(f"Kalshi did not answer after 7 tries: {path}")


def ticker_day(ticker):
    """KXWTI-26MAR11, KXWTI-26JUL1514 and KXWTI-26DEC2218 all carry the day after the year."""
    match = re.match(r"KXWTI-(\d{2})([A-Z]{3})(\d{2})", ticker)
    if not match or match[2] not in MONTHS:
        return None
    return date(2000 + int(match[1]), MONTHS[match[2]], int(match[3]))


def pilot_events():
    """{day: event ticker} for the first PILOT_DAYS Kalshi oil days."""
    def fetch():
        tickers, cursor = [], ""
        while True:
            page = kalshi_get("/events", {"series_ticker": SERIES, "limit": 200, "cursor": cursor})
            tickers += [e["event_ticker"] for e in page["events"]]
            cursor = page.get("cursor")
            days = [d for d in map(ticker_day, tickers) if d]
            if not cursor or not page["events"] or min(days) < FIRST_DAY:
                return tickers
    events = {}
    for ticker in cached_json(DATA / "kalshi" / "events.json", fetch):
        day = ticker_day(ticker)
        if day and day >= FIRST_DAY:
            events.setdefault(day, ticker)
    return dict(sorted(events.items())[:PILOT_DAYS])


def kalshi_markets(event):
    def fetch():
        for path in ("/historical/markets", "/markets"):
            markets = kalshi_get(path, {"event_ticker": event, "limit": 1000}).get("markets") or []
            if markets:
                return markets
        return []
    return cached_json(DATA / "kalshi" / f"{event}.json", fetch)


def kalshi_candles(ticker, day, series=SERIES, window=None):
    """One-minute quotes. By default, from the earliest oil entry time up to settlement."""
    start, end = window or (entry_time(day, max(ENTRY_HOURS)) - timedelta(minutes=LOOKBACK_MIN),
                            settle_time(day))
    params = {"start_ts": int(start.timestamp()), "end_ts": int(end.timestamp()),
              "period_interval": 1}

    def fetch():
        for path in (f"/historical/markets/{ticker}/candlesticks",
                     f"/series/{series}/markets/{ticker}/candlesticks"):
            try:
                found = kalshi_get(path, params).get("candlesticks")
            except requests.HTTPError:
                continue
            if found:
                return found
        return []
    return cached_json(DATA / "kalshi" / "candles" / f"{ticker}.json", fetch)


def side_price(candle, side):
    """Older records say 'close', newer ones 'close_dollars'. Both are in dollars."""
    values = candle.get(side) or {}
    value = values.get("close_dollars", values.get("close"))
    return None if value is None else float(value)


def kalshi_quote(candles, moment):
    """Latest bid and ask at or before the moment, and its age in minutes."""
    target = int(moment.timestamp())
    past = [c for c in candles if c["end_period_ts"] <= target]
    if not past:
        return None
    last = max(past, key=lambda c: c["end_period_ts"])
    age = (target - last["end_period_ts"]) / 60
    bid, ask = side_price(last, "yes_bid"), side_price(last, "yes_ask")
    if age > LOOKBACK_MIN or bid is None or ask is None:
        return None
    return {"bid": bid, "ask": ask, "age": age}


def kalshi_usable(quote):
    return bool(quote and quote["bid"] > 0 and quote["ask"] < 1
                and round(quote["ask"] - quote["bid"], 4) <= MAX_KALSHI_SPREAD)


# ================================================================ Databento (paid)

def ask_fresh(prompt):
    """Ask a question, first discarding anything typed before the question appeared."""
    try:
        import termios
        termios.tcflush(sys.stdin, termios.TCIFLUSH)
    except (ImportError, OSError, ValueError):
        pass  # not a Mac or Linux terminal
    except Exception as error:  # termios.error is not an OSError
        if type(error).__module__ != "termios":
            raise
    return input(prompt)


class Progress:
    """Prints lines such as:  [ 8 of 38]  2026-03-11_quotes_24h  about 5 min left"""

    def __init__(self, total, clock=time.monotonic):
        self.total, self.clock = total, clock
        self.done, self.start = 0, clock()

    def step(self, label, extra=""):
        self.done += 1
        left = (self.clock() - self.start) / self.done * (self.total - self.done)
        if self.done == self.total:
            timing = "finished"
        elif left < 60:
            timing = "less than 1 min left"
        else:
            timing = f"about {left / 60:.0f} min left"
        width = len(str(self.total))
        print(f"  [{self.done:>{width}} of {self.total}]  {label:<26} {extra}{timing}", flush=True)


def patient(call, tries=8, wait=time.sleep):
    """Run a Databento request, pausing and retrying if it says "too many requests"."""
    for attempt in range(tries):
        try:
            return call()
        except Exception as error:
            if getattr(error, "http_status", None) != 429 or attempt == tries - 1:
                raise
            wait(min(2 ** attempt, 30) + random.random())   # spread the retries out


class Store:
    """Prices, asks, downloads and caches Databento requests, within a fixed budget."""

    def __init__(self, client, ask=ask_fresh):
        self.client, self.ask = client, ask
        self.folder = DATA / "databento"
        self.log = self.folder / "spend_log.csv"
        self.quoted = 0.0  # price of everything this run needs, cached or not

    def spent(self):
        if not self.log.exists():
            return 0.0
        with self.log.open(newline="") as f:
            return sum(float(row["usd"]) for row in csv.DictReader(f))

    def path(self, name):
        return self.folder / f"{name}.dbn.zst"

    def price(self, request):
        return float(patient(lambda: self.client.metadata.get_cost(**request)))

    def record(self, name, usd):
        new = not self.log.exists()
        with self.log.open("a", newline="") as f:
            writer = csv.writer(f)
            if new:
                writer.writerow(["time", "request", "usd"])
            writer.writerow([datetime.now(UTC).isoformat(timespec="seconds"), name, f"{usd:.6f}"])

    def fetch(self, title, requests_by_name, estimate_only=False):
        """Show the price of each missing request, ask once, then download. True if all are here."""
        todo = {n: r for n, r in requests_by_name.items() if not self.path(n).exists()}
        print(f"\n--- {title} ---")
        if not todo:
            print("Already downloaded: $0.00")
            return True
        print(f"  Checking {len(todo)} prices (free)...", flush=True)
        prices = {}
        with ThreadPoolExecutor(PRICE_WORKERS) as pool:
            for name, price in zip(todo, pool.map(self.price, todo.values())):
                prices[name] = price
                if len(todo) <= 40:
                    print(f"  {name:<32} ${price:.4f}", flush=True)
                elif len(prices) % 100 == 0:
                    print(f"  {len(prices)} of {len(todo)} priced", flush=True)
        total, spent = sum(prices.values()), self.spent()
        self.quoted += total
        if len(todo) > 40:
            REPORTS.mkdir(exist_ok=True)
            pd.Series(prices, name="usd").rename_axis("request").to_csv(REPORTS / "prices.csv")
            print("  Every single price is listed in reports/prices.csv")
        print(f"  {'TOTAL':<32} ${total:.4f}")
        print(f"  Spent so far ${spent:.2f} of the ${BUDGET_USD:.2f} budget")
        if spent + total > BUDGET_USD:
            raise SystemExit("STOPPED: this would go over the budget. Nothing was downloaded.")
        if estimate_only:
            return False
        if self.ask(f'Type "yes" to spend ${total:.4f}: ').strip().lower() != "yes":
            raise SystemExit("Stopped. Nothing was downloaded in this step.")
        self.folder.mkdir(parents=True, exist_ok=True)
        print(f"  Downloading {len(todo)} files. Safe to re-run if it stops.", flush=True)
        progress, lock = Progress(len(todo)), threading.Lock()

        def download(name):
            temp = self.folder / f"partial_{name}.dbn.zst"

            def get():
                temp.unlink(missing_ok=True)
                self.client.timeseries.get_range(**todo[name], path=temp)
            patient(get)            # a refused request sends no data, so it costs nothing
            with lock:      # one at a time, so the spend log stays correct
                self.record(name, prices[name])
                temp.replace(self.path(name))
            return name

        pool, failed = ThreadPoolExecutor(WORKERS), []
        try:
            jobs = {pool.submit(download, name): name for name in todo}
            for job in as_completed(jobs):
                if job.exception():
                    failed.append(f"{jobs[job]}: {job.exception()}")
                    continue
                spent += prices[job.result()]
                progress.step(jobs[job], f"${spent:.2f} spent, ")
        finally:
            pool.shutdown(wait=True, cancel_futures=True)
        if failed:
            print("\n  First problem:", failed[0])
            raise SystemExit(f"{len(failed)} files did not download. Run the same command again; "
                             "finished files are kept and not paid for twice.")
        return True

    def frame(self, name):
        import databento as db
        return db.DBNStore.from_file(self.path(name)).to_df().reset_index()


def contracts_request(day):
    start = datetime(day.year, day.month, day.day, tzinfo=UTC)
    return {"dataset": DATASET, "schema": "definition", "symbols": option_parent(day),
            "stype_in": "parent", "start": start, "end": start + timedelta(days=1)}


def quotes_request(day, hours, lookback=LOOKBACK_MIN):
    moment = entry_time(day, hours).astimezone(UTC)
    # A minute is stamped with its end, and "end" is exclusive, so add one second
    return {"dataset": DATASET, "schema": "bbo-1m", "symbols": option_parent(day),
            "stype_in": "parent", "start": moment - timedelta(minutes=lookback),
            "end": moment + timedelta(seconds=1)}


def settlement_request(day, future):
    start = settle_time(day).astimezone(UTC)
    return {"dataset": DATASET, "schema": "statistics", "symbols": future,
            "stype_in": "raw_symbol", "start": start, "end": start + timedelta(hours=12)}


def read_contracts(frame, day):
    """Calls and puts expiring on this day: instrument_id, type, strike, underlying."""
    if frame.empty:
        return frame
    expires = pd.to_datetime(frame["expiration"], utc=True).dt.tz_convert(ET).dt.date
    kind = frame["instrument_class"].astype(str)
    rows = frame[(expires == day) & kind.isin(["C", "P"])]
    rows = rows.drop_duplicates("instrument_id", keep="last")
    return rows[["instrument_id", "instrument_class", "strike_price", "underlying"]].rename(
        columns={"instrument_class": "type", "strike_price": "strike"})


def read_settlement(frame, day):
    """CME's last published settlement price for this trading day."""
    if frame.empty:
        return None
    rows = frame[frame["stat_type"].astype(int) == 3]  # 3 = settlement price
    rows = rows[pd.to_datetime(rows["ts_ref"], utc=True).dt.date == day].dropna(subset=["price"])
    return None if rows.empty else float(rows.sort_values("ts_recv")["price"].iloc[-1])


def option_mids(contracts, quotes, moment):
    """Middle prices by strike for calls and puts, using two-sided quotes only."""
    rows = quotes[pd.to_datetime(quotes["ts_recv"], utc=True) <= moment]
    rows = rows.sort_values("ts_recv").drop_duplicates("instrument_id", keep="last")
    rows = contracts.merge(rows[["instrument_id", "bid_px_00", "ask_px_00"]], on="instrument_id")
    rows = rows[(rows["bid_px_00"] > 0) & (rows["ask_px_00"] >= rows["bid_px_00"])]
    rows = rows.assign(mid=(rows["bid_px_00"] + rows["ask_px_00"]) / 2,
                       strike=rows["strike"].round(2))
    return (rows[rows["type"] == "C"].set_index("strike")["mid"],
            rows[rows["type"] == "P"].set_index("strike")["mid"])


def call_curve(calls, puts):
    """Call prices by strike. Below the oil price they are built from puts: C = P + F - K."""
    shared = calls.index.intersection(puts.index)
    if len(shared) < 3:
        return None, None
    difference = calls[shared] - puts[shared]
    near = difference.abs().nsmallest(5).index
    forward = float((near.to_series() + difference[near]).median())
    from_puts = puts[puts.index < forward]
    from_puts = from_puts + forward - from_puts.index
    curve = pd.concat([from_puts, calls[calls.index >= forward]]).sort_index()
    return curve[~curve.index.duplicated()], forward


def fair_value(curve, strike):
    """(fair, lower, upper) chance of settling at or above the strike, or None."""
    low, mid, high = (curve.get(round(strike + shift, 2)) for shift in (-STEP, 0, STEP))
    if low is None or high is None:
        return None
    fair = (low - high) / (2 * STEP)
    if mid is None:
        return fair, None, None
    return fair, (mid - high) / STEP, (low - mid) / STEP


# ================================================================ the check

def number(text):
    try:
        return float(text)
    except (TypeError, ValueError):
        return None


def check_day(day, event, store, futures):
    """One report row per entry time."""
    markets = [m for m in kalshi_markets(event)
               if m.get("strike_type") == "greater" and m.get("floor_strike") is not None]
    kalshi_value = number(markets[0].get("expiration_value")) if markets else None
    contracts = read_contracts(store.frame(f"{day}_contracts"), day)
    future = futures.get(day)
    cme_value = read_settlement(store.frame(f"{day}_settlement"), day) if future else None
    same_price = (kalshi_value is not None and cme_value is not None
                  and abs(kalshi_value - cme_value) <= SETTLE_TOLERANCE)
    base = {"day": day.isoformat(), "kalshi_event": event, "option": option_parent(day)[:-4],
            "future": future or "", "option_contracts": len(contracts),
            "kalshi_settle": kalshi_value, "cme_settle": cme_value, "same_settle": same_price}
    rows = []
    for hours in ENTRY_HOURS:
        moment = entry_time(day, hours)
        row = {**base, "hours_before": hours, "entry_et": moment.strftime("%a %m-%d %H:%M"),
               "kalshi_strikes": len(markets), "kalshi_usable": 0, "kalshi_age_min": None,
               "option_strikes": 0, "usable_strikes": 0, "bad_shape": 0, "note": ""}
        rows.append(row)
        quotes = {round(m["floor_strike"] + 0.01, 2):
                  kalshi_quote(kalshi_candles(m["ticker"], day), moment) for m in markets}
        usable = {k: q for k, q in quotes.items() if kalshi_usable(q)}
        row["kalshi_usable"] = len(usable)
        if usable:
            row["kalshi_age_min"] = float(pd.Series([q["age"] for q in usable.values()]).median())
        if cme_closed(moment):
            row["note"] = "CME closed"
            continue
        if contracts.empty:
            row["note"] = "no option expires this day"
            continue
        frame = store.frame(f"{day}_quotes_{hours}h")
        if frame.empty:
            row["note"] = "no option quotes"
            continue
        curve, _ = call_curve(*option_mids(contracts, frame, moment))
        if curve is None:
            row["note"] = "too few two-sided option quotes"
            continue
        row["option_strikes"] = len(curve)
        for strike in usable:
            value = fair_value(curve, strike)
            if value is None:
                continue
            fair, lower, upper = value
            if FAIR_RANGE[0] <= fair <= FAIR_RANGE[1]:
                row["usable_strikes"] += 1
                if lower is not None and lower > upper + 1e-9:
                    row["bad_shape"] += 1  # option mids that contradict each other
    return rows


def write_report(rows, spent):
    table = pd.DataFrame(rows)
    REPORTS.mkdir(exist_ok=True)
    table.to_csv(REPORTS / "data_check.csv", index=False)
    days = table.drop_duplicates("day")
    print("\n================ RESULT ================")
    print("\nDoes each day line up on the same oil contract?")
    print(days[["day", "option", "future", "option_contracts", "kalshi_settle",
                "cme_settle", "same_settle"]].to_string(index=False))
    print("\nStrikes usable on BOTH sides, by hours before settlement:")
    print(table.pivot(index="day", columns="hours_before", values="usable_strikes")
          [ENTRY_HOURS].to_string())
    notes = table[table["note"] != ""]
    if len(notes):
        print("\nNotes:")
        print(notes[["day", "hours_before", "entry_et", "note"]].to_string(index=False))
    main = table[(table["hours_before"] == 6) & table["same_settle"]]
    matched, enough = int(days["same_settle"].sum()), int((main["usable_strikes"] >= 3).sum())
    print(f"\nDays where Kalshi and CME settled at the same price: {matched} of {len(days)}")
    print(f"Of those, days with 3+ usable strikes at 6 hours: {enough}")
    print(f"Spent on Databento so far: ${spent:.2f}")
    print(f"Rough cost of all {FULL_DAYS} days at this rate: ${spent / len(days) * FULL_DAYS:.2f}")
    print("\nSaved to reports/data_check.csv. No Kalshi-vs-options gap was calculated.")


def run(store, estimate_only=False):
    events = pilot_events()
    if len(events) < PILOT_DAYS:
        raise SystemExit(f"Only found {len(events)} Kalshi days, expected {PILOT_DAYS}.")
    print(f"Days: {min(events)} to {max(events)} ({len(events)} days)")

    contracts = {f"{d}_contracts": contracts_request(d) for d in events}
    quotes = {f"{d}_quotes_{h}h": quotes_request(d, h)
              for d in events for h in ENTRY_HOURS if not cme_closed(entry_time(d, h))}
    have = store.fetch("Step 1 of 3: list of oil options", contracts, estimate_only)
    if estimate_only:
        store.fetch("Step 2 of 3: option quotes", quotes, True)
        print(f"\nEstimate for steps 1 and 2: ${store.quoted:.4f}")
        print("Step 3 (settlement prices) is priced after step 1. Nothing was downloaded.")
        return None

    print("\nReading Kalshi quotes (free, takes a few minutes the first time)...")
    progress = Progress(len(events))
    for day, event in events.items():
        for market in kalshi_markets(event):
            if market.get("strike_type") == "greater":
                kalshi_candles(market["ticker"], day)
        progress.step(f"Kalshi {day}")

    store.fetch("Step 2 of 3: option quotes", quotes)
    futures = {}
    for day in events:
        found = read_contracts(store.frame(f"{day}_contracts"), day)
        if have and not found.empty:
            futures[day] = found["underlying"].mode()[0]
    store.fetch("Step 3 of 3: CME settlement prices",
                {f"{d}_settlement": settlement_request(d, f) for d, f in futures.items()})
    rows = [row for day, event in events.items() for row in check_day(day, event, store, futures)]
    write_report(rows, store.spent())
    return rows


def make_client():
    import databento as db
    from dotenv import dotenv_values
    env = ROOT / ".env"
    if not env.exists() or env.stat().st_size == 0:
        raise SystemExit("The .env file is missing or empty. Paste the key line in and save the file.")
    key = (dotenv_values(env).get("DATABENTO_API_KEY") or "").strip()
    if not key.startswith("db-"):
        raise SystemExit("No Databento key found. The .env file needs: DATABENTO_API_KEY=db-...")
    return db.Historical(key)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="10-day data check")
    parser.add_argument("--estimate", action="store_true", help="show prices, download nothing paid")
    options = parser.parse_args()
    if sys.version_info < (3, 10):
        raise SystemExit("Please use Python 3.10 or newer.")
    run(Store(make_client()), options.estimate)
