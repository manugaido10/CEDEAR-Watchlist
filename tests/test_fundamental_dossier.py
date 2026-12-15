"""Tests for the fundamental dossier (Decision #56) — offline, yfinance is never reached."""

from __future__ import annotations

import json
from datetime import date, datetime

import pytest

from analysis.reversal import fundamental_dossier as fd
from analysis.reversal.fundamental_dossier import (
    NEGATIVE,
    NEUTRAL,
    POSITIVE,
    UNKNOWN,
    DossierDimension,
    DossierTarget,
    FundamentalDossier,
    build_dossier,
    build_dossiers,
    compute_reaction,
    compute_verdict,
    detect_red_flags,
    rate_analyst_revisions,
    rate_cash_leverage,
    rate_earnings_surprise,
    rate_event_risk,
    rate_market_reaction,
    rate_trend_8q,
)
from analysis.reversal.reversal_scanner import ReversalOpportunity, _apply_fundamental_gate
from analysis.reversal.suppression import check_fundamental_gate

TODAY = date(2026, 12, 15)


def _report(est, act, quarter="2026-10-31"):
    return {"quarter": quarter, "eps_est": est, "eps_act": act, "surprise_pct": None}


def _raw(**kw):
    """A healthy underlying; each test overrides what it is about."""
    base = {
        "symbol": "XYZ",
        "reports": [_report(1.00, 1.05), _report(0.90, 0.95), _report(0.80, 0.85), _report(0.70, 0.74)],
        "reaction": {"report_date": "2026-12-09", "pct": 3.0, "basis": "next_day"},
        "fcf_ttm": 4_000e6, "ocf_ttm": 6_000e6, "capex_ttm": -2_000e6,
        "net_debt": 1_000e6, "ebitda_ttm": 5_000e6, "op_income_ttm": 4_000e6, "interest_ttm": 200e6,
        "sector": "Technology", "forward_pe": 22.0, "analyst_upside_pct": 12.0,
    }
    base.update(kw)
    return base


# ── Reaction ──────────────────────────────────────────────────────────────────

def _closes(*pairs):
    return [(date.fromisoformat(d), c) for d, c in pairs]


class TestComputeReaction:
    CLOSES = _closes(("2026-12-07", 100.0), ("2026-12-08", 100.0), ("2026-12-09", 100.0),
                     ("2026-12-10", 110.0), ("2026-12-11", 111.0))

    def test_after_close_report_uses_next_day(self):
        pct, basis = compute_reaction(self.CLOSES, datetime(2026, 12, 9, 16, 5))
        assert basis == "next_day" and pct == pytest.approx(10.0)

    def test_before_open_report_uses_same_day(self):
        closes = _closes(("2026-12-08", 100.0), ("2026-12-09", 95.0), ("2026-12-10", 96.0))
        pct, basis = compute_reaction(closes, datetime(2026, 12, 9, 7, 0))
        assert basis == "same_day" and pct == pytest.approx(-5.0)

    def test_date_only_report_uses_two_day_span(self):
        pct, basis = compute_reaction(self.CLOSES, datetime(2026, 12, 9, 0, 0))
        assert basis == "span2" and pct == pytest.approx(10.0)

    def test_after_close_without_the_next_session_yet_is_none(self):
        closes = _closes(("2026-12-08", 100.0), ("2026-12-09", 100.0))
        assert compute_reaction(closes, datetime(2026, 12, 9, 16, 5)) is None

    def test_too_little_data_is_none(self):
        assert compute_reaction(_closes(("2026-12-09", 100.0)), datetime(2026, 12, 9, 16, 5)) is None


# ── Dimensions ────────────────────────────────────────────────────────────────

