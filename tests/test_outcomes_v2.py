"""P4 fase 1: outcomes_v2 (window -> entry -> exit), parallel to v1."""

from __future__ import annotations

import hashlib
from datetime import date

import pandas as pd
import pytest

import json

import analysis.reversal.outcomes_v2 as v2


@pytest.fixture(autouse=True)
def _no_real_overrides(tmp_path, monkeypatch):
    """Hermetic: never read data/sources/entry_bar_overrides.json from the repo."""
    monkeypatch.setattr(v2, "ENTRY_BAR_OVERRIDES_PATH", tmp_path / "absent_overrides.json")

TODAY = date(2026, 12, 31)  # past every deadline used below


def hist(start, rows):
    """rows: (open, high, low, close[, volume]) per business day."""
    idx = pd.bdate_range(start, periods=len(rows))
    cols = ["open", "high", "low", "close", "volume"]
    data = [tuple(r) + (1000,) * (5 - len(r)) for r in rows]
    return pd.DataFrame(data, index=idx, columns=cols)


def flat(p, vol=1000):
    return (p, p, p, p, vol)


def sig(**kw):
    s = {"scan_date": "2026-11-11", "data_date": "2026-11-10", "symbol": "T.BA",
         "entry_price_ars": 1000.0, "invalidation_level_ars": 950.0}
    s.update(kw)
    return s


# 11-09 Mon, 11-10 Tue (entry bar), 11-11 Wed (scan_date), 11-12 ...
def base_rows(*after):
    return [flat(995.0), flat(1000.0), *after]


def run(rows, signal=None, v1=None):
    return v2.assess_v2(signal or sig(), hist("2026-11-09", rows), v1, TODAY)


class TestSimulate:
    def test_window_includes_scan_date_bar(self):
        # scan_date bar (11-11) breaks the stop; v1 window (> scan_date) never sees it.
        h = hist("2026-11-09", base_rows((1000, 1000, 940, 960), flat(1000)))
        sc, dl = date(2026, 11, 11), date(2026, 12, 1)
        kw = dict(entry_close=1000.0, stop=950.0, scan_dt=sc, deadline=dl, today=TODAY,
                  enter_at_open=False, exit_model=v2.EXIT_V1)
        old = v2.simulate(h[h.index > pd.Timestamp(sc)], **kw)
        new = v2.simulate(v2.window_bars(h, pd.Timestamp("2026-11-10"), dl), **kw)
        assert old["status"] == v2.ST_LATERAL
        assert new["status"] == v2.ST_STOP

    def test_no_entry_when_open_at_or_below_stop(self):
        r = run(base_rows((950, 960, 945, 955)))
        assert r["status_v2"] == v2.ST_NO_ENTRY and r["entered"] is False
        assert r["r_s2"] is None and r["exit_s2_ars"] is None

    def test_s2_stop_at_level_s1_at_close(self):
        r = run(base_rows((990, 995, 940, 945)))
        assert r["status_v2"] == v2.ST_STOP
        assert r["exit_s2_ars"] == 950.0 and r["exit_s1_ars"] == 945.0
        assert r["r_s2"] == pytest.approx((950 - 990) / 50)
        assert r["r_s1"] == pytest.approx((945 - 990) / 50)

    def test_s2_stop_fills_at_open_when_bar_opens_below_stop(self):
        r = run(base_rows((990, 995, 995, 995), (930, 940, 920, 935)))
        assert r["status_v2"] == v2.ST_STOP
        assert r["exit_s2_ars"] == 930.0       # gap: filled at the open, R < -1
        assert r["exit_s1_ars"] == 935.0
        assert r["r_s2"] < -1

    def test_targets_relative_to_open_and_at_close(self):
        # entry at open 990 -> +5 % = 1039.5, +8 % = 1069.2
        r = run(base_rows((990, 1050, 990, 1045)))
        assert r["status_v2"] == v2.ST_T5 and r["exit_s2_ars"] == 1045.0
        r = run(base_rows((990, 1100, 990, 1075)))
        assert r["status_v2"] == v2.ST_T8

    def test_stop_wins_over_target_same_day(self):
        r = run(base_rows((990, 1100, 940, 1080)))
        assert r["status_v2"] == v2.ST_STOP

    def test_exit_models_never_change_state(self):
        for bar in [(990, 995, 940, 945), (990, 1100, 990, 1075), (990, 995, 990, 992)]:
            h = hist("2026-11-09", base_rows(bar))
            kw = dict(entry_close=1000.0, stop=950.0, scan_dt=date(2026, 11, 11),
                      deadline=date(2026, 12, 1), today=TODAY, enter_at_open=True)
            w = v2.window_bars(h, pd.Timestamp("2026-11-10"), date(2026, 12, 1))
            states = {v2.simulate(w, exit_model=m, **kw)["status"] for m in (v2.EXIT_V1, v2.EXIT_S1, v2.EXIT_S2)}
            assert len(states) == 1

    def test_lateral_and_pending(self):
        rows = base_rows((990, 1000, 985, 995), flat(996))
        assert run(rows)["status_v2"] == v2.ST_LATERAL
        pend = v2.assess_v2(sig(), hist("2026-11-09", rows), None, date(2026, 11, 13))
        assert pend["status_v2"] == v2.ST_PENDING


