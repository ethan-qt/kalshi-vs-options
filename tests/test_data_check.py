"""Offline tests with made-up data. No network, no key, no cost.  Run: python -m pytest -q"""
import json
import sys
from datetime import date, datetime, timedelta, timezone
from math import erf, exp, log, sqrt
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import data_check as dc

UTC = timezone.utc
N = lambda x: 0.5 * (1 + erf(x / sqrt(2)))


def black(f, k, vol, t):
    s = vol * sqrt(t)
    d1 = log(f / k) / s + s / 2
    return f * N(d1) - k * N(d1 - s)


@pytest.fixture(autouse=True)
def folders(tmp_path, monkeypatch):
    monkeypatch.setattr(dc, "DATA", tmp_path / "data")
    monkeypatch.setattr(dc, "REPORTS", tmp_path / "reports")


def test_option_codes():
    assert dc.option_parent(date(2026, 3, 9)) == "ML2.OPT"    # 2nd Monday
    assert dc.option_parent(date(2026, 3, 11)) == "WL2.OPT"
    assert dc.option_parent(date(2026, 3, 20)) == "LO3.OPT"   # 3rd Friday


def test_ticker_dates():
    assert dc.ticker_day("KXWTI-26MAR11") == date(2026, 3, 11)
    assert dc.ticker_day("KXWTI-26JUL1514") == date(2026, 7, 15)
    assert dc.ticker_day("KXWTI-26DEC2218") == date(2026, 12, 22)
    assert dc.ticker_day("OTHER-1") is None


def test_entry_times_and_closures():
    assert dc.entry_time(date(2026, 3, 11), 6).strftime("%H:%M") == "08:30"
    assert dc.cme_closed(dc.entry_time(date(2026, 3, 16), 24))       # Sunday 2:30pm
    assert not dc.cme_closed(dc.entry_time(date(2026, 3, 16), 12))   # Monday 2:30am


def test_kalshi_quote_never_looks_ahead_and_drops_stale():
    t = datetime(2026, 3, 11, 12, 30, tzinfo=UTC)
    ts = int(t.timestamp())
    c = lambda s, b, a: {"end_period_ts": s, "yes_bid": {"close": b}, "yes_ask": {"close": a}}
    assert dc.kalshi_quote([c(ts - 60, "0.36", "0.38"), c(ts + 60, "0.90", "0.95")], t)["bid"] == 0.36
    assert dc.kalshi_quote([c(ts - 3600, "0.36", "0.38")], t) is None
    assert dc.kalshi_usable({"bid": 0.30, "ask": 0.40, "age": 0})
    assert not dc.kalshi_usable({"bid": 0.0, "ask": 0.02, "age": 0})
    assert not dc.kalshi_usable({"bid": 0.30, "ask": 0.41, "age": 0})


def test_fair_value_recovers_known_probability():
    f, vol, t = 88.4, 0.45, 6 / 24 / 365
    strikes = [round(80 + 0.25 * i, 2) for i in range(69)]
    calls = pd.Series({k: black(f, k, vol, t) for k in strikes})
    puts = pd.Series({k: black(f, k, vol, t) - f + k for k in strikes})
    curve, forward = dc.call_curve(calls, puts)
    assert forward == pytest.approx(f, abs=1e-6)
    for k in (87.5, 88.5, 89.0):
        s = vol * sqrt(t)
        truth = N(log(f / k) / s - s / 2)
        fair, low, high = dc.fair_value(curve, k)
        assert fair == pytest.approx(truth, abs=0.01)
        assert low <= truth <= high


class FakeClient:
    def __init__(self, cost):
        self.downloads = 0
        self.metadata = SimpleNamespace(get_cost=lambda **k: cost)
        self.timeseries = SimpleNamespace(get_range=self.get)

    def get(self, path, **request):
        self.downloads += 1
        Path(path).write_text("x")


REQ = {"a": {}, "b": {}}


def test_estimate_downloads_nothing():
    client = FakeClient(0.01)
    assert dc.Store(client, ask=lambda _: "yes").fetch("t", REQ, estimate_only=True) is False
    assert client.downloads == 0


def test_anything_but_yes_downloads_nothing():
    client = FakeClient(0.01)
    with pytest.raises(SystemExit):
        dc.Store(client, ask=lambda _: "y").fetch("t", REQ)
    assert client.downloads == 0


def test_budget_blocks_and_counts_earlier_runs():
    client = FakeClient(8.0)
    dc.Store(client, ask=lambda _: "yes").fetch("t", REQ)          # $16 spent
    assert client.downloads == 2
    again = dc.Store(client, ask=lambda _: "yes")
    assert again.spent() == pytest.approx(16)
    with pytest.raises(SystemExit, match="budget"):
        again.fetch("t", {"c": {}, "d": {}})                       # +$16 would be $32
    assert client.downloads == 2
    assert again.fetch("t", REQ) is True                           # cached, free
    assert client.downloads == 2


