"""Offline tests on a made-up S&P 500 market. No key, no cost."""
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
import sp_control as sp

DAY = date(2026, 6, 25)


@pytest.fixture(autouse=True)
def folders(tmp_path, monkeypatch):
    monkeypatch.setattr(dc, "DATA", tmp_path / "data")
    monkeypatch.setattr(dc, "REPORTS", tmp_path / "reports")


def test_symbols_dates_and_held_back_days():
    symbol = sp.option_symbol(DAY, "C", 7350)
    assert symbol == "SPXW  260625C07350000" and len(symbol) == 21
    assert sp.read_symbol(symbol) == ("C", 7350.0)
    assert max(sp.weekdays()) == date(2026, 10, 8)
    assert sp.entry_time(DAY, 6).strftime("%H:%M %Z") == "10:00 EDT"
    with pytest.raises(SystemExit):
        sp.quotes_request(date(2026, 10, 9), 6, [{"floor_strike": 7000}])
    request = sp.quotes_request(DAY, 6, [{"floor_strike": k} for k in (7325, 7350, 7375)])
    assert len(request["symbols"]) < 2000 and symbol in request["symbols"]


def test_profit_matches_hand_calculation():
    row = pd.DataFrame([{"kalshi_bid": .48, "kalshi_ask": .50, "fair": .60, "units": .01, "won": 1,
                         "index_bid": 7000.0, "index_ask": 7000.4, "close": 7020.2}])
    yes = sp.score(row, 1).iloc[0]
    assert yes["unhedged"] == pytest.approx(.5 - .035 * .25)
    assert yes["hedged"] == pytest.approx(yes["unhedged"] - .01 * 20 - .01 * (.2 + .03))


def test_real_library_file_is_read_correctly(tmp_path):
    """Write a genuine Databento file and read it back through the script's own path."""
    import databento_dbn as d
    moment = sp.entry_time(DAY, 6).astimezone(dc.UTC)
    ns = int(moment.timestamp()) * 10 ** 9
    mapping = [SimpleNamespace(raw_symbol=sp.option_symbol(DAY, kind, 7350), intervals=[SimpleNamespace(
        start_date=DAY, end_date=DAY + timedelta(days=1), symbol=str(i))]) for i, kind in enumerate("CP", 1)]
    meta = d.Metadata(dataset="OPRA.PILLAR", start=ns - 300 * 10 ** 9, stype_in=d.SType.RAW_SYMBOL,
                      stype_out=d.SType.INSTRUMENT_ID, schema=d.Schema.CBBO_1M,
                      symbols=[m.raw_symbol for m in mapping], mappings=mapping, end=ns + 10 ** 9)
    store = dc.Store(None)
    store.folder.mkdir(parents=True)
    raw = bytes(meta.encode())
    for i, bid in ((1, 20.0), (2, 18.0)):
        raw += bytes(d.CBBOMsg(rtype=d.RType.CBBO_1M, publisher_id=30, instrument_id=i, ts_event=ns - 10 ** 9,
                     price=0, size=0, side=d.Side.NONE, ts_recv=ns, levels=d.ConsolidatedBidAskPair(
                         bid_px=int(bid * 1e9), ask_px=int((bid + .2) * 1e9), bid_sz=1, ask_sz=1)))
    import zstandard
    store.path("x").write_bytes(zstandard.compress(raw))
    rows = sp.option_quotes(store.frame("x"), DAY, sp.entry_time(DAY, 6))
    assert rows.values.tolist() == [["C", 7350.0, 20.0, 20.2], ["P", 7350.0, 18.0, 18.2]]
    assert sp.index_quote(rows, 7352) == pytest.approx((7351.8, 7352.2))
    assert sp.option_quotes(store.frame("x"), DAY + timedelta(days=1), sp.entry_time(DAY, 6)).empty