class TestEarningsSurprise:
    def test_consistent_beats_are_positive(self):
        assert rate_earnings_surprise(_raw()).rating == POSITIVE

    def test_last_quarter_miss_is_negative(self):
        raw = _raw(reports=[_report(1.00, 0.90)] + _raw()["reports"][1:])
        assert rate_earnings_surprise(raw).rating == NEGATIVE

    def test_two_misses_in_window_is_negative_even_if_last_beat(self):
        raw = _raw(reports=[_report(1.0, 1.05), _report(1.0, 0.90), _report(1.0, 0.90), _report(1.0, 1.05)])
        assert rate_earnings_surprise(raw).rating == NEGATIVE

    def test_one_beat_without_a_streak_is_neutral(self):
        raw = _raw(reports=[_report(1.0, 1.05), _report(1.0, 1.00), _report(1.0, 1.00), _report(1.0, 1.01)])
        assert rate_earnings_surprise(raw).rating == NEUTRAL

    @pytest.mark.parametrize("raw", [None, {}, {"reports": []}])
    def test_no_history_is_unknown(self, raw):
        assert rate_earnings_surprise(raw).rating == UNKNOWN

    def test_falls_back_to_provider_surprise_when_estimate_is_zero(self):
        raw = _raw(reports=[{"date": "2026-12-09", "eps_est": 0.0, "eps_act": 0.05, "surprise_pct": 12.0}])
        assert "+12.0%" in rate_earnings_surprise(raw).detail


class TestMarketReaction:
    def test_thresholds(self):
        def rated(pct):
            return rate_market_reaction(
                _raw(reaction={"report_date": "2026-12-09", "pct": pct, "basis": "next_day"}), TODAY).rating
        assert (rated(3.0), rated(0.5), rated(-6.0)) == (POSITIVE, NEUTRAL, NEGATIVE)

    def test_old_report_is_unknown(self):
        raw = _raw(reaction={"report_date": "2026-08-01", "pct": -9.0, "basis": "next_day"})
        assert rate_market_reaction(raw, TODAY).rating == UNKNOWN

    def test_missing_reaction_is_unknown(self):
        assert rate_market_reaction({"reports": []}, TODAY).rating == UNKNOWN


class TestCashLeverage:
    def test_healthy_company_is_positive(self):
        assert rate_cash_leverage(_raw(), False).rating == POSITIVE

    def test_oracle_like_profile_is_negative_but_not_a_red_flag(self):
        """Negative FCF with ~3.8x leverage: rated negative, yet far from the hard flag."""
        raw = _raw(fcf_ttm=-10_000e6, net_debt=76_000e6, ebitda_ttm=20_000e6,
                   op_income_ttm=14_000e6, interest_ttm=3_500e6)
        assert rate_cash_leverage(raw, False).rating == NEGATIVE
        assert detect_red_flags(raw, False, TODAY) == []

    def test_real_oracle_numbers_rate_negative(self):
        """ORCL on 2026-12-15 (live yfinance): FCF -28.7B, capex 75.7B, net debt/EBITDA 2.4x."""
        raw = _raw(fcf_ttm=-28_720e6, ocf_ttm=46_940e6, capex_ttm=-75_660e6, net_debt=88_968e6,
                   ebitda_ttm=36_435e6, op_income_ttm=24_572e6, interest_ttm=5_104e6)
        assert rate_cash_leverage(raw, False).rating == NEGATIVE
        assert detect_red_flags(raw, False, TODAY) == []

    def test_net_cash_with_negative_fcf_is_neutral(self):
        raw = _raw(fcf_ttm=-500e6, net_debt=-8_000e6)
        assert rate_cash_leverage(raw, False).rating == NEUTRAL

    def test_financials_are_not_evaluated(self):
        raw = _raw(fcf_ttm=-9_000e6, net_debt=50_000e6)
        assert rate_cash_leverage(raw, True).rating == UNKNOWN

    def test_no_data_is_unknown(self):
        assert rate_cash_leverage({"symbol": "X"}, False).rating == UNKNOWN
        assert rate_cash_leverage(None, False).rating == UNKNOWN


class TestSimpleDimensions:
    @pytest.mark.parametrize("state,rating", [
        ("confirmed", POSITIVE), ("neutral", NEUTRAL), ("deteriorating", NEGATIVE),
        ("unknown", UNKNOWN), (None, UNKNOWN),
    ])
    def test_trend_8q(self, state, rating):
        assert rate_trend_8q(state).rating == rating

    @pytest.mark.parametrize("trend,rating", [
        ("up", POSITIVE), ("stable", NEUTRAL), ("down", NEGATIVE), ("no_data", UNKNOWN), (None, UNKNOWN),
    ])
    def test_analyst_revisions(self, trend, rating):
        assert rate_analyst_revisions(trend).rating == rating

    @pytest.mark.parametrize("status,rating", [
        ("verified_warning", NEGATIVE), ("verified_clear", NEUTRAL), ("unverified", UNKNOWN), (None, UNKNOWN),
    ])
    def test_event_risk(self, status, rating):
        assert rate_event_risk(status, 3).rating == rating