def test_whole_day_and_no_gap_is_reported(monkeypatch, capsys):
    day, event, f, vol = date(2026, 3, 11), "KXWTI-26MAR11", 88.4, 0.6
    strikes = [round(80 + 0.25 * i, 2) for i in range(69)]
    defs, ids = [], {}
    for i, (kind, k) in enumerate((c, k) for c in "CP" for k in strikes):
        ids[(kind, k)] = i
        defs.append({"instrument_id": i, "instrument_class": kind, "strike_price": k,
                     "underlying": "CLJ6", "expiration": pd.Timestamp("2026-03-11 18:30", tz="UTC")})
    frames = {f"{day}_contracts": pd.DataFrame(defs),
              f"{day}_settlement": pd.DataFrame([
                  {"stat_type": 3, "ts_ref": pd.Timestamp("2026-03-11", tz="UTC"), "price": 87.25,
                   "ts_recv": pd.Timestamp("2026-03-11 21:00", tz="UTC")},
                  {"stat_type": 9, "ts_ref": pd.Timestamp("2026-03-11", tz="UTC"), "price": 1.0,
                   "ts_recv": pd.Timestamp("2026-03-11 22:00", tz="UTC")}])}
    candles = []
    for hours in dc.ENTRY_HOURS:
        moment, t = dc.entry_time(day, hours), hours / 24 / 365
        rows = []
        for (kind, k), i in ids.items():
            value = black(f, k, vol, t) - (f - k if kind == "P" else 0)
            value = max(round(value, 2), 0.01)
            rows.append({"instrument_id": i, "bid_px_00": value, "ask_px_00": value + 0.01,
                         "ts_recv": pd.Timestamp(moment)})
            rows.append({"instrument_id": i, "bid_px_00": 50.0, "ask_px_00": 51.0,   # later: ignore
                         "ts_recv": pd.Timestamp(moment) + pd.Timedelta(minutes=1)})
        frames[f"{day}_quotes_{hours}h"] = pd.DataFrame(rows)
        candles.append({"end_period_ts": int(moment.timestamp()),
                        "yes_bid": {"close": "0.40"}, "yes_ask": {"close": "0.42"}})
    markets = [{"ticker": f"{event}-T{k}", "strike_type": "greater", "floor_strike": k,
                "expiration_value": "87.25"} for k in (86.99, 87.99, 88.99, 89.99)]
    monkeypatch.setattr(dc, "kalshi_markets", lambda e: markets)
    monkeypatch.setattr(dc, "kalshi_candles", lambda t, d: candles)
    store = SimpleNamespace(frame=lambda name: frames[name])
    rows = dc.check_day(day, event, store, {day: "CLJ6"})
    assert [r["hours_before"] for r in rows] == dc.ENTRY_HOURS
    assert all(r["same_settle"] and r["usable_strikes"] >= 2 and not r["note"] for r in rows)
    dc.write_report(rows, 0.5)
    text = capsys.readouterr().out
    saved = (dc.REPORTS / "data_check.csv").read_text().splitlines()[0]
    assert "gap" not in saved and "fair" not in saved
    assert "1 of 1" in text


def test_requests_match_the_real_library():
    import inspect
    import databento as db
    client = db.Historical("db-" + "a" * 29)
    day = date(2026, 3, 11)
    for request in (dc.contracts_request(day), dc.quotes_request(day, 6),
                    dc.settlement_request(day, "CLJ6")):
        inspect.signature(client.metadata.get_cost).bind(**request)
        inspect.signature(client.timeseries.get_range).bind(**request, path="x")


def test_early_typing_is_ignored():
    """A 'yes' typed before the question must not approve a purchase."""
    pty = pytest.importorskip("pty")
    import os, subprocess, time
    leader, follower = pty.openpty()
    code = ("import sys,time; sys.path.insert(0, %r); import data_check as d; print('ready', flush=True);"
            "time.sleep(1.5); print('ANSWER=' + d.ask_fresh('Q? '), flush=True)"
            % str(Path(dc.__file__).parent))
    process = subprocess.Popen([sys.executable, "-c", code], stdin=follower,
                               stdout=subprocess.PIPE, text=True)
    assert process.stdout.readline().strip() == "ready"
    os.write(leader, b"yes\n")           # typed too early
    time.sleep(2.5)
    os.write(leader, b"later\n")         # typed after the question
    out, _ = process.communicate(timeout=20)
    assert "ANSWER=later" in out


def test_progress_lines(capsys):
    ticks = iter([0, 60, 120, 180])
    progress = dc.Progress(3, clock=lambda: next(ticks))
    for name in ("a", "b", "c"):
        progress.step(name)
    lines = capsys.readouterr().out.splitlines()
    assert "[1 of 3]" in lines[0] and "about 2 min left" in lines[0]
    assert "[2 of 3]" in lines[1] and "about 1 min left" in lines[1]
    assert "[3 of 3]" in lines[2] and "finished" in lines[2]


def test_download_shows_progress_and_spending(capsys):
    dc.Store(FakeClient(0.5), ask=lambda _: "yes").fetch("t", REQ)
    out = capsys.readouterr().out
    assert "[1 of 2]" in out and "$0.50 spent" in out
    assert "[2 of 2]" in out and "$1.00 spent" in out
