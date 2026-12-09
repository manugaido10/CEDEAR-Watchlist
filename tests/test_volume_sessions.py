"""P2: vol_ratio_clean over valid sessions (phantom bars, NYSE-closed days)."""
from datetime import date

import numpy as np
import pandas as pd
import pytest

from analysis.reversal.volume_sessions import (
    compute_phantom_days,
    valid_session_mask,
    vol_clean_calendar,
    volume_ratio_clean,
)
from data.market_calendar import (
    B3_CLOSED_DATES,
    B3_LAST_COVERED_YEAR,
    LAST_COVERED_YEAR,
    NYSE_CLOSED_DATES,
    b3_closed,
    calendar_for_market,
    market_closed,
    nyse_closed,
)
from data.models import AssetType, FetchStatus, PriceHistory, TickerBundle, TickerMetadata


def _df(days, vols, flat_idx=()):
    idx = pd.DatetimeIndex(days)
    n = len(idx)
    px = 100.0 + np.arange(n, dtype=float)
    df = pd.DataFrame(
        {"open": px, "high": px + 1, "low": px - 1, "close": px + 0.5, "volume": vols}, index=idx
    )
    for i in flat_idx:
        df.iloc[i, df.columns.get_indexer(["open", "high", "low", "close"])] = px[i]
    return df


def _bundle(df, sym="X.BA", underlying="X", asset=AssetType.CEDEAR, market="NYSE"):
    return TickerBundle(
        metadata=TickerMetadata(symbol_ars=sym, name=sym, asset_type=asset,
                                symbol_underlying=underlying, market=market),
        prices_ars=PriceHistory(symbol=sym, data=df), ccl_series=None, mep_series=None,
        fundamentals=None, status=FetchStatus.OK,
    )


def _bdays(n, end="2026-11-20"):
    return pd.bdate_range(end=end, periods=n)


# ── calendar ──────────────────────────────────────────────────────────────────

def test_nyse_closed_known_days():
    assert nyse_closed(date(2026, 11, 26))      # Thanksgiving
    assert nyse_closed(date(2025, 1, 9))        # Carter
    assert nyse_closed(date(2026, 11, 28))      # Saturday
    assert not nyse_closed(date(2026, 11, 10))  # BYMA holiday, NYSE open
    assert not nyse_closed(date(2026, 11, 27))


def test_calendar_not_stale():
    assert date.today().year <= LAST_COVERED_YEAR, "extend data/market_calendar.py"
    assert all(d.weekday() < 5 for d in NYSE_CLOSED_DATES)
    assert date.today().year <= B3_LAST_COVERED_YEAR, "extend data/market_calendar.py (B3)"
    assert all(d.weekday() < 5 for d in B3_CLOSED_DATES)


def test_b3_closed_known_days():
    for s in ("2026-11-20", "2026-12-24", "2026-12-25", "2026-12-31", "2026-11-28"):
        assert b3_closed(date.fromisoformat(s)), s
    assert not b3_closed(date(2026, 11, 26))    # Thanksgiving: B3 open
    assert not b3_closed(date(2026, 2, 18))     # Ash Wednesday: partial session


def test_calendar_for_market():
    for m in ("NYSE", "NASDAQ", "NASDAQ GS", "NASDAQ GM", "New York", "OTC", "OTC US"):
        assert calendar_for_market(m) == "nyse", m
    assert calendar_for_market("B3") == calendar_for_market("BOVESPA") == "b3"
    for m in (None, "", "-", "BYMA", "FRANKFURT", "XETRA", "LONDON STOCK EXCHANGE"):
        assert calendar_for_market(m) == "none", m


def test_unknown_calendar_is_an_error_not_a_silent_none():
    with pytest.raises(ValueError):
        market_closed("bvmf", date(2026, 11, 26))


# ── phantom days ──────────────────────────────────────────────────────────────

def _universe(day_flat_fraction, day, n=40):
    days = list(_bdays(30))
    bundles = []
    k = int(round(n * day_flat_fraction))
    for i in range(n):
        df = _df(days, [100] * 30)
        if i < k:
            j = days.index(pd.Timestamp(day))
            df.iloc[j, df.columns.get_indexer(["open", "high", "low", "close"])] = 100.0
            df.iloc[j, df.columns.get_loc("volume")] = 0
        bundles.append(_bundle(df, sym=f"T{i}.BA"))
    return bundles