# ── Hard red flags (the only thing that can veto) ─────────────────────────────

class TestRedFlags:
    HARD_MISS = [_report(1.00, 0.80)]   # -20%

    def test_miss_plus_selloff_is_flagged(self):
        raw = _raw(reports=self.HARD_MISS,
                   reaction={"report_date": "2026-12-09", "pct": -8.0, "basis": "next_day"})
        flags = detect_red_flags(raw, False, TODAY)
        assert len(flags) == 1 and "-20.0%" in flags[0]

    def test_miss_without_selloff_is_not_flagged(self):
        raw = _raw(reports=self.HARD_MISS)   # reaction +3%
        assert detect_red_flags(raw, False, TODAY) == []

    def test_selloff_without_hard_miss_is_not_flagged(self):
        raw = _raw(reaction={"report_date": "2026-12-09", "pct": -12.0, "basis": "next_day"})
        assert detect_red_flags(raw, False, TODAY) == []

    def test_old_report_is_not_flagged(self):
        raw = _raw(reports=self.HARD_MISS,
                   reaction={"report_date": "2026-10-20", "pct": -8.0, "basis": "next_day"})
        assert detect_red_flags(raw, False, TODAY) == []

    def test_solvency_stress_by_leverage(self):
        raw = _raw(fcf_ttm=-1_000e6, net_debt=40_000e6, ebitda_ttm=5_000e6)   # 8x
        assert "estrés de solvencia" in detect_red_flags(raw, False, TODAY)[0]

    def test_solvency_stress_by_coverage(self):
        raw = _raw(fcf_ttm=-1_000e6, op_income_ttm=1_000e6, interest_ttm=900e6)   # 1.1x
        assert len(detect_red_flags(raw, False, TODAY)) == 1

    def test_solvency_stress_by_non_positive_ebitda_with_debt(self):
        raw = _raw(fcf_ttm=-1_000e6, net_debt=3_000e6, ebitda_ttm=-200e6)
        assert len(detect_red_flags(raw, False, TODAY)) == 1

    def test_high_leverage_with_positive_fcf_is_not_flagged(self):
        raw = _raw(fcf_ttm=500e6, net_debt=40_000e6, ebitda_ttm=5_000e6)
        assert detect_red_flags(raw, False, TODAY) == []

    def test_financials_are_exempt_from_solvency_flag(self):
        raw = _raw(fcf_ttm=-1_000e6, net_debt=40_000e6, ebitda_ttm=5_000e6)
        assert detect_red_flags(raw, True, TODAY) == []

    def test_no_data_never_flags(self):
        assert detect_red_flags(None, False, TODAY) == []
        assert detect_red_flags({}, False, TODAY) == []


# ── Verdict ───────────────────────────────────────────────────────────────────

def _dims(*ratings):
    names = fd.DIMENSION_ORDER
    return [DossierDimension(names[i], r) for i, r in enumerate(ratings)]


class TestVerdict:
    def test_solid(self):
        assert compute_verdict(_dims(POSITIVE, POSITIVE, NEUTRAL, UNKNOWN), True) == fd.VERDICT_SOLID

    def test_two_negatives_is_weak(self):
        assert compute_verdict(_dims(NEGATIVE, NEGATIVE, POSITIVE, POSITIVE), True) == fd.VERDICT_WEAK

    def test_single_negative_without_positives_is_weak(self):
        assert compute_verdict(_dims(NEGATIVE, NEUTRAL, NEUTRAL), True) == fd.VERDICT_WEAK

    def test_single_negative_with_a_positive_is_mixed(self):
        assert compute_verdict(_dims(NEGATIVE, POSITIVE, NEUTRAL), True) == fd.VERDICT_MIXED

    def test_too_few_known_dimensions_is_unverified(self):
        assert compute_verdict(_dims(POSITIVE, POSITIVE, UNKNOWN, UNKNOWN), True) == fd.VERDICT_UNVERIFIED

    def test_no_raw_data_is_always_unverified(self):
        assert compute_verdict(_dims(POSITIVE, POSITIVE, POSITIVE, POSITIVE), False) == fd.VERDICT_UNVERIFIED


