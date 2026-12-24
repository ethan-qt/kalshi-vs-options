"""Offline tests on a made-up market where the right answer is known. No key, no cost."""
import json
import sys
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest
from scipy.special import ndtr

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import backtest as bt
import data_check as dc
import smile

HOLIDAY = date(2026, 4, 3)


@pytest.fixture(autouse=True)
def folders(tmp_path, monkeypatch):
    monkeypatch.setattr(dc, "DATA", tmp_path / "data")
    monkeypatch.setattr(dc, "REPORTS", tmp_path / "reports")


def option_rows(forward, sd, gap=0.02):
    strikes = np.round(np.arange(np.floor(forward) - 12, forward + 12, 0.25), 2)
    call = smile.black_call(forward, strikes, np.full(len(strikes), sd))
    rows = []
    for kind, mid in (("C", call), ("P", call - forward + strikes)):
        for k, m in zip(strikes, mid):
            if m > gap:
                rows.append({"type": kind, "strike": k, "bid": m - gap / 2, "ask": m + gap / 2})
    return pd.DataFrame(rows)


def true_chance(forward, strike, sd):
    return ndtr(np.log(forward / strike) / sd - sd / 2)


def test_curve_recovers_the_true_chance_and_hedge():
    f, sd = 80.13, 0.016
    curve, why = smile.fit(option_rows(f, sd))
    assert why == "" and curve.forward == pytest.approx(f, abs=0.02)
    strikes = np.array([78.0, 79.5, 80.0, 81.0, 82.5])
    assert curve.fair(strikes) == pytest.approx(true_chance(f, strikes, sd), abs=0.004)
    slope = (true_chance(f, strikes - .25, sd) - true_chance(f, strikes + .25, sd)) / 0.5
    assert curve.barrels(strikes) == pytest.approx(slope, abs=0.01)


def test_curve_refuses_thin_quotes():
    rows = option_rows(80.0, 0.016)
    assert smile.fit(rows[rows["strike"].between(79.5, 80.5)])[0] is None


def test_held_back_days_are_refused():
    assert bt.allowed(date(2026, 10, 8))
    for day in (date(2026, 10, 9), date(2026, 12, 1), date(2026, 3, 6)):
        with pytest.raises(SystemExit):
            bt.allowed(day)


def test_contract_months():
    named = {"rules_primary": "WTI crude oil(August 2026 contract) on June 18, 2026 is above 67.99",
             "rules_secondary": "For example, if the May 2026 contract's last trading day"}
    assert bt.kalshi_month([named]) == (2026, 8) == bt.future_month("CLQ6", date(2026, 6, 18))
    assert bt.kalshi_month([{"rules_primary": "front-month settle price on March 11, 2026"}]) is None
    assert bt.future_month("CLF7", date(2026, 12, 1)) == (2027, 1)


def test_report_days():
    assert bt.report_day(date(2026, 6, 10)) and not bt.report_day(date(2026, 6, 11))
    assert bt.report_day(date(2026, 5, 28)) and not bt.report_day(date(2026, 5, 27))   # Memorial Day


ROW = {"day": date(2026, 6, 10), "hours": 6, "strike": 80.5, "kalshi_bid": 0.48, "kalshi_ask": 0.50,
       "fair": 0.60, "barrels": 0.25, "ovx_fair": 0.5, "future_bid": 80.0, "future_ask": 80.04,
       "spread_sell": 0.55, "spread_buy": 0.65, "cme_settle": 82.02, "won": 1, "report_day": True}


def test_profit_matches_hand_calculation():
    yes = bt.score(pd.DataFrame([ROW]), 1).iloc[0]
    # Buy Yes at 50c: +0.50 - 0.0175 fee. Futures: short 0.25 barrels, oil up $2, cost 0.25*(0.04+0.02)
    assert yes["unhedged"] == pytest.approx(0.4825)
    assert yes["hedged"] == pytest.approx(0.4825 - 0.50 - 0.015)
    assert yes["expected"] == pytest.approx(0.60 - 0.50 - 0.0175 - 0.015)
    # Option hedge: sold for 55c, pays out $1, two legs at a quarter cent
    assert yes["option_hedged"] == pytest.approx(0.4825 + 0.55 - 1 - 0.005)
    no = bt.score(pd.DataFrame([ROW]), -1).iloc[0]
    assert no["unhedged"] == pytest.approx(0.48 - 1 - 0.07 * 0.48 * 0.52)
    assert no["hedged"] == pytest.approx(no["unhedged"] + 0.50 - 0.015)
    assert no["option_hedged"] == pytest.approx(no["unhedged"] + 1 - 0.65 - 0.005)