def test_phantom_day_flagged_at_threshold():
    ph = compute_phantom_days(_universe(0.30, "2026-11-10"))
    assert ph == frozenset({date(2026, 11, 10)})


def test_day_below_threshold_not_flagged():
    assert compute_phantom_days(_universe(0.20, "2026-11-10")) == frozenset()


def test_small_universe_never_flags():
    assert compute_phantom_days(_universe(1.0, "2026-11-10", n=5)) == frozenset()


# ── exclusion ─────────────────────────────────────────────────────────────────

def test_phantom_day_excludes_flat_zero_bars_only():
    days = _bdays(30)
    d = date(2026, 11, 10)
    i = list(days).index(pd.Timestamp(d))
    df = _df(days, [100] * 30, flat_idx=[i])
    df.iloc[i, df.columns.get_loc("volume")] = 0
    keep = valid_session_mask(df, frozenset({d}), "none")
    assert not keep[i] and keep.sum() == 29
    # a real (non-flat) bar on the phantom day stays
    df2 = _df(days, [100] * 30)
    assert valid_session_mask(df2, frozenset({d}), "none").all()


def test_nyse_closed_excludes_bar_for_us_calendar_only():
    days = _bdays(30, end="2026-11-27")
    i = list(days).index(pd.Timestamp("2026-11-26"))
    df = _df(days, [100] * 30)
    assert not valid_session_mask(df, frozenset(), "nyse")[i]
    assert valid_session_mask(df, frozenset(), "none")[i]


def test_illiquid_zero_volume_on_normal_day_stays_in_window():
    days = _bdays(30)
    i = 10
    df = _df(days, [100] * 30, flat_idx=[i])
    df.iloc[i, df.columns.get_loc("volume")] = 0
    keep = valid_session_mask(df, frozenset(), "nyse")
    assert keep.all()
    vols = df["volume"].values[keep]
    assert 0 in vols


def test_windows_always_have_20_valid_sessions():
    days = _bdays(30, end="2026-11-27")
    df = _df(days, list(range(1, 31)))
    r = volume_ratio_clean(df, frozenset(), "nyse")
    keep = valid_session_mask(df, frozenset(), "nyse")
    v = df["volume"].values[keep]
    assert r == np.mean(v[-5:]) / np.mean(v[-20:])
    # too few valid sessions -> None
    # 20 bars with 1 NYSE-closed day -> 19 valid sessions -> no ratio
    assert volume_ratio_clean(df.iloc[-20:], frozenset(), "nyse") is None


def test_ratio_matches_plain_when_nothing_excluded():
    days = _bdays(25)
    vols = list(range(10, 35))
    df = _df(days, vols)
    plain = np.mean(vols[-5:]) / np.mean(vols[-20:])
    assert abs(volume_ratio_clean(df, frozenset(), "nyse") - plain) < 1e-12


# ── calendar by market (Decision #47) ─────────────────────────────────────────

def _nov_df():
    days = _bdays(30, end="2026-11-27")
    return days, _df(days, list(range(100, 130)))


def _kept(bundle):
    days, df = _nov_df()
    keep = valid_session_mask(df, frozenset(), vol_clean_calendar(bundle))
    return {str(d.date()) for d, k in zip(days, keep) if k}, len(days)


def test_petr3_keeps_thanksgiving_and_drops_b3_holiday():
    _, df = _nov_df()
    petr3 = _bundle(df, sym="PETR3.BA", underlying="PETR3", market="B3")
    kept, _ = _kept(petr3)
    assert vol_clean_calendar(petr3) == "b3"
    assert "2026-11-26" in kept and "2026-11-20" not in kept


def test_us_ticker_unchanged():
    _, df = _nov_df()
    us = _bundle(df, sym="ADI.BA", underlying="ADI", market="NASDAQ")
    kept, n = _kept(us)
    assert vol_clean_calendar(us) == "nyse"
    assert "2026-11-26" not in kept and "2026-11-20" in kept and len(kept) == n - 1
    # same number the pre-#47 rule produced: only the NYSE-closed bar is dropped
    v = df["volume"].values[[str(d.date()) != "2026-11-26" for d in df.index]]
    assert volume_ratio_clean(df, frozenset(), "nyse") == np.mean(v[-5:]) / np.mean(v[-20:])