class TestOrderAndSteps:
    def test_window_step_changes_state_entry_step_changes_r(self):
        h = hist("2026-11-09", base_rows((1000, 1000, 940, 960), flat(1000)))
        s, v1 = sig(), {"next_open_ars": 1000.0, "entry_bar_date": "2026-11-10"}
        st = v2.assess_steps(s, h, v1, TODAY)
        assert st["v1"]["status"] == v2.ST_LATERAL and st["a"]["status"] == v2.ST_STOP
        assert st["b"]["status"] == v2.ST_STOP          # same open as entry: no further change
        assert st["window_start_is_scan_date"] is True

    def test_gap_row_is_no_entry_in_b_only(self):
        h = hist("2026-11-09", base_rows((940, 945, 900, 920), flat(930)))
        st = v2.assess_steps(sig(), h, {"next_open_ars": 940.0}, TODAY)
        assert st["a"]["status"] == v2.ST_STOP and st["b"]["status"] == v2.ST_NO_ENTRY


class TestBasis:
    def test_adjusted_cache_is_rescaled_to_recorded_basis(self):
        # cache rescaled by 1/1.0067 after the signal (BNG-like); entry/stop recorded raw.
        k = 1 / 1.0067
        rows = [tuple(x * k for x in r[:4]) + (1000,) for r in
                base_rows((990, 995, 940, 945))]
        r = v2.assess_v2(sig(), hist("2026-11-09", rows), {"next_open_ars": 990.0}, TODAY)
        assert r["basis_adjusted"] is True and r["basis_factor"] == pytest.approx(1.0067, abs=1e-4)
        assert r["exit_s2_ars"] == 950.0 and r["r_s2"] == pytest.approx(-0.8)

    def test_noise_below_tolerance_is_not_rescaled(self):
        rows = base_rows((990, 995, 940, 945))
        rows[1] = flat(1000.05)
        r = v2.assess_v2(sig(), hist("2026-11-09", rows), None, TODAY)
        assert r["basis_adjusted"] is False

    def test_impossible_factor_is_data_error(self):
        rows = [tuple(x / 51 for x in r[:4]) + (1000,) for r in base_rows((990, 995, 940, 945))]
        r = v2.assess_v2(sig(), hist("2026-11-09", rows), None, TODAY)
        assert r["status_v2"] == v2.ST_ERROR and r["data_error_reason"] == v2.ERR_BASIS_MISMATCH
        assert r["r_s2"] is None

    def test_hwm_like_unmatched_entry_far_from_price_level_is_basis_error(self):
        # no data_date, entry 51x the cache level: close-match fails, but it is a data error
        rows = [tuple(x / 51 for x in r[:4]) + (1000,) for r in base_rows((990, 995, 940, 945))]
        r = v2.assess_v2(sig(data_date=None), hist("2026-11-09", rows), None, TODAY)
        assert r["status_v2"] == v2.ST_ERROR and r["data_error_reason"] == v2.ERR_BASIS_MISMATCH
        assert r["basis_factor"] == pytest.approx(51, rel=0.1)

    def test_invalid_denominator_is_data_error_not_gap(self):
        r = run(base_rows((990, 995, 940, 945)), signal=sig(invalidation_level_ars=1005.0))
        assert r["status_v2"] == v2.ST_ERROR and r["data_error_reason"] == v2.ERR_INVALID_DENOMINATOR

    def test_missing_entry_bar_is_not_instrumented(self):
        r = run(base_rows((990, 995, 940, 945)), signal=sig(data_date="2026-01-05"))
        # no instrumentation is NOT a data error: separate status, same reason code
        assert r["status_v2"] == v2.ST_NOT_INSTRUMENTED and r["data_error_reason"] == v2.ERR_NO_ENTRY_BAR


class TestFlags:
    def test_bar_jump_flag_only_state_unchanged(self):
        r = run(base_rows((990, 995, 990, 992), (1250, 1260, 1240, 1255)))
        assert "bar_jump" in r["data_flags"]
        assert r["status_v2"] == v2.ST_T8

    def test_flat_zero_trigger_flag(self):
        r = run(base_rows((990, 995, 990, 992), flat(900, vol=0)))
        assert r["status_v2"] == v2.ST_STOP and "flat_zero_trigger" in r["data_flags"]

    def test_illiquid_zero_volume_bar_without_trigger_not_flagged_as_trigger(self):
        r = run(base_rows(flat(990, vol=0), (990, 1000, 985, 995)))
        assert "flat_zero_trigger" not in r["data_flags"] and r["n_flat_zero_bars"] == 1

    def test_ex_div_in_window_flags_without_changing_state(self):
        rows = base_rows((990, 995, 985, 990), flat(990))
        a = run(rows)
        b = run(rows, signal=sig(ex_div_date="2026-11-20"))
        assert b["ex_div_in_window"] is True and b["basis_uncertain"] is True
        assert (b["status_v2"], b["r_s2"]) == (a["status_v2"], a["r_s2"])
        c = run(rows, signal=sig(ex_div_date="2027-02-01"))
        assert c["ex_div_in_window"] is False