def test_trade_side_and_trigger():
    dear = {**ROW, "kalshi_bid": 0.70, "kalshi_ask": 0.72}
    level = {**ROW, "kalshi_bid": 0.59, "kalshi_ask": 0.61}
    extreme = {**ROW, "fair": 0.97}
    trades = bt.find_trades(pd.DataFrame([ROW, dear, level, extreme]))
    assert trades["side"].tolist() == [1, -1]


def test_split_day_is_found():
    trades = bt.find_trades(pd.DataFrame([ROW]))
    assert bt.split_days(None, trades, {ROW["day"]: 80.49}) == {ROW["day"]}
    assert bt.split_days(None, trades, {ROW["day"]: 82.10}) == set()


def test_quotes_after_the_entry_time_and_old_quotes_are_ignored():
    t = pd.Timestamp("2026-06-10 12:30", tz="UTC")
    frame = pd.DataFrame({"instrument_id": 1, "bid_px_00": [1.0, 2.0, 9.0], "ask_px_00": [1.1, 2.1, 9.1],
                          "ts_recv": [t - pd.Timedelta(minutes=1), t, t + pd.Timedelta(minutes=1)]})
    assert bt.latest(frame, t)["bid_px_00"].tolist() == [2.0]
    assert bt.latest(frame, t + pd.Timedelta(minutes=20)).empty


def made_up_market(monkeypatch, too_high, days=60, seed=1):
    """Kalshi quotes sit `too_high` above the truth. Returns (client, store)."""
    rng = np.random.default_rng(seed)
    all_days = [d for d in (date(2026, 3, 23) + timedelta(days=i) for i in range(400))
                if d.weekday() < 5][:days]
    asked, frames, events, markets, candles = [], {}, [], {}, {}
    for day in all_days:
        event = f"KXWTI-{day:%y%b%d}".upper()
        events.append(event)
        stamp, sd_hour, path, at = f"{day}", 0.0065, 80.0, {}
        hours_before = [12, 6, 3, 0]
        for i, h in enumerate(hours_before):
            if i:
                sd = sd_hour * np.sqrt(hours_before[i - 1] - h)
                path *= np.exp(sd * rng.standard_normal() - sd ** 2 / 2)
            at[h] = path
        settle = round(at[0], 2)
        ids, defs = {}, []
        for kind in "CP":
            for k in np.round(np.arange(60, 100, 0.25), 2):
                ids[(kind, k)] = len(ids)
                defs.append({"instrument_id": ids[(kind, k)], "instrument_class": kind,
                             "strike_price": k, "underlying": "CLM6",
                             "expiration": pd.Timestamp(dc.settle_time(day)).tz_convert("UTC")})
        frames[f"{stamp}_contracts"] = pd.DataFrame([] if day == HOLIDAY else defs)
        frames[f"{stamp}_settlement"] = pd.DataFrame([{
            "stat_type": 3, "ts_ref": pd.Timestamp(day, tz="UTC"), "price": settle,
            "ts_recv": pd.Timestamp(day, tz="UTC") + pd.Timedelta(hours=22)}])
        strikes = np.arange(74.5, 86, 0.5)
        found = []
        for k in strikes:
            ticker = f"{event}-T{k - .01:.2f}"
            found.append({"ticker": ticker, "strike_type": "greater", "floor_strike": k - .01,
                          "expiration_value": f"{settle}", "result": "yes" if settle >= k else "no",
                          "rules_primary": "front-month settle price"})
            candles[ticker] = []
        markets[event] = found
        for h in bt.HOURS:
            moment, sd = dc.entry_time(day, h), sd_hour * np.sqrt(h)
            rows = option_rows(at[h], sd)
            frames[f"{stamp}_quotes_{h}h_5min"] = pd.DataFrame({
                "instrument_id": [ids[(r.type, r.strike)] for r in rows.itertuples()],
                "bid_px_00": rows["bid"], "ask_px_00": rows["ask"], "ts_recv": pd.Timestamp(moment)})
            frames[f"{stamp}_future_{h}h_5min"] = pd.DataFrame([{
                "instrument_id": 1, "bid_px_00": at[h] - .01, "ask_px_00": at[h] + .01,
                "ts_recv": pd.Timestamp(moment)}])
            for m, k in zip(found, strikes):
                p = float(np.clip(true_chance(at[h], k, sd) + too_high, 0.011, 0.989))
                candles[m["ticker"]].append({"end_period_ts": int(moment.timestamp()),
                    "yes_bid": {"close": f"{p - .01:.4f}"}, "yes_ask": {"close": f"{p + .01:.4f}"}})
    path = dc.DATA / "kalshi" / "events.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(events + ["KXWTI-26OCT0914", "KXWTI-26NOV0218"]))
    monkeypatch.setattr(dc, "kalshi_markets", lambda e: markets[e])
    monkeypatch.setattr(dc, "kalshi_candles", lambda t, d: candles[t])
    monkeypatch.setattr(bt, "load_ovx", lambda: {date(2026, 3, 20): 60.0})
    client = SimpleNamespace(metadata=SimpleNamespace(get_dataset_condition=lambda **k: [
        {"date": "2026-04-01", "condition": "degraded"}, {"date": "2026-04-02", "condition": "available"}]))

    def fetch(title, wanted, estimate_only=False):
        asked.extend(wanted)
        return not estimate_only
    store = SimpleNamespace(fetch=fetch, frame=lambda n: frames[n], spent=lambda: 0.0, quoted=0.0,
                            path=lambda n: SimpleNamespace(exists=lambda: n in frames))
    return client, store, asked