class TestBuildDossier:
    def _build(self, raw, **kw):
        args = dict(symbol_ars="XYZ.BA", trend_state="confirmed", analyst_trend="up",
                    earnings_status="verified_clear", days_to_earnings=30, today=TODAY)
        args.update(kw)
        return build_dossier(raw, **args)

    def test_healthy_company_is_solid_with_no_flags(self):
        d = self._build(_raw())
        assert d.verdict == fd.VERDICT_SOLID and d.red_flags == []

    def test_missing_raw_data_is_unverified_and_never_flags(self):
        d = self._build(None)
        assert d.verdict == fd.VERDICT_UNVERIFIED and d.red_flags == []
        assert d.rating("earnings_surprise") == UNKNOWN

    def test_financial_sector_from_raw_skips_cash_leverage(self):
        d = self._build(_raw(sector="Financial Services", fcf_ttm=-5e9, net_debt=9e10))
        assert d.rating("cash_leverage") == UNKNOWN and d.red_flags == []

    def test_known_financial_ticker_skips_cash_leverage(self):
        d = self._build(_raw(fcf_ttm=-5e9, net_debt=9e10), is_financial_ticker=True)
        assert d.rating("cash_leverage") == UNKNOWN

    def test_record_is_json_serializable_and_complete(self):
        rec = self._build(_raw()).to_record()
        json.dumps(rec)
        assert set(rec) == {"version", "verdict", "ratings", "red_flags", "metrics"}
        assert set(rec["ratings"]) == set(fd.DIMENSION_ORDER)
        assert rec["metrics"]["fcf_ttm_musd"] == 4000.0
        assert rec["metrics"]["nd_to_ebitda"] == 0.2


# ── Gate (veto) ───────────────────────────────────────────────────────────────

def _opp(**kw):
    base = dict(
        symbol="ROST.BA", name="Ross", asset_type="cedear", score=80.0, rsi_14=36.8,
        entry_price_ars=100.0, nearest_support=98.0, nearest_support_type="swing_low",
        distance_to_support_pct=0.02, catalyst=["RSI bullish divergence"], volume_ratio=0.7,
        weekly_trend="positive", invalidation_level_ars=95.0, invalidation_rationale="stop",
    )
    base.update(kw)
    return ReversalOpportunity(**base)


def _dossier(flags=(), verdict=fd.VERDICT_MIXED):
    return FundamentalDossier(verdict=verdict, dimensions=_dims(NEUTRAL, NEUTRAL, NEUTRAL), red_flags=list(flags))


class TestGate:
    def test_flag_vetoes_through_the_suppression_path(self):
        opp = _opp(fundamental_dossier=_dossier(["estrés de solvencia: ..."]))
        _apply_fundamental_gate(opp)
        assert opp.tradeable is False
        assert opp.suppression_reason.startswith("no operable: bandera fundamental dura")

    def test_weak_verdict_alone_never_vetoes(self):
        opp = _opp(fundamental_dossier=_dossier([], verdict=fd.VERDICT_WEAK))
        _apply_fundamental_gate(opp)
        assert opp.tradeable is True and opp.suppression_reason is None

    def test_no_dossier_never_vetoes(self):
        opp = _opp()
        _apply_fundamental_gate(opp)
        assert opp.tradeable is True

    def test_earlier_suppression_reason_is_never_overwritten(self):
        opp = _opp(tradeable=False, suppression_reason="no operable: ex-dividendo",
                   fundamental_dossier=_dossier(["x"]))
        _apply_fundamental_gate(opp)
        assert opp.suppression_reason == "no operable: ex-dividendo"

    def test_score_and_levels_are_untouched(self):
        opp = _opp(fundamental_dossier=_dossier(["x"]))
        _apply_fundamental_gate(opp)
        assert (opp.score, opp.invalidation_level_ars, opp.rsi_14) == (80.0, 95.0, 36.8)

    def test_pure_gate_function_is_fail_open(self):
        assert check_fundamental_gate(None) is None
        assert check_fundamental_gate(_dossier([])) is None


# ── Raw fetch (yfinance mocked) ───────────────────────────────────────────────

_REAL_FETCH_RAW = fd._fetch_raw   # captured before conftest's autouse patch replaces it