class TestBuildAndIO:
    def _signals(self):
        return [sig(), sig(symbol="P.BA", scan_date="2026-12-30", data_date="2026-12-29"),
                sig(symbol="N.BA", tradeable=False), sig(symbol="X.BA")]

    def _loader(self, symbol):
        if symbol == "X.BA":
            return None
        if symbol == "P.BA":
            return hist("2026-12-28", [flat(1000), flat(1000), flat(1000)])
        return hist("2026-11-09", base_rows((990, 995, 940, 945)))

    def test_pending_transient_and_not_tradeable_not_stored(self):
        recs, stats = v2.build_v2(self._signals(), {}, {}, self._loader, date(2026, 12, 30))
        assert [r["symbol"] for r in recs] == ["T.BA"]
        assert stats["pending"] == 1 and stats["transient_skipped"] == 1 and stats["not_tradeable"] == 1

    def test_idempotent_and_existing_records_untouched(self, tmp_path):
        recs, _ = v2.build_v2(self._signals(), {}, {}, self._loader, TODAY)
        path = tmp_path / "o2.jsonl"
        v2.save_v2(recs, path)
        h1 = hashlib.md5(path.read_bytes()).hexdigest()
        recs2, stats = v2.build_v2(self._signals()[:1], {}, v2.load_v2(path), self._loader, TODAY)
        assert stats["kept"] == 1 and stats["new"] == 0
        v2.save_v2(recs2, path)
        assert hashlib.md5(path.read_bytes()).hexdigest() == h1

    def test_v1_outcomes_file_is_never_written(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        v1p = tmp_path / "outcomes.jsonl"
        v1p.write_text('{"scan_date": "2026-11-11", "symbol": "T.BA"}\n')
        before = hashlib.md5(v1p.read_bytes()).hexdigest()
        recs, _ = v2.build_v2(self._signals(), {}, {}, self._loader, TODAY)
        v2.save_v2(recs, tmp_path / "data" / "o2.jsonl")
        assert hashlib.md5(v1p.read_bytes()).hexdigest() == before
        assert v2.OUTCOMES_V2_PATH.name == "outcomes_v2.jsonl" and v2.OUTCOMES_V2_PATH.name != "outcomes.jsonl"


class TestDetectorsAudit:
    def test_jump_over_50pct_is_data_error_and_leaves_statistics(self):
        r = run(base_rows((990, 995, 990, 992), (1500, 1510, 1490, 1500)))
        assert r["status_v2"] == v2.ST_ERROR and r["data_error_reason"] == v2.ERR_PRICE_JUMP
        assert r["r_s2"] is None and r["r_s1"] is None and r["exit_s2_ars"] is None

    def test_jump_between_20_and_50_is_only_a_flag(self):
        r = run(base_rows((990, 995, 990, 992), (1300, 1310, 1290, 1300)))
        assert r["status_v2"] == v2.ST_T8 and "bar_jump" in r["data_flags"]
        assert r["r_s2"] is not None

    def test_jump_after_the_trigger_is_ignored(self):
        r = run(base_rows((990, 995, 940, 945), (2000, 2010, 1990, 2000)))
        assert r["status_v2"] == v2.ST_STOP

    def test_entry_exit_ratio_matching_a_split_is_data_error(self):
        # close 1000 -> 500 is exactly -50 % (not a >50 % jump) but entry/exit ~ 2
        r = run(base_rows((990, 995, 480, 500)))
        assert r["max_bar_jump"] == pytest.approx(0.5)
        assert r["status_v2"] == v2.ST_ERROR and r["data_error_reason"] == v2.ERR_RATIO_CHANGE

    def test_ratio_helper(self):
        assert v2.is_ratio_change(1000, 500) and v2.is_ratio_change(500, 1000)
        assert v2.is_ratio_change(1000, 20.2)
        assert not v2.is_ratio_change(1000, 945) and not v2.is_ratio_change(1000, 1075)

    def test_fmcc_like_21pct_jump_is_verified_not_excluded(self):
        # stale quote then a 21.6 % step: flagged, stays in the statistics
        r = run(base_rows((990, 995, 990, 992), (1000, 1000, 1000, 1000), (780, 800, 770, 784)))
        assert "bar_jump" in r["data_flags"] and r["status_v2"] == v2.ST_STOP and r["r_s2"] is not None


class TestCostAndAggregation:
    def test_cost_in_r(self):
        assert v2.cost_in_r(1000.0, 50.0) == pytest.approx(0.0111 * 1000 / 50)
        assert v2.cost_in_r(1000.0, 0.0) is None and v2.cost_in_r(None, 50.0) is None

    def test_aggregate_by_date(self):
        a = v2.aggregate_by_date([("d1", 1.0), ("d1", 3.0), ("d2", -1.0), ("d3", None)])
        assert (a["n_rows"], a["n_dates"]) == (3, 2)
        assert a["mean_per_date"] == pytest.approx(0.5)          # (2 + -1) / 2
        assert a["mean_per_row"] == pytest.approx(1.0)
        assert a["se_per_date"] == pytest.approx(1.5)            # std(2,-1)=2.1213 / sqrt(2)
        assert v2.aggregate_by_date([("d", 1.0)])["se_per_date"] != v2.aggregate_by_date([("d", 1.0)])["se_per_date"]  # nan


class TestRefreshFailOpen:
    def test_refresh_never_raises_and_warns(self, tmp_path, caplog):
        bad = tmp_path / "signals.jsonl"
        bad.write_text("{not json\n")
        with caplog.at_level("WARNING"):
            assert v2.refresh_outcomes_v2(signals_path=bad, outcomes_v1_path=tmp_path / "o.jsonl",
                                          path=tmp_path / "o2.jsonl") is None
        assert any("outcomes_v2: refresh failed" in r.getMessage() for r in caplog.records)
        assert not (tmp_path / "o2.jsonl").exists()

    def test_refresh_writes_only_v2(self, tmp_path):
        sp, v1p = tmp_path / "signals.jsonl", tmp_path / "outcomes.jsonl"
        import json
        sp.write_text(json.dumps(sig()) + "\n"); v1p.write_text("")
        before = hashlib.md5(v1p.read_bytes()).hexdigest()
        st = v2.refresh_outcomes_v2(sp, v1p, tmp_path / "outcomes_v2.jsonl",
                                    load_history=lambda s: hist("2026-11-09", base_rows((990, 995, 940, 945))),
                                    today=TODAY)
        assert st["new"] == 1 and len(v2.load_v2(tmp_path / "outcomes_v2.jsonl")) == 1
        assert hashlib.md5(v1p.read_bytes()).hexdigest() == before

    def test_scan_continues_when_v2_hook_fails(self, tmp_path, monkeypatch, caplog):
        import analysis.reversal.near_miss_tracker as nm
        import analysis.reversal.outcome_tracker as ot
        import analysis.reversal.regime_snapshot as rs
        import analysis.reversal.reversal_scanner as scanner
        import analysis.reversal.signal_registry as sr

        monkeypatch.chdir(tmp_path)
        d = tmp_path / "data" / "reversal_tracking"; d.mkdir(parents=True)
        monkeypatch.setattr(sr, "SIGNALS_PATH", d / "signals.jsonl")
        monkeypatch.setattr(nm, "NEAR_MISSES_PATH", d / "near_misses.jsonl")
        monkeypatch.setattr(ot, "OUTCOMES_PATH", d / "outcomes.jsonl")
        monkeypatch.setattr(rs, "REGIME_SNAPSHOTS_PATH", d / "regime_snapshots.jsonl")

        def boom(*a, **k):
            raise RuntimeError("v2 exploded")
        monkeypatch.setattr(v2, "refresh_outcomes_v2", boom)
        with caplog.at_level("WARNING"):
            out = scanner.scan_reversals([], scan_date="2026-11-27", record=True)
        assert out == []
        assert any("outcomes_v2: hook failed" in r.getMessage() for r in caplog.records)


class TestEntryBarOverrides:
    """Decision #44: data/sources/entry_bar_overrides.json resolves not_instrumented rows."""

    # 11-09 Mon 995, 11-10 Tue 1000 (entry bar), 11-11 Wed (scan_date) ...
    ROWS = base_rows(flat(1000.0), (1005, 1010, 1000, 1008))

    @staticmethod
    def _write(path, source="run_timestamp", bar_date="2026-11-10"):
        path.write_text(json.dumps({"schema_version": 1, "overrides": [{
            "scan_date": "2026-11-11", "symbol": "T.BA", "bar_date": bar_date,
            "source": source, "evidence": {"rule": "test"}}]}))

    def _unmatched(self):
        # no data_date; the entry bar is only resolvable through an override
        return sig(data_date=None, entry_price_ars=1000.0, invalidation_level_ars=950.0)

    def test_absent_file_is_empty_and_changes_nothing(self):
        assert v2.load_entry_bar_overrides() == {}
        r = v2.assess_v2(self._unmatched(), hist("2026-11-09", base_rows(flat(1000.0), flat(1000.0))),
                         None, TODAY)
        # two bars close at 1000 -> ambiguous -> not instrumented, source stays null
        assert r["status_v2"] == v2.ST_NOT_INSTRUMENTED
        assert r["entry_bar_date"] is None and r["entry_bar_date_source"] is None

    def test_override_resolves_ambiguous_entry_bar(self, tmp_path):
        p = tmp_path / "ov.json"
        self._write(p)
        rows = [flat(1000.0), flat(1000.0), flat(1000.0), (1005, 1010, 1000, 1008)]
        ov = v2.load_entry_bar_overrides(p)
        r = v2.assess_v2(self._unmatched(), hist("2026-11-09", rows), None, TODAY, ov)
        assert r["status_v2"] != v2.ST_NOT_INSTRUMENTED
        assert r["entry_bar_date"] == "2026-11-10" and r["entry_bar_date_source"] == "run_timestamp"
        assert r["data_date"] is None
        assert r["window_start_date"] == "2026-11-11"

    def test_default_path_is_read_when_no_dict_is_passed(self, tmp_path, monkeypatch):
        p = tmp_path / "ov.json"
        self._write(p, source="session_feasibility")
        monkeypatch.setattr(v2, "ENTRY_BAR_OVERRIDES_PATH", p)
        rows = [flat(1000.0), flat(1000.0), flat(1000.0), (1005, 1010, 1000, 1008)]
        r = v2.assess_v2(self._unmatched(), hist("2026-11-09", rows), None, TODAY)
        assert r["entry_bar_date_source"] == "session_feasibility"

    def test_signal_data_date_wins_over_override(self, tmp_path):
        p = tmp_path / "ov.json"
        self._write(p, bar_date="2026-11-09")
        r = v2.assess_v2(sig(), hist("2026-11-09", self.ROWS), None, TODAY, v2.load_entry_bar_overrides(p))
        assert r["entry_bar_date"] == "2026-11-10" and r["entry_bar_date_source"] == "data_date"

    def test_close_match_and_malformed_entries_are_rejected(self, tmp_path):
        p = tmp_path / "ov.json"
        self._write(p, source="close_match")
        assert v2.load_entry_bar_overrides(p) == {}
        p.write_text("{not json")
        assert v2.load_entry_bar_overrides(p) == {}
        self._write(p, bar_date="not-a-date")
        assert v2.load_entry_bar_overrides(p) == {}

    def test_build_reassesses_not_instrumented_only_with_an_override(self, tmp_path, monkeypatch):
        rows = [flat(1000.0), flat(1000.0), flat(1000.0), (1005, 1010, 1000, 1008)]
        loader = lambda _s: hist("2026-11-09", rows)  # noqa: E731
        s = [self._unmatched()]
        recs, _ = v2.build_v2(s, {}, {}, loader, TODAY)
        assert recs[0]["status_v2"] == v2.ST_NOT_INSTRUMENTED
        # same existing row, no override -> kept untouched
        again, st = v2.build_v2(s, {}, {(r["scan_date"], r["symbol"]): r for r in recs}, loader, TODAY)
        assert st["kept"] == 1 and again[0] == recs[0]
        # override appears -> the row is re-assessed
        p = tmp_path / "ov.json"
        self._write(p)
        monkeypatch.setattr(v2, "ENTRY_BAR_OVERRIDES_PATH", p)
        again, st = v2.build_v2(s, {}, {(r["scan_date"], r["symbol"]): r for r in recs}, loader, TODAY)
        assert st["new"] == 1 and again[0]["entry_bar_date_source"] == "run_timestamp"


class TestExitS3:
    """S3: close < stop triggers, exit at the next session's open (Decision #44 addendum 2)."""

    @staticmethod
    def sim(rows, model=v2.EXIT_S3, today=TODAY, deadline=date(2026, 12, 1)):
        h = hist("2026-11-11", rows)          # 11-11 Wed = entry session
        return v2.simulate(h, entry_close=1000.0, stop=950.0, scan_dt=date(2026, 11, 11),
                           deadline=deadline, today=today, enter_at_open=True, exit_model=model)

    def test_close_below_stop_exits_at_next_open(self):
        r = self.sim([(1000, 1000, 1000, 1000), (990, 990, 930, 940), (930, 935, 925, 932)])
        assert r["status"] == v2.ST_STOP and r["exit"] == 930.0
        assert r["r"] == pytest.approx((930 - 1000) / 50) and r["days"] == 1
        assert str(r["exit_ts"].date()) == "2026-11-13" and str(r["trigger_ts"].date()) == "2026-11-12"

    def test_intraday_break_that_closes_above_stop_does_not_trigger(self):
        rows = [(1000, 1000, 1000, 1000), (990, 990, 930, 980), (985, 990, 980, 985)]
        assert self.sim(rows, v2.EXIT_S2)["status"] == v2.ST_STOP     # low < stop
        s3 = self.sim(rows)                                            # close >= stop
        assert s3["status"] == v2.ST_LATERAL

    def test_gap_down_next_open_gives_worse_than_minus_one_r(self):
        r = self.sim([(1000, 1000, 1000, 1000), (960, 960, 930, 940), (900, 905, 890, 895)])
        assert r["exit"] == 900.0 and r["r"] < -1

    def test_trigger_on_last_session_of_window_exits_at_that_close(self):
        r = self.sim([(1000, 1000, 1000, 1000), (960, 960, 930, 940)], deadline=date(2026, 11, 12))
        assert r["status"] == v2.ST_STOP and r["exit"] == 940.0
        assert str(r["exit_ts"].date()) == "2026-11-12"

    def test_next_session_not_observed_yet_stays_pending(self):
        r = self.sim([(1000, 1000, 1000, 1000), (960, 960, 930, 940)], today=date(2026, 11, 12))
        assert r["status"] == v2.ST_PENDING and r["exit"] is None and r["r"] is None

    def test_targets_same_as_s2(self):
        rows = [(1000, 1000, 1000, 1000), (1000, 1100, 1000, 1090)]
        assert self.sim(rows)["exit"] == self.sim(rows, v2.EXIT_S2)["exit"] == 1090.0
        assert self.sim(rows)["status"] == v2.ST_T8

    def test_no_entry_gap_is_shared(self):
        assert self.sim([(940, 945, 930, 944), (930, 935, 925, 932)])["status"] == v2.ST_NO_ENTRY

    def test_s1_s2_unchanged_by_the_refactor(self):
        rows = [(1000, 1000, 1000, 1000), (990, 990, 930, 940)]
        assert self.sim(rows, v2.EXIT_S1)["exit"] == 940.0
        assert self.sim(rows, v2.EXIT_S2)["exit"] == 950.0


class TestAssessWithS3:
    """S3 is stored in every record (Decision #49); S2 fields keep their names."""

    S2_KEYS = ("status_v2", "days_to_outcome", "exit_s1_ars", "exit_s2_ars", "r_s1", "r_s2",
               "r_s2_open_risk")

    def test_record_carries_s3_and_net_r(self):
        r = run(base_rows((1000, 1000, 930, 940), (930, 935, 925, 932), flat(930)))
        assert r["status_s3"] == v2.ST_STOP and r["exit_s3_ars"] == 930.0
        assert r["exit_s3_date"] == "2026-11-12" and r["days_s3"] == 0
        assert r["r_s3"] == pytest.approx(-1.4)
        assert r["r_s3_net"] == pytest.approx(-1.4 - 0.0111 * 1000 / 50)
        assert r["status_v2"] == v2.ST_STOP and r["exit_s2_ars"] == 950.0   # S2 untouched
        assert all(k in r for k in self.S2_KEYS)

    def test_no_entry_and_errors_carry_the_state_and_no_numbers(self):
        for r in (run(base_rows((940, 945, 900, 920))),                                # no entry
                  run(base_rows((990, 995, 990, 992), (1500, 1510, 1490, 1500))),      # price jump
                  run(base_rows((990, 995, 480, 500), flat(500))),                     # ratio change
                  run(base_rows(flat(990)), signal=sig(invalidation_level_ars=1005.0)),
                  run(base_rows(flat(990)), signal=sig(data_date="2026-01-05"))):
            assert r["status_s3"] == r["status_v2"]
            assert r["status_s3"] in (v2.ST_NO_ENTRY, v2.ST_ERROR, v2.ST_NOT_INSTRUMENTED)
            assert all(r[f] is None for f in v2.S3_FIELDS if f != "status_s3")


class TestWindowLastDay:
    """scan_date 11-11 -> deadline 12-01 (Tue). Pre-open runs see bars up to the day before."""

    DEADLINE = date(2026, 12, 1)
    N = 14                                              # sessions 11-11 .. 11-30

    def _rows(self, last, deadline_bar=None):
        rows = base_rows(*[flat(990.0)] * (self.N - 1), last)
        return rows + ([deadline_bar] if deadline_bar else [])

    def _run(self, rows, today):
        h = hist("2026-11-09", rows)
        return h, v2.assess_v2(sig(), h, None, today)

    def test_preopen_run_on_the_deadline_day_does_not_resolve_s3(self):
        # close below the stop on 11-30; the 12-01 open (the S3 exit) is not observed yet
        h, r = self._run(self._rows((960, 960, 930, 940)), self.DEADLINE)
        assert str(h.index[-1].date()) == "2026-11-30"
        assert r["status_v2"] == v2.ST_STOP and r["status_s3"] == v2.ST_PENDING
        assert not v2.is_frozen(r)

    def test_next_run_exits_at_the_deadline_open(self):
        _, r = self._run(self._rows((960, 960, 930, 940), (925, 930, 920, 928)), date(2026, 12, 2))
        assert r["status_s3"] == v2.ST_STOP
        assert r["exit_s3_ars"] == 925.0 and r["exit_s3_date"] == "2026-12-01"
        assert v2.is_frozen(r)

    def test_trigger_on_the_deadline_bar_exits_at_its_close(self):
        # the session after the deadline is outside the window: never used
        rows = self._rows(flat(990.0), (960, 960, 930, 940)) + [(800, 800, 790, 795)]
        _, r = self._run(rows, date(2026, 12, 2))
        assert r["status_s3"] == v2.ST_STOP
        assert r["exit_s3_ars"] == 940.0 and r["exit_s3_date"] == "2026-12-01"

    def test_lateral_waits_for_the_deadline_bar(self):
        _, early = self._run(self._rows(flat(990.0)), self.DEADLINE)
        assert early["status_s3"] == v2.ST_PENDING and not v2.is_frozen(early)
        _, r = self._run(self._rows(flat(990.0), flat(1005.0)), date(2026, 12, 2))
        assert r["status_s3"] == v2.ST_LATERAL and r["exit_s3_ars"] == 1005.0


class TestFreezeS2AndS3:
    """A record is kept only when S2 AND S3 are resolved."""

    DAY1 = base_rows((1000, 1000, 930, 940))                          # close < stop on 11-11
    DAY2 = DAY1 + [(935, 940, 930, 938)]                              # S3 exits at 935 on 11-12
    WICK1 = base_rows((1000, 1000, 930, 980))                         # low < stop, close above
    KEY = ("2026-11-11", "T.BA")

    @staticmethod
    def build(rows, today, existing=None, **kw):
        loader = lambda _s: None if rows is None else hist("2026-11-09", rows)  # noqa: E731
        return v2.build_v2([sig()], {}, existing or {}, loader, today, **kw)

    def _stored(self, rows=None, today=date(2026, 11, 12)):
        recs, st = self.build(rows or self.DAY1, today)
        assert st["new"] == 1 and st["s3_pending"] == 1
        assert recs[0]["status_v2"] == v2.ST_STOP and recs[0]["status_s3"] == v2.ST_PENDING
        return {self.KEY: recs[0]}

    def test_s2_resolved_s3_pending_is_stored_but_not_kept(self):
        ex = self._stored()
        recs, st = self.build(self.DAY2, date(2026, 11, 13), ex)
        assert st["kept"] == 0 and st["updated"] == 1 and st["s3_pending"] == 0
        assert recs[0]["status_s3"] == v2.ST_STOP and recs[0]["exit_s3_ars"] == 935.0
        for f in TestAssessWithS3.S2_KEYS:
            assert recs[0][f] == ex[self.KEY][f], f

    def test_once_both_are_resolved_the_row_never_changes_again(self):
        recs, _ = self.build(self.DAY2, date(2026, 11, 13))
        assert v2.is_frozen(recs[0])
        other = base_rows((1000, 1000, 990, 1100))                    # the cache now says something else
        again, st = self.build(other, TODAY, {self.KEY: recs[0]})
        assert st["kept"] == 1 and again[0] is recs[0]

    def test_same_data_rerun_leaves_the_pending_row_untouched(self):
        ex = self._stored()
        recs, st = self.build(self.DAY1, date(2026, 11, 12), ex)
        assert recs[0] is ex[self.KEY]
        assert (st["kept"], st["updated"], st["s3_pending"]) == (0, 0, 1)

    def test_s3_can_stay_pending_for_many_sessions_and_end_in_target(self):
        ex = self._stored(self.WICK1)                                 # S2 stopped by the wick
        rows = self.WICK1 + [flat(985.0)] * 5
        recs, st = self.build(rows, date(2026, 11, 19), ex)
        assert recs[0]["status_s3"] == v2.ST_PENDING and st["kept"] == 0
        recs, _ = self.build(rows + [(1000, 1070, 1000, 1060)], date(2026, 11, 20),
                             {self.KEY: recs[0]})
        assert recs[0]["status_v2"] == v2.ST_STOP and recs[0]["status_s3"] == v2.ST_T5
        assert v2.is_frozen(recs[0])

    @pytest.mark.parametrize("rows", [None, base_rows()], ids=["no_history", "no_window_bars"])
    def test_transient_failure_never_drops_the_stored_row(self, rows, caplog):
        ex = self._stored()
        with caplog.at_level("WARNING"):
            recs, st = self.build(rows, date(2026, 11, 13), ex)
        assert recs == [ex[self.KEY]] and st["s3_pending"] == 1 and st["updated"] == 0
        assert any("S3 still pending" in r.getMessage() for r in caplog.records)

    def test_s2_change_while_s3_pending_is_warned(self, caplog):
        ex = {self.KEY: {**self._stored()[self.KEY], "days_to_outcome": 3}}
        with caplog.at_level("WARNING"):
            self.build(self.DAY2, date(2026, 11, 13), ex)
        assert any("S2 changed while S3 was pending" in r.getMessage() for r in caplog.records)

    def test_records_without_s3_fields_are_never_rewritten_by_the_live_run(self):
        recs, _ = self.build(self.DAY2, date(2026, 11, 13))
        legacy = {k: x for k, x in recs[0].items() if k not in v2.S3_FIELDS}
        again, st = self.build(self.DAY2, TODAY, {self.KEY: legacy})
        assert st["kept"] == 1 and again[0] is legacy

    def test_refresh_persists_the_completed_s3(self, tmp_path):
        sp, v1p, p = tmp_path / "signals.jsonl", tmp_path / "outcomes.jsonl", tmp_path / "outcomes_v2.jsonl"
        sp.write_text(json.dumps(sig()) + "\n"); v1p.write_text("")
        for rows, today in ((self.DAY1, date(2026, 11, 12)), (self.DAY2, date(2026, 11, 13))):
            v2.refresh_outcomes_v2(sp, v1p, p, load_history=lambda s: hist("2026-11-09", rows), today=today)
        assert v2.load_v2(p)[self.KEY]["status_s3"] == v2.ST_STOP
        before = p.read_bytes()
        v2.refresh_outcomes_v2(sp, v1p, p, load_history=lambda s: hist("2026-11-09", self.DAY2), today=TODAY)
        assert p.read_bytes() == before

    def test_completed_suppressed_row_keeps_its_counterfactual_marks(self):
        s = sig(tradeable=False)
        load = lambda rows: (lambda _s: hist("2026-11-09", rows))  # noqa: E731
        recs, _ = v2.build_v2([s], {}, {}, load(self.DAY1), date(2026, 11, 12), suppressed=True)
        recs, st = v2.build_v2([s], {}, {self.KEY: recs[0]}, load(self.DAY2), date(2026, 11, 13),
                               suppressed=True)
        assert st["updated"] == 1 and recs[0]["counterfactual"] is True
        assert recs[0]["signal_status"] == "suppressed" and recs[0]["status_s3"] == v2.ST_STOP


class TestBackfillS3:
    """scripts/backfill_outcomes_v2_s3.py: verify S2, fill S3, never touch anything else."""

    ROWS = base_rows((1000, 1000, 930, 980), flat(985.0), (960, 960, 930, 940), (935, 940, 930, 938),
                     (700, 720, 690, 700))                             # after the S3 exit: must not matter

    @pytest.fixture
    def env(self, tmp_path, monkeypatch):
        from scripts import backfill_outcomes_v2_s3 as bf

        p = tmp_path / "outcomes_v2.jsonl"
        sp, v1p = tmp_path / "signals.jsonl", tmp_path / "outcomes.jsonl"
        gap = sig(symbol="G.BA")
        sp.write_text("".join(json.dumps(s) + "\n" for s in (sig(), gap))); v1p.write_text("")
        hists = {"T.BA": hist("2026-11-09", self.ROWS),
                 "G.BA": hist("2026-11-09", base_rows((940, 945, 900, 920), flat(930)))}
        recs, _ = v2.build_v2([sig(), gap], {}, {}, hists.get, date(2026, 11, 27))
        legacy = [{k: x for k, x in r.items() if k not in v2.S3_FIELDS} for r in recs]
        v2.save_v2(legacy, p)
        monkeypatch.setattr(v2, "OUTCOMES_V2_PATH", p)
        monkeypatch.setattr(v2, "cache_history_loader", hists.get)
        monkeypatch.setattr(bf, "SIGNALS_PATH", sp)
        monkeypatch.setattr(bf, "OUTCOMES_V1_PATH", v1p)
        return bf, p, legacy, hists

    def test_fills_s3_and_changes_nothing_else(self, env):
        bf, p, legacy, _ = env
        assert bf.main([]) == 0
        out = list(v2.load_v2(p).values())
        assert [{k: x for k, x in r.items() if k not in v2.S3_FIELDS} for r in out] == legacy
        t, g = out
        assert t["status_s3"] == v2.ST_STOP and t["exit_s3_ars"] == 935.0 and t["exit_s3_date"] == "2026-11-16"
        assert t["r_s3"] == pytest.approx(-1.3) and t["r_s3_net"] == pytest.approx(-1.3 - 0.222)
        assert g["status_s3"] == v2.ST_NO_ENTRY and g["r_s3"] is None and g["r_s3_net"] is None

    def test_is_idempotent(self, env):
        bf, p, _, _ = env
        assert bf.main([]) == 0
        first = p.read_bytes()
        mtime = p.stat().st_mtime_ns
        assert bf.main([]) == 0
        assert p.read_bytes() == first and p.stat().st_mtime_ns == mtime     # not even rewritten

    def test_dry_run_writes_nothing(self, env):
        bf, p, _, _ = env
        before = p.read_bytes()
        assert bf.main(["--dry-run"]) == 0 and p.read_bytes() == before

    def test_one_s2_mismatch_aborts_the_whole_write(self, env, capsys):
        bf, p, legacy, _ = env
        legacy[0]["r_s2"] = 0.1234
        v2.save_v2(legacy, p)
        before = p.read_bytes()
        assert bf.main([]) == 1 and p.read_bytes() == before
        assert "S2 differs" in capsys.readouterr().out

    def test_missing_signal_or_history_aborts(self, env):
        bf, p, _, hists = env
        before = p.read_bytes()
        hists["T.BA"] = None
        assert bf.main([]) == 1 and p.read_bytes() == before

    def test_s3_that_depends_on_later_bars_aborts(self, env, monkeypatch):
        bf, p, _, _ = env
        before, real = p.read_bytes(), v2.assess_v2

        def peeking(s, h, *a, **k):                                   # uses the last bar available
            r = real(s, h, *a, **k)
            if r["r_s3"] is not None:
                r["r_s3"] = float(h["close"].iloc[-1])
            return r
        monkeypatch.setattr(v2, "assess_v2", peeking)
        assert bf.main([]) == 1 and p.read_bytes() == before