def made_up_market(monkeypatch, too_high, minutes_late=0):
    rng, days = np.random.default_rng(3), [d for d in sp.weekdays()][:40]
    frames, markets, history, closes = {}, {}, {}, {}
    sd_hour = 0.0024
    for day in days:
        markets[day] = []
        if day == days[4]:
            continue                                            # a market holiday
        minutes = {-30 + 0: 7000.0}
        steps = np.exp(sd_hour / np.sqrt(60) * rng.standard_normal(391))
        path = 7000 * np.cumprod(steps)                         # 9:30 to 16:00, by minute
        close = round(path[-1], 2)
        closes[day] = close
        chance = lambda i, k: ndtr(np.log(path[i] / k) / (s := sd_hour * np.sqrt(max(390 - i, 1) / 60)) - s / 2)
        for h in sp.HOURS:
            i, moment = 390 - 60 * h, sp.entry_time(day, h)
            strikes = np.arange(6750, 7255, 5.0)
            call = smile.black_call(path[i], strikes, np.full(len(strikes), sd_hour * np.sqrt(h)))
            rows = [{"symbol": sp.option_symbol(day, kind, k), "instrument_id": n * 2 + (kind == "P"),
                     "bid_px_00": m - .1, "ask_px_00": m + .1, "ts_recv": pd.Timestamp(moment)}
                    for kind, mid in (("C", call), ("P", call - path[i] + strikes))
                    for n, (k, m) in enumerate(zip(strikes, mid)) if m > .1]
            frames[f"{day}_spxw_{h}h_5min"] = pd.DataFrame(rows)
        start = int((sp.close_time(day) - timedelta(minutes=390)).timestamp())
        for k in range(6800, 7201, 25):
            ticker = f"{day}-{k}"
            markets[day].append({"ticker": ticker, "strike_type": "greater_or_equal", "floor_strike": k,
                                 "result": "yes" if close >= k else "no", "expiration_value": str(close)})
            p = [float(np.clip(chance(max(i - minutes_late, 0), k) + too_high, .011, .989)) for i in range(391)]
            history[ticker] = [{"end_period_ts": start + 60 * i, "yes_bid": {"close": q - .01},
                                "yes_ask": {"close": q + .01}} for i, q in enumerate(p)]
    monkeypatch.setattr(sp, "weekdays", lambda: days)
    monkeypatch.setattr(sp, "kalshi_markets", lambda d: markets[d])
    monkeypatch.setattr(sp, "candles", lambda t, d: history[t])
    monkeypatch.setattr(sp, "load_closes", lambda: closes)
    client = SimpleNamespace(metadata=SimpleNamespace(get_dataset_condition=lambda **k: []))
    store = SimpleNamespace(fetch=lambda *a: not (len(a) > 2 and a[2]), quoted=0.0, spent=lambda: 0.0,
                            frame=lambda n: frames[n])
    return client, store


def test_agreeing_markets_pass(monkeypatch, capsys):
    table = sp.run(*made_up_market(monkeypatch, 0.0))
    agree, clock = sp.agreement(table), sp.timing(table)
    assert all(sp.verdict(agree, clock).values()) and min(clock, key=clock.get) == 0
    assert (agree["typical_gap"] < 0.5).all()
    assert "1  no Kalshi contracts" in capsys.readouterr().out


def test_wrong_prices_and_wrong_clock_are_caught(monkeypatch):
    table = sp.run(*made_up_market(monkeypatch, 0.05))
    failed = list(sp.verdict(sp.agreement(table), sp.timing(table)).values())
    assert not failed[0] and not failed[1]
    trades = sp.find_trades(table)
    assert (trades["side"] == -1).all()
    assert trades["hedged"].std() < 0.85 * trades["unhedged"].std()
    table = sp.run(*made_up_market(monkeypatch, 0.0, minutes_late=5))
    assert min(sp.timing(table), key=sp.timing(table).get) == 5


def test_estimate_downloads_nothing(monkeypatch):
    client, store = made_up_market(monkeypatch, 0.0)
    assert sp.run(client, store, estimate_only=True) is None


def test_small_settlement_difference_is_kept_but_a_flipped_strike_is_not(monkeypatch, capsys):
    client, store = made_up_market(monkeypatch, 0.0)
    days, closes = sp.weekdays(), sp.load_closes()
    for market in sp.kalshi_markets(days[0]):
        market["expiration_value"] = str(closes[days[0]] + 0.4)      # same side of every strike
    flipped = sp.kalshi_markets(days[1])
    nearest = min(flipped, key=lambda m: abs(m["floor_strike"] - closes[days[1]]))
    nearest["result"] = "no" if nearest["result"] == "yes" else "yes"
    tested = set(sp.run(client, store)["day"])
    assert days[0] in tested and days[1] not in tested
    assert "1  Kalshi and the official close disagree" in capsys.readouterr().out