class _FakeTicker:
    """Just enough of yfinance.Ticker for _fetch_raw."""

    def __init__(self, earnings_dates_error=None):
        import pandas as pd
        self._pd = pd
        self._ed_error = earnings_dates_error
        self.earnings_history = pd.DataFrame(
            {"epsActual": [2.00, 1.91], "epsEstimate": [1.90, 1.87],
             "epsDifference": [0.10, 0.04], "surprisePercent": [0.0526, 0.0214]},
            index=pd.to_datetime(["2026-07-31", "2026-10-31"]))
        cols = pd.to_datetime(["2026-10-31", "2026-07-31", "2026-04-30", "2026-01-31"])
        self.quarterly_cashflow = pd.DataFrame(
            {c: {"Free Cash Flow": 100.0, "Operating Cash Flow": 150.0, "Capital Expenditure": -50.0}
             for c in cols})
        self.quarterly_balance_sheet = pd.DataFrame({cols[0]: {"Net Debt": 500.0}})
        self.quarterly_income_stmt = pd.DataFrame(
            {c: {"EBITDA": 250.0, "Operating Income": 200.0, "Interest Expense": 10.0} for c in cols})
        self.info = {"sector": "Consumer Cyclical", "forwardPE": 21.0,
                     "targetMeanPrice": 150.0, "currentPrice": 100.0}

    def get_earnings_dates(self, limit=8):
        if self._ed_error:
            raise self._ed_error
        pd = self._pd
        idx = pd.to_datetime(["2026-12-09 16:05"]).tz_localize("America/New_York")
        return pd.DataFrame({"EPS Estimate": [1.0], "Reported EPS": [1.05], "Surprise(%)": [5.0]}, index=idx)

    def history(self, start=None, end=None):
        pd = self._pd
        idx = pd.to_datetime(["2026-12-08", "2026-12-09", "2026-12-10"]).tz_localize("America/New_York")
        return pd.DataFrame({"Close": [100.0, 100.0, 104.0]}, index=idx)


class TestFetchRaw:
    def test_parses_every_section(self, monkeypatch):
        import yfinance
        monkeypatch.setattr(yfinance, "Ticker", lambda s: _FakeTicker())
        raw = _REAL_FETCH_RAW("ROST")
        assert [r["eps_act"] for r in raw["reports"]] == [1.91, 2.00]          # newest first
        assert raw["reports"][0]["surprise_pct"] == pytest.approx(2.14)       # fraction -> percent
        assert raw["fcf_ttm"] == 400.0 and raw["capex_ttm"] == -200.0
        assert raw["net_debt"] == 500.0 and raw["ebitda_ttm"] == 1000.0 and raw["interest_ttm"] == 40.0
        assert raw["reaction"] == {"report_date": "2026-12-09", "pct": 4.0, "basis": "next_day"}
        assert raw["analyst_upside_pct"] == 50.0 and raw["sector"] == "Consumer Cyclical"

    def test_missing_lxml_only_disables_the_reaction(self, monkeypatch):
        import yfinance
        monkeypatch.setattr(
            yfinance, "Ticker",
            lambda s: _FakeTicker(ImportError("Missing optional dependency 'lxml'")))
        raw = _REAL_FETCH_RAW("ROST")
        assert "reaction" not in raw and len(raw["reports"]) == 2 and raw["fcf_ttm"] == 400.0
        assert rate_market_reaction(raw, TODAY).rating == UNKNOWN
        assert rate_earnings_surprise(raw).rating != UNKNOWN

    def test_total_failure_returns_none_without_raising(self, monkeypatch):
        import yfinance

        class Boom:
            def __getattr__(self, name):
                raise RuntimeError("down")
        monkeypatch.setattr(yfinance, "Ticker", lambda s: Boom())
        assert _REAL_FETCH_RAW("ROST") is None


# ── Orchestration ─────────────────────────────────────────────────────────────

class _FakeCache:
    def __init__(self):
        self.store = {}

    def news_is_fresh(self, key, ttl_days):
        return key in self.store

    def load_news(self, key):
        return self.store.get(key)

    def save_news(self, key, data):
        self.store[key] = data