def test_otc_drops_the_nyse_holiday():
    _, df = _nov_df()
    for market in ("OTC", "OTC US"):
        b = _bundle(df, sym="FMCC.BA", underlying=None, market=market)
        kept, n = _kept(b)
        assert vol_clean_calendar(b) == "nyse"
        assert "2026-11-26" not in kept and len(kept) == n - 1


def test_unknown_market_is_none_and_excludes_no_day():
    _, df = _nov_df()
    for market in (None, "-", "MARTE"):
        b = _bundle(df, underlying="X", market=market)
        kept, n = _kept(b)
        assert vol_clean_calendar(b) == "none" and len(kept) == n


def test_universe_loads_market():
    from data.universe import load_universe
    by = {m.symbol_ars: m for m in load_universe()}
    assert by["PETR3.BA"].market == "B3" and by["ADI.BA"].market == "NASDAQ"


def test_scanner_metrics_carry_calendar():
    from analysis.reversal.reversal_scanner import _compute_metrics
    days = _bdays(80, end="2026-11-27")
    for market, cal in (("B3", "b3"), ("NYSE", "nyse"), (None, "none")):
        df = _df(days, list(range(100, 180)))
        m = _compute_metrics(_bundle(df, market=market))
        assert m.vol_clean_calendar == cal
        assert m.vol_ratio_clean == volume_ratio_clean(df, frozenset(), cal)
        assert m.vol_ratio == np.mean(range(175, 180)) / np.mean(range(160, 180))  # gate ratio untouched


# ── recording ─────────────────────────────────────────────────────────────────

def test_signal_and_near_miss_records_carry_both_ratios(tmp_path, monkeypatch):
    import json
    from analysis.reversal import near_miss_tracker as nm, signal_registry as sr
    from analysis.reversal.near_miss_tracker import NearMissRecord
    from analysis.reversal.reversal_scanner import ReversalOpportunity

    monkeypatch.setattr(sr, "SIGNALS_PATH", tmp_path / "signals.jsonl", raising=False)
    monkeypatch.setattr(nm, "NEAR_MISSES_PATH", tmp_path / "nm.jsonl")
    opp = ReversalOpportunity(
        symbol="ADI.BA", name="ADI", asset_type="cedear", score=70.0, rsi_14=35.0,
        entry_price_ars=100.0, nearest_support=98.0, nearest_support_type="MA50",
        distance_to_support_pct=0.02, catalyst=[], volume_ratio=0.747,
        weekly_trend="neutral", invalidation_level_ars=96.5, invalidation_rationale="x",
        volume_ratio_clean=0.828, vol_clean_calendar="nyse",
    )
    captured = []
    monkeypatch.setattr(sr, "_append_record", captured.append)
    monkeypatch.setattr(sr, "load_signals", lambda: [])
    sr.record_signals([opp], "2026-11-27")
    assert captured[0]["vol_ratio"] == 0.747 and captured[0]["vol_ratio_clean"] == 0.828
    assert captured[0]["vol_clean_calendar"] == "nyse"

    rec = NearMissRecord(
        scan_date="2026-11-27", symbol="ADI.BA", failed_criteria=["vol_ratio_high"], margins={},
        computed_score=50.0, rsi=40.0, vol_ratio=0.85, support_distance_pct=2.0,
        weekly_trend="neutral", vol_ratio_clean=0.7, vol_clean_calendar="b3",
    )
    nm._append_record(rec)
    line = json.loads((tmp_path / "nm.jsonl").read_text().splitlines()[0])
    assert line["vol_ratio"] == 0.85 and line["vol_ratio_clean"] == 0.7
    assert line["vol_clean_calendar"] == "b3"


# ── history correction (Decision #47): scripts/backfill_vol_clean_calendar.py ──

