"""Decision #65: criteria_version on signals / near-misses, derived for history."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import List

import pytest

from analysis.reversal import criteria_version as cv
from analysis.reversal import near_miss_tracker as nm
from analysis.reversal import signal_registry as sr
from scripts import outcomes_v2_report as rep


class TestHistory:
    def test_ordered_unique_and_current_is_last(self):
        dates = [v.first_scan_date for v in cv.CRITERIA_HISTORY]
        names = [v.version for v in cv.CRITERIA_HISTORY]
        assert dates == sorted(dates) and len(set(dates)) == len(dates)
        assert len(set(names)) == len(names)
        assert cv.CRITERIA_VERSION == cv.CRITERIA_HISTORY[-1].version == "rev-4"

    @pytest.mark.parametrize("scan_date,expected", [
        ("2026-06-30", "rev-0"),
        ("2026-09-10", "rev-0"),
        ("2026-09-11", "rev-1"),
        ("2026-11-25", "rev-1"),   # run before the ex-dividend gate commit (13:37)
        ("2026-11-27", "rev-2"),
        ("2026-12-10", "rev-2"),
        ("2026-12-15", "rev-3"),   # dossier veto on, criterion 6 still inert
        ("2026-12-16", "rev-4"),
        ("2027-03-01", "rev-4"),
    ])
    def test_boundaries(self, scan_date, expected):
        assert cv.criteria_version_for(scan_date) == expected

    def test_stored_value_wins_over_the_derived_one(self):
        assert cv.criteria_version_of({"scan_date": "2026-09-12", "criteria_version": "rev-9"}) == "rev-9"
        assert cv.criteria_version_of({"scan_date": "2026-09-12"}) == "rev-1"
        assert cv.criteria_version_of({"scan_date": "2026-09-12", "criteria_version": None}) == "rev-1"


def test_fingerprint_tripwire():
    """A selection constant changed. Either bump CRITERIA_VERSION (new CRITERIA_HISTORY
    entry + DECISIONS entry) or, if selection is not affected, re-pin the fingerprint
    and say why in the commit."""
    assert cv.criteria_fingerprint() == cv.CRITERIA_FINGERPRINT


def test_sql_macro_matches_python():
    from analysis.query import get_connection
    conn = get_connection()
    for d in ("2026-09-10", "2026-09-11", "2026-11-25", "2026-11-27", "2026-12-15", "2026-12-16"):
        sql = conn.execute("SELECT criteria_version_for(CAST(? AS DATE))", [d]).fetchone()[0]
        assert sql == cv.criteria_version_for(d), d


@dataclass
class _Opp:
    symbol: str = "AAA.BA"
    score: float = 60.0
    rsi_14: float = 35.0
    entry_price_ars: float = 100.0
    invalidation_level_ars: float = 95.0
    nearest_support: float = 96.4
    nearest_support_type: str = "MA50"
    catalyst: List[str] = field(default_factory=lambda: ["MA200 bounce/proximity"])
    weekly_trend: str = "neutral"
    tradeable: bool = False  # no paper-position side effects


@pytest.fixture
def paths(tmp_path, monkeypatch):
    monkeypatch.setattr(sr, "SIGNALS_PATH", tmp_path / "signals.jsonl")
    monkeypatch.setattr(nm, "NEAR_MISSES_PATH", tmp_path / "near_misses.jsonl")
    return tmp_path


class TestRecords:
    def test_signal_records_the_live_version(self, paths):
        sr.record_signals([_Opp()], "2026-12-18", data_date="2026-12-17")
        assert sr.load_signals()[0]["criteria_version"] == cv.CRITERIA_VERSION

    def test_near_miss_records_the_live_version(self, paths):
        r = nm.NearMissRecord(
            scan_date="2026-12-18", symbol="BBB.BA", failed_criteria=["no_catalyst"],
            margins={}, computed_score=45.0, rsi=33.0, vol_ratio=0.7,
            support_distance_pct=2.0, weekly_trend="neutral",
        )
        nm.record_near_misses([r], "2026-12-18", data_date="2026-12-17")
        assert nm.load_near_misses()[0]["criteria_version"] == cv.CRITERIA_VERSION


def _v2(scan_date, symbol, status="stop_hit", r=-1.0):
    return {"scan_date": scan_date, "symbol": symbol, "status_s3": status, "status_v2": status,
            "r_s3": r, "r_s3_net": r - 0.3}


class TestReportVersionView:
    def test_groups_decision_rows_by_version_preferring_the_stored_one(self):
        recs = [_v2("2026-09-15", "A.BA"), _v2("2026-11-27", "B.BA"), _v2("2026-12-16", "C.BA"),
                _v2("2026-12-16", "D.BA", status="pending")]
        signals = [{"scan_date": "2026-12-16", "symbol": "C.BA", "criteria_version": "rev-9"}]
        by = rep.version_rows(recs, "2026-09-11", set(), signals)
        assert {k: [r["symbol"] for r in v] for k, v in by.items()} == {
            "rev-1": ["A.BA"], "rev-2": ["B.BA"], "rev-9": ["C.BA"]}

    def test_excludes_exposure_duplicates(self):
        recs = [_v2("2026-09-15", "A.BA"), _v2("2026-09-16", "A.BA")]
        by = rep.version_rows(recs, "2026-09-11", {("2026-09-16", "A.BA")}, [])
        assert [r["scan_date"] for r in by["rev-1"]] == ["2026-09-15"]

    def test_view_prints(self, capsys):
        rep.print_version_view("X", [_v2("2026-09-15", "A.BA")], "2026-09-11", set(), [])
        out = capsys.readouterr().out
        assert "rev-1" in out and "2026-09-11" in out