class TestBuildDossiers:
    def test_argentine_stock_without_underlying_is_absent(self):
        out = build_dossiers([DossierTarget("GGAL.BA", None)], None, TODAY)
        assert out == {}

    def test_builds_one_dossier_per_target(self, monkeypatch):
        monkeypatch.setattr(fd, "_fetch_raw", lambda s: _raw(symbol=s))
        out = build_dossiers(
            [DossierTarget("AAA.BA", "AAA", analyst_trend="up", earnings_status="verified_clear"),
             DossierTarget("BBB.BA", "BBB", analyst_trend="down", earnings_status="verified_warning",
                           days_to_earnings=2)],
            None, TODAY)
        assert set(out) == {"AAA.BA", "BBB.BA"}
        assert out["BBB.BA"].rating("event_risk") == NEGATIVE

    def test_failed_fetch_degrades_to_unverified_without_raising(self, monkeypatch):
        monkeypatch.setattr(fd, "_fetch_raw", lambda s: None)
        out = build_dossiers([DossierTarget("AAA.BA", "AAA")], None, TODAY)
        assert out["AAA.BA"].verdict == fd.VERDICT_UNVERIFIED and out["AAA.BA"].red_flags == []

    def test_second_call_is_served_from_cache(self, monkeypatch):
        calls = []
        monkeypatch.setattr(fd, "_fetch_raw", lambda s: calls.append(s) or _raw(symbol=s))
        cache = _FakeCache()
        build_dossiers([DossierTarget("AAA.BA", "AAA")], cache, TODAY)
        build_dossiers([DossierTarget("AAA.BA", "AAA")], cache, TODAY)
        assert calls == ["AAA"]

    def test_shared_underlying_is_fetched_once(self, monkeypatch):
        calls = []
        monkeypatch.setattr(fd, "_fetch_raw", lambda s: calls.append(s) or _raw(symbol=s))
        out = build_dossiers([DossierTarget("AAA.BA", "AAA"), DossierTarget("AAAD.BA", "AAA")], None, TODAY)
        assert calls == ["AAA"] and len(out) == 2

    def test_one_failing_underlying_does_not_sink_the_rest(self, monkeypatch):
        def fetch(s):
            if s == "BAD":
                raise RuntimeError("boom")
            return _raw(symbol=s)
        monkeypatch.setattr(fd, "_fetch_raw", fetch)
        out = build_dossiers([DossierTarget("BAD.BA", "BAD"), DossierTarget("OK.BA", "OK")], None, TODAY)
        assert out["BAD.BA"].verdict == fd.VERDICT_UNVERIFIED
        assert out["OK.BA"].verdict != fd.VERDICT_UNVERIFIED


# ── Recording and report ──────────────────────────────────────────────────────

class TestRecording:
    def test_signal_record_has_dossier_key_null_when_it_did_not_run(self):
        from analysis.reversal.signal_registry import _dossier_record
        assert _dossier_record(_opp()) is None

    def test_signal_record_carries_the_nested_dict(self):
        from analysis.reversal.signal_registry import _dossier_record
        rec = _dossier_record(_opp(fundamental_dossier=_dossier(["x"], fd.VERDICT_WEAK)))
        assert rec["verdict"] == "debil" and rec["red_flags"] == ["x"]

    def test_record_signals_writes_the_key(self):
        from analysis.reversal import signal_registry
        signal_registry.record_signals(
            [_opp(fundamental_dossier=_dossier())], "2026-12-15", data_date="2026-12-14")
        rows = signal_registry.load_signals()
        assert rows[-1]["fundamental_dossier"]["verdict"] == "mixto"

    def test_record_signals_writes_null_when_absent(self):
        from analysis.reversal import signal_registry
        signal_registry.record_signals([_opp()], "2026-12-15", data_date="2026-12-14")
        assert signal_registry.load_signals()[-1]["fundamental_dossier"] is None

    def test_vetoed_signal_is_recorded_suppressed(self):
        from analysis.reversal import signal_registry
        opp = _opp(fundamental_dossier=_dossier(["x"]))
        _apply_fundamental_gate(opp)
        signal_registry.record_signals([opp], "2026-12-15", data_date="2026-12-14")
        row = signal_registry.load_signals()[-1]
        assert row["outcome_status"] == "suppressed" and row["tradeable"] is False
        assert row["suppression_reason"].startswith("no operable: bandera fundamental dura")

    def test_near_miss_record_includes_dossier_only_when_present(self):
        from analysis.reversal import near_miss_tracker as nm
        rec = nm.NearMissRecord(
            scan_date="2026-12-15", symbol="AAA.BA", failed_criteria=["no_catalyst"], margins={},
            computed_score=50.0, rsi=40.0, vol_ratio=0.7, support_distance_pct=0.02, weekly_trend="positive")
        nm.record_near_misses([rec], "2026-12-15", dossiers={"AAA.BA": _dossier()})
        rec2 = nm.NearMissRecord(
            scan_date="2026-12-15", symbol="BBB.BA", failed_criteria=["no_catalyst"], margins={},
            computed_score=50.0, rsi=40.0, vol_ratio=0.7, support_distance_pct=0.02, weekly_trend="positive")
        nm.record_near_misses([rec2], "2026-12-15")
        rows = {r["symbol"]: r for r in nm.load_near_misses()}
        assert rows["AAA.BA"]["fundamental_dossier"]["verdict"] == "mixto"
        assert "fundamental_dossier" not in rows["BBB.BA"]


