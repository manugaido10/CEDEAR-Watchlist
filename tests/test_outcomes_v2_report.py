"""outcomes_v2 report: --since (clean corpus), S3 first and the decision point (Decision #49)."""

from __future__ import annotations

import pytest

from scripts import outcomes_v2_report as rep


def rec(day, status_s3, r=None, net=None, symbol="T.BA", status_v2="stop_hit", **kw):
    return {"scan_date": day, "symbol": symbol, "status_v2": status_v2, "status_s3": status_s3,
            "r_s3": r, "r_s3_net": net, "r_s2": -1.0, "r_s1": -1.2,
            "entry_open_ars": 1000.0, "risk_orig_ars": 50.0, **kw}


RECS = [
    rec("2026-09-10", "stop_hit", -1.0, -1.2),                       # before --since
    rec("2026-09-11", "stop_hit", -1.0, -1.2),
    rec("2026-09-11", "target_5pct", 2.0, 1.8, symbol="U.BA"),       # same date: counted once
    rec("2026-09-12", "no_entry_gap", status_v2="no_entry_gap"),
    rec("2026-09-13", "lateral", 0.5, 0.3),
    rec("2026-09-14", "unresolved_data_error", status_v2="unresolved_data_error"),
    rec("2026-09-15", "not_instrumented", status_v2="not_instrumented"),
    rec("2026-09-16", "pending"),                                    # S2 resolved, S3 pending
    rec("2026-09-17", "stop_hit", -1.0, -1.2, counterfactual=True),
    rec("2026-09-18", "stop_hit", -1.0, -1.2, symbol="D.BA"),        # exposure duplicate
    {"scan_date": "2026-09-19", "symbol": "L.BA", "status_v2": "stop_hit", "r_s2": -1.0},   # no S3
]
DUPS = {("2026-09-18", "D.BA")}


class TestDecisionPoint:
    @staticmethod
    def _dates(since, dups=DUPS):
        return sorted({r["scan_date"] for r in rep.decision_point_rows(RECS, since, dups)})

    def test_counts_only_measured_s3_dates_of_the_clean_dedup_corpus(self):
        assert self._dates("2026-09-11") == ["2026-09-11", "2026-09-12", "2026-09-13"]

    def test_default_since_is_audit_clean_corpus(self):
        assert rep.CLEAN_SINCE == "2026-09-11" and rep.DECISION_POINT_DATES == 36

    def test_since_changes_the_corpus(self):
        assert len(self._dates("2026-09-01")) == 4

    def test_without_dedup_the_duplicate_date_counts(self):
        assert "2026-09-18" in self._dates("2026-09-11", set())

    def test_expectancy_is_net_s3_per_date(self):
        g = rep.decision_point(RECS, "2026-09-11", DUPS)
        assert g["n_dates"] == 3 and g["n_rows"] == 4
        assert g["mean_per_date"] == pytest.approx(((-1.2 + 1.8) / 2 + 0.0 + 0.3) / 3)

    @pytest.mark.parametrize("n, net, met", [(36, 0.1, True), (35, 0.1, False), (36, 0.0, False),
                                             (36, -0.1, False), (40, 0.1, True)])
    def test_met_needs_both_dates_and_positive_net(self, n, net, met):
        recs = [rec(f"2027-{1 + i // 28:02d}-{1 + i % 28:02d}", "lateral", 1.0, net) for i in range(n)]
        assert rep.decision_point(recs, "2026-09-11", set())["met"] is met

    def test_positive_gross_but_negative_net_is_not_met(self):
        recs = [rec(f"2027-{1 + i // 28:02d}-{1 + i % 28:02d}", "lateral", 0.1, -0.1) for i in range(40)]
        assert rep.decision_point(recs, "2026-09-11", set())["met"] is False


class TestModels:
    def test_s3_is_first_everywhere(self):
        assert [m for m, _ in rep.MODELS] == ["S3", "S2", "S1"]
        assert rep.STEPS[-3:] == ["s3", "s2", "s1"]

    def test_row_r_reads_the_stored_model_fields(self):
        r = rec("2026-09-11", "target_5pct", 2.0, 1.8)
        assert (rep._row_r(r, "S3"), rep._row_r(r, "S3", net=True)) == (2.0, 1.8)
        assert rep._row_r(r, "S2") == -1.0
        assert rep._row_r(r, "S2", net=True) == pytest.approx(-1.0 - 0.0111 * 1000 / 50)

    def test_s3_pending_has_no_r_and_no_entry_is_zero(self):
        assert rep._row_r(rec("d", "pending"), "S3") is None
        ne = rec("d", "no_entry_gap", status_v2="no_entry_gap")
        assert [rep._row_r(ne, m, net=True) for m, _ in rep.MODELS] == [0.0, 0.0, 0.0]

    def test_tables_list_s3_first_and_declare_s3_pending_rows(self, capsys):
        rows = [{"key": (r["scan_date"], r["symbol"]), "date": r["scan_date"],
                 "st": {m: rep._status(r, m) for m, _ in rep.MODELS},
                 "r": {m: rep._row_r(r, m) for m, _ in rep.MODELS},
                 "net": {m: rep._row_r(r, m, net=True) for m, _ in rep.MODELS}}
                for r in (RECS[1], RECS[2], RECS[7])]
        rep.print_models("X", rows, set())
        out = capsys.readouterr().out
        assert out.index("      S3 ") < out.index("      S2 ") < out.index("      S1 ")
        assert "fuera por S3 pendiente: T 09-16" in out and "EE pareado" in out


def test_main_runs_on_an_empty_corpus(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    d = tmp_path / "data" / "reversal_tracking"
    d.mkdir(parents=True)
    for n in ("signals", "outcomes", "outcomes_v2"):
        (d / f"{n}.jsonl").write_text("")
    assert rep.main([]) == 0
    out = capsys.readouterr().out
    assert "0 / 36 fechas" in out and "NO cumplido" in out


def test_step_tables_leave_out_rows_with_s3_pending(monkeypatch):
    import pandas as pd
    from datetime import date

    idx = pd.bdate_range("2026-11-09", periods=4)
    h = pd.DataFrame([(995,) * 4, (1000,) * 4, (1000, 1000, 930, 980), (985,) * 4], index=idx,
                     columns=["open", "high", "low", "close"], dtype=float).assign(volume=1000)
    monkeypatch.setattr(rep, "cache_history_loader", lambda s: h)
    s = {"scan_date": "2026-11-11", "data_date": "2026-11-10", "symbol": "T.BA",
         "entry_price_ars": 1000.0, "invalidation_level_ars": 950.0}
    k = ("2026-11-11", "T.BA")
    v1 = {k: {"scan_date": k[0], "symbol": k[1], "outcome": "stop_hit", "next_open_ars": 1000.0,
              "entry_bar_date": "2026-11-10"}}
    rows, skipped = rep.collect([s], v1, date(2026, 11, 13))
    assert rows == [] and skipped == [k + ("S3 pendiente",)]
    rows, skipped = rep.collect([s], v1, date(2026, 12, 31))      # window over: lateral in S3
    assert skipped == [] and (rows[0]["v2"], rows[0]["s3"]) == ("stop_hit", "lateral")