def test_finds_a_real_edge_and_the_hedge_cuts_luck(monkeypatch, capsys):
    client, store, asked = made_up_market(monkeypatch, too_high=0.10)
    table = bt.run(client, store)
    profit, brier, trades = bt.results(table)
    main = trades[trades["hours"] == 6]
    assert (main["side"] == -1).all()                        # Kalshi too high: always sell
    daily = main.groupby("day")[["hedged", "unhedged", "expected"]].mean()
    error = daily["hedged"].std() / np.sqrt(len(daily))
    assert daily["hedged"].mean() == pytest.approx(daily["expected"].mean(), abs=3 * error)
    assert daily["hedged"].std() < 0.75 * daily["unhedged"].std()
    assert (brier["options"] < brier["kalshi"]).all()
    text = capsys.readouterr().out
    assert "DEVELOPMENT DAYS ONLY" in text
    assert "1  Databento marks" in text and "1  no CME option" in text
    assert not any(n.startswith(("2026-10-09", "2026-11", "2026-04-01")) for n in asked)
    assert not any(n.startswith("2026-04-03_quotes") for n in asked)       # nothing bought in vain


def test_fair_prices_give_no_trades(monkeypatch, capsys):
    client, store, _ = made_up_market(monkeypatch, too_high=0.0, days=15)
    table = bt.run(client, store)
    assert bt.find_trades(table).empty
    assert "NO  1. Average profit" in capsys.readouterr().out


def test_estimate_stops_before_downloading(monkeypatch):
    client, store, asked = made_up_market(monkeypatch, too_high=0.0, days=5)
    assert bt.run(client, store, estimate_only=True) is None
    assert not any("settlement" in n for n in asked)


def test_failed_downloads_are_not_kept_and_can_be_retried(capsys):
    calls = []

    def get(path, **request):
        calls.append(path.name)
        path.write_text("x")
        if path.name.startswith("partial_b.") and len(calls) < 4:
            raise ConnectionError("dropped")
    client = SimpleNamespace(metadata=SimpleNamespace(get_cost=lambda **k: 0.01),
                             timeseries=SimpleNamespace(get_range=get))
    store = dc.Store(client, ask=lambda _: "yes")
    with pytest.raises(SystemExit, match="1 files"):
        store.fetch("t", {"a": {}, "b": {}, "c": {}})
    assert store.path("a").exists() and not store.path("b").exists()
    assert store.spent() == pytest.approx(0.02)
    calls.extend([""] * 4)
    assert store.fetch("t", {"a": {}, "b": {}, "c": {}}) is True
    assert store.spent() == pytest.approx(0.03)


def test_too_many_requests_waits_and_retries():
    class Busy(Exception):
        http_status = 429

    class Refused(Exception):
        http_status = 401
    answers, waits = [Busy(), Busy(), 7], []

    def call():
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer
    assert dc.patient(call, wait=waits.append) == 7 and len(waits) == 2
    answers[:] = [Refused(), 7]
    with pytest.raises(Refused):           # other errors are never retried
        dc.patient(call, wait=waits.append)


def test_day_settled_on_another_contracts_price_is_dropped(monkeypatch, capsys):
    client, store, _ = made_up_market(monkeypatch, too_high=0.10, days=12)
    event = "KXWTI-26MAR25"
    for market in dc.kalshi_markets(event):
        market["expiration_value"] = "61.00"
        market["rules_primary"] = "WTI crude oil(June 2026 contract) on March 25, 2026"
    table = bt.run(client, store)
    assert date(2026, 3, 25) not in set(table["day"])
    assert "1  Kalshi settled on a different contract" in capsys.readouterr().out