class TestReport:
    def test_block_shows_verdict_icons_and_only_negative_detail(self):
        from output.reversal_report import _dossier_lines
        d = FundamentalDossier(
            verdict=fd.VERDICT_WEAK,
            dimensions=[DossierDimension("earnings_surprise", POSITIVE, "EPS +4%"),
                        DossierDimension("cash_leverage", NEGATIVE, "FCF TTM -10,000M USD")],
            red_flags=["estrés de solvencia: ..."])
        text = "\n".join(_dossier_lines(d))
        assert "DÉBIL" in text and "resultados ✅" in text and "caja/deuda ❌" in text
        assert "FCF TTM -10,000M USD" in text and "EPS +4%" not in text
        assert "Bandera dura" in text

    def test_block_is_absent_when_dossier_did_not_run(self):
        from output.reversal_report import _dossier_lines
        assert _dossier_lines(None) == []


# ── End to end through scan_reversals(record=True) ───────────────────────────

class TestScannerIntegration:
    @staticmethod
    def _scan(monkeypatch, raw):
        from unittest.mock import patch

        from analysis.reversal import signal_registry
        from analysis.reversal.reversal_scanner import scan_reversals
        from data.earnings import EarningsCheckResult, EarningsCheckStatus
        from tests.test_liquidity import _build_bundle, _passing_metrics

        bundle, df = _build_bundle("XYZ.BA", volume=1_000_000.0)
        bundle.metadata.symbol_underlying = "XYZ"
        bundle.ccl_series = None      # a MagicMock here would leak into the FX enrichment
        bundle.mep_series = None
        metrics = _passing_metrics("XYZ.BA", df, adv_ars=100_000_000.0)
        monkeypatch.setattr(fd, "_fetch_raw", lambda s: raw)
        monkeypatch.setattr("analysis.reversal.analyst_revision._fetch_one",
                            lambda s: {"trend": "up", "n_analysts": 10})
        with patch("analysis.reversal.reversal_scanner._compute_metrics", return_value=metrics), \
             patch("analysis.reversal.reversal_scanner.check_earnings_warning",
                   return_value=EarningsCheckResult(EarningsCheckStatus.VERIFIED_CLEAR)):
            opps = scan_reversals([bundle], scan_date="2026-12-15", record=True, cache=None,
                                  positions=[], outcomes=[], data_date="2026-12-14")
        return opps, signal_registry.load_signals()

    def test_hard_flag_vetoes_and_is_recorded_suppressed(self, monkeypatch):
        raw = _raw(fcf_ttm=-1_000e6, net_debt=40_000e6, ebitda_ttm=5_000e6)   # 8x with burning FCF
        opps, rows = self._scan(monkeypatch, raw)
        assert len(opps) == 1 and opps[0].tradeable is False
        assert opps[0].fundamental_dossier.red_flags
        row = rows[-1]
        assert row["outcome_status"] == "suppressed"
        assert row["suppression_reason"].startswith("no operable: bandera fundamental dura")
        assert row["fundamental_dossier"]["ratings"]["analyst_revisions"] == "positive"

    def test_healthy_company_stays_tradeable_and_dossier_is_recorded(self, monkeypatch):
        opps, rows = self._scan(monkeypatch, _raw())
        assert opps[0].tradeable is True and opps[0].suppression_reason is None
        assert rows[-1]["outcome_status"] == "pending"
        assert rows[-1]["fundamental_dossier"]["verdict"] in {"solido", "mixto"}

    def test_dossier_failure_never_blocks_the_signal(self, monkeypatch):
        def boom(*a, **k):
            raise RuntimeError("dossier down")
        monkeypatch.setattr(fd, "build_dossiers", boom)
        opps, rows = self._scan(monkeypatch, _raw())
        assert opps[0].tradeable is True and rows[-1]["fundamental_dossier"] is None