class TestHistoryCorrection:
    @pytest.fixture
    def world(self):
        """13 US records + PETR3 (signal), as stored before #47 (NYSE calendar for all)."""
        import json
        from scripts import backfill_vol_clean_calendar as bf

        days = _bdays(40, end="2026-11-30")                     # one bar AFTER data_date
        syms = [f"T{i:02d}.BA" for i in range(bf.EXPECTED_ROWS - 1)]
        hist = {s: _df(days, [100 + 7 * i + j for j in range(39)] + [10 ** 6]) for i, s in enumerate(syms)}
        hist["PETR3.BA"] = _df(days, [100] * 37 + [1, 500, 10 ** 6])
        markets = {**{s: "NASDAQ" for s in syms}, "PETR3.BA": "B3"}

        def line(s, scan="2026-11-30"):
            upto = hist[s][hist[s].index <= pd.Timestamp("2026-11-27")]
            v = round(volume_ratio_clean(upto, frozenset(), "nyse"), 3)
            return json.dumps({"scan_date": scan, "symbol": s, "data_date": "2026-11-27",
                               "vol_ratio": 0.9, "vol_ratio_clean": v, "note": "ñ"}, ensure_ascii=False)
        old = json.dumps({"scan_date": "2026-11-27", "symbol": "PETR3.BA", "vol_ratio": 0.5})
        lines = {"signals": [old, line("PETR3.BA"), line(syms[0])],
                 "near_misses": [line(s) for s in syms[1:]]}
        b3 = volume_ratio_clean(hist["PETR3.BA"].iloc[:-1], frozenset(), "b3")
        return bf, lines, markets, hist, b3

    def _plan(self, world, monkeypatch, lines=None):
        bf, base, markets, hist, b3 = world
        monkeypatch.setattr(bf, "CORRECTED", {("signals", "PETR3.BA"): b3})
        return bf.plan(lines or base, markets, hist)

    def test_corrects_petr3_and_adds_the_calendar_only(self, world, monkeypatch):
        import json
        new, report = self._plan(world, monkeypatch)
        assert len(report) == 14
        assert new["signals"][0] == world[1]["signals"][0]          # other scan_date: untouched
        petr = json.loads(new["signals"][1])
        assert petr["vol_ratio_clean"] == round(world[4], 3) and petr["vol_clean_calendar"] == "b3"
        for f in new:
            for a, b in zip(world[1][f], new[f]):
                a, b = json.loads(a), json.loads(b)
                if b["scan_date"] == "2026-11-30" and b["symbol"] != "PETR3.BA":
                    assert b.pop("vol_clean_calendar") == "nyse" and a == b
        assert list(petr).index("vol_clean_calendar") == list(petr).index("vol_ratio_clean") + 1

    def test_is_idempotent(self, world, monkeypatch):
        new, _ = self._plan(world, monkeypatch)
        again, report = self._plan(world, monkeypatch, new)
        assert again == new and report == []

    def test_one_mismatch_aborts(self, world, monkeypatch):
        import json
        bf, lines = world[0], {k: list(v) for k, v in world[1].items()}
        r = json.loads(lines["near_misses"][0])
        r["vol_ratio_clean"] += 0.005
        lines["near_misses"][0] = json.dumps(r)
        with pytest.raises(bf.BackfillAborted, match="near_misses T01.BA"):
            self._plan(world, monkeypatch, lines)

    def test_unexpected_petr3_value_or_row_count_aborts(self, world, monkeypatch):
        bf, lines, markets, hist, _ = world
        monkeypatch.setattr(bf, "CORRECTED", {("signals", "PETR3.BA"): 9.9})
        with pytest.raises(bf.BackfillAborted, match="PETR3"):
            bf.plan(lines, markets, hist)
        with pytest.raises(bf.BackfillAborted, match="13 records"):
            self._plan(world, monkeypatch, {**lines, "near_misses": lines["near_misses"][1:]})


def test_byma_calendar_known_days():
    from data.market_calendar import byma_closed

    for s in ("2026-12-08", "2026-12-25", "2026-06-15", "2026-12-05"):  # last: Saturday
        assert byma_closed(date.fromisoformat(s)), s
    # Tourist non-working days: BYMA operated.
    for s in ("2026-03-23", "2026-07-10", "2026-12-07"):
        assert not byma_closed(date.fromisoformat(s)), s


def test_byma_calendar_not_stale():
    from data.market_calendar import BYMA_CLOSED_DATES, BYMA_LAST_COVERED_YEAR

    assert date.today().year <= BYMA_LAST_COVERED_YEAR, "extend data/market_calendar.py (BYMA)"
    assert all(d.weekday() < 5 for d in BYMA_CLOSED_DATES)
