"""Offline tests. No network, no key, no cost."""
import json
import sys
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import data_check as dc
import hedge_cost_check as hc


@pytest.fixture(autouse=True)
def folders(tmp_path, monkeypatch):
    monkeypatch.setattr(dc, "DATA", tmp_path / "data")
    monkeypatch.setattr(dc, "REPORTS", tmp_path / "reports")


WEEKDAYS = [d for d in (date(2026, 4, 1) + timedelta(days=i) for i in range(191)) if d.weekday() < 5]


def test_days_are_spread_out_and_never_held_back():
    bad = {WEEKDAYS[0], WEEKDAYS[50]}
    days = hc.pick_days(WEEKDAYS, bad)
    assert len(set(days)) == 10 and days == sorted(days)
    assert not set(days) & bad
    assert max(days) <= date(2026, 10, 8)


def market(day, hours, gap):
    """Straight-line option prices: every $1 of strike changes the chance by a fixed amount."""
    strikes = [round(80 + 0.25 * i, 2) for i in range(81)]
    f, s = 90.0, 2.0
    def call(k):
        x = min(max((f + s - k) / (2 * s), 0), 1)        # chance of finishing above k
        return s * x * x if k > f - s else f - k
    contracts, quotes, moment = [], [], pd.Timestamp(dc.entry_time(day, hours))
    for i, (kind, k) in enumerate((c, k) for c in "CP" for k in strikes):
        mid = call(k) + (k - f if kind == "P" else 0) + 1.0   # +1 keeps far quotes positive
        contracts.append({"instrument_id": i, "type": kind, "strike": k, "underlying": "CLX6"})
        quotes.append({"instrument_id": i, "bid_px_00": mid - gap / 2, "ask_px_00": mid + gap / 2,
                       "ts_recv": moment})
    return pd.DataFrame(contracts), pd.DataFrame(quotes)


def test_cost_matches_hand_calculation():
    day = date(2026, 6, 10)
    contracts, quotes = market(day, 6, gap=0.04)
    future = pd.DataFrame([{"bid_px_00": 89.99, "ask_px_00": 90.00,
                            "ts_recv": pd.Timestamp(dc.entry_time(day, 6))}])
    row = hc.check(day, 6, contracts, quotes, future)
    # Two legs, each losing half of a 4-cent gap = $0.04, divided by the width
    assert row["cost_0.50"] == pytest.approx(8.0)
    assert row["cost_1.00"] == pytest.approx(4.0)
    assert row["cost_2.00"] == pytest.approx(2.0)
    assert row["future_gap"] == pytest.approx(0.01)
    assert row["strikes"] >= 5


def test_empty_data_is_a_note_not_a_crash():
    row = hc.check(date(2026, 6, 10), 6, pd.DataFrame(), pd.DataFrame(), pd.DataFrame())
    assert row["note"] == "no option data"


def test_full_run_with_fakes(monkeypatch, capsys):
    path = dc.DATA / "kalshi" / "events.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps([f"KXWTI-{d:%y%b%d}".upper() for d in WEEKDAYS]))
    monkeypatch.setattr(dc, "pilot_events", lambda: {})
    client = SimpleNamespace(metadata=SimpleNamespace(
        get_dataset_condition=lambda **k: [{"date": "2026-05-01", "condition": "degraded"},
                                           {"date": "2026-05-04", "condition": "available"}]))
    asked = []

    def frame(name):
        day = date.fromisoformat(name[:10])
        if "contracts" in name:
            table = market(day, 6, 0.04)[0].rename(columns={"type": "instrument_class",
                                                            "strike": "strike_price"})
            return table.assign(expiration=pd.Timestamp(dc.settle_time(day)))
        hours = int(name.split("_")[2][:-1])
        if "future" in name:
            return pd.DataFrame([{"bid_px_00": 89.99, "ask_px_00": 90.0,
                                  "ts_recv": pd.Timestamp(dc.entry_time(day, hours))}])
        return market(day, hours, 0.04)[1]
    store = SimpleNamespace(fetch=lambda t, r, e=False: asked.append((t, r)) or True,
                            frame=frame, spent=lambda: 2.0, quoted=0.1)
    rows = hc.run(client, store)
    assert len(rows) == 30 and len(asked) == 3
    assert all(r["cost_0.50"] == pytest.approx(8.0) for r in rows)
    ends = [r["end"].date() for _, reqs in asked for r in reqs.values()]
    assert max(ends) <= hc.HELD_BACK_FROM           # list request ends at midnight, exclusive
    assert "Kalshi prices were not used" in capsys.readouterr().out


def test_library_accepts_the_calls():
    import inspect
    import databento as db
    client = db.Historical("db-" + "a" * 29)
    inspect.signature(client.metadata.get_dataset_condition).bind(
        dataset=dc.DATASET, start_date=hc.START, end_date=hc.END)
    inspect.signature(client.timeseries.get_range).bind(
        **hc.future_request(date(2026, 6, 10), 6, "CLN6"), path="x")
