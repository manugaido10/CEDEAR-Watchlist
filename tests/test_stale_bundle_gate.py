"""Tests for the stale-bundle gate (Decision #57) — offline.

Case that motivated it (2026-12-15): yfinance failed, the fetcher fell back to the cache
(FetchStatus.STALE) and the scanner published ADI.BA at the 2026-12-09 close while the
run's data_date was 2026-12-14. Also covers tickers in yfinance_exclusions, which are
STALE by design and were being scanned on weeks-old bars.
"""

from __future__ import annotations

from datetime import date
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
import pytest

from analysis.reversal.run_integrity import stale_bundles_behind
from analysis.reversal.reversal_scanner import _BundleMetrics, scan_reversals
from data.earnings import EarningsCheckResult, EarningsCheckStatus
from data.models import AssetType, FetchStatus

REF = date(2026, 12, 14)


def _bundle(symbol: str, status: FetchStatus, last_bar: date, n_bars: int = 220, has_prices: bool = True):
    idx = pd.bdate_range(end=pd.Timestamp(last_bar), periods=n_bars)
    closes = [100.0] * n_bars
    df = pd.DataFrame(
        {"open": closes, "high": closes, "low": closes, "close": closes, "volume": [1_000_000.0] * n_bars},
        index=idx,
    )
    b = MagicMock()
    b.metadata.symbol_ars = symbol
    b.metadata.name = symbol
    b.metadata.asset_type = AssetType.CEDEAR
    b.metadata.symbol_underlying = None
    b.status = status
    b.ccl_series = None
    b.mep_series = None
    b.fundamentals = None
    if has_prices:
        b.prices_ars.data = df
    else:
        b.prices_ars = None
    return b


def _metrics(bundle, *args, **kwargs):
    df = bundle.prices_ars.data
    closes = df["close"].to_numpy()
    return _BundleMetrics(
        symbol=bundle.metadata.symbol_ars, name=bundle.metadata.symbol_ars, asset_type="cedear",
        close=closes, df=df, entry_price_ars=100.0, weekly_trend="neutral", weekly_strength=12.0,
        rsi=35.0, rsi_series=np.full(len(closes), 35.0), vol_ratio=0.5,
        support_result=(99.0, "MA50", 0.01), catalysts=["RSI bullish divergence"],
        fundamentals_ok=True, adv_ars=100_000_000.0,
    )


# ── Pure function ─────────────────────────────────────────────────────────────

class TestStaleBundlesBehind:
    def test_stale_with_old_bar_is_flagged(self):
        b = _bundle("ADI.BA", FetchStatus.STALE, date(2026, 12, 9))
        assert stale_bundles_behind([b], REF) == [("ADI.BA", date(2026, 12, 9))]

    @pytest.mark.parametrize("last_bar", [date(2026, 12, 14), date(2026, 12, 15)])
    def test_stale_at_or_after_reference_is_kept(self, last_bar):
        assert stale_bundles_behind([_bundle("X.BA", FetchStatus.STALE, last_bar)], REF) == []

    @pytest.mark.parametrize("status", [FetchStatus.OK, FetchStatus.PARTIAL])
    def test_live_fetched_bundles_are_never_judged_here(self, status):
        """OK/PARTIAL were already validated against the expected day in the fetcher (#30)."""
        assert stale_bundles_behind([_bundle("X.BA", status, date(2026, 12, 1))], REF) == []

    def test_no_reference_day_is_fail_open(self):
        assert stale_bundles_behind([_bundle("X.BA", FetchStatus.STALE, date(2026, 11, 5))], None) == []

    def test_bundle_without_prices_is_ignored(self):
        assert stale_bundles_behind([_bundle("X.BA", FetchStatus.STALE, REF, has_prices=False)], REF) == []

    def test_excluded_ticker_cached_for_weeks_is_flagged(self):
        """ROKU.BA / ORAN.BA: excluded from live fetch (#38), served from a weeks-old cache."""
        roku = _bundle("ROKU.BA", FetchStatus.STALE, date(2026, 11, 5))
        assert stale_bundles_behind([roku], REF) == [("ROKU.BA", date(2026, 11, 5))]


# ── Through scan_reversals ────────────────────────────────────────────────────

def _scan(bundles, *, record=False, data_date="2026-12-14"):
    clear = EarningsCheckResult(EarningsCheckStatus.VERIFIED_CLEAR)
    with patch("analysis.reversal.reversal_scanner._compute_metrics", side_effect=_metrics), \
         patch("analysis.reversal.reversal_scanner.check_earnings_warning", return_value=clear):
        return scan_reversals(
            bundles, scan_date="2026-12-15", record=record, cache=None,
            positions=[], outcomes=[], data_date=data_date,
        )


class TestScanOmitsStale:
    def test_stale_old_bundle_is_not_a_signal_but_a_fresh_one_is(self):
        stale = _bundle("ADI.BA", FetchStatus.STALE, date(2026, 12, 9))
        fresh = _bundle("ROST.BA", FetchStatus.OK, REF)
        assert [o.symbol for o in _scan([stale, fresh])] == ["ROST.BA"]

    def test_the_same_stale_bundle_dated_at_the_reference_still_counts(self):
        stale_but_current = _bundle("ADI.BA", FetchStatus.STALE, REF)
        assert [o.symbol for o in _scan([stale_but_current])] == ["ADI.BA"]

    def test_omission_is_logged_with_symbol_and_last_bar(self, caplog):
        import logging
        with caplog.at_level(logging.WARNING, logger="analysis.reversal.reversal_scanner"):
            _scan([_bundle("ADI.BA", FetchStatus.STALE, date(2026, 12, 9)), _bundle("ROST.BA", FetchStatus.OK, REF)])
        msg = next(r.getMessage() for r in caplog.records if "#57" in r.getMessage())
        assert "ADI.BA (2026-12-09)" in msg and "1 bundle(s)" in msg

    def test_reference_falls_back_to_the_mode_of_the_fresh_bundles(self):
        """Called without data_date (e.g. dry-run direct call): the OK/PARTIAL mode is the reference."""
        stale = _bundle("ADI.BA", FetchStatus.STALE, date(2026, 12, 9))
        fresh = [_bundle("ROST.BA", FetchStatus.OK, REF), _bundle("FDX.BA", FetchStatus.OK, REF)]
        assert sorted(o.symbol for o in _scan([stale] + fresh, data_date=None)) == ["FDX.BA", "ROST.BA"]

    def test_no_fresh_bundle_and_no_data_date_is_fail_open(self):
        only_stale = _bundle("ADI.BA", FetchStatus.STALE, date(2026, 12, 9))
        assert [o.symbol for o in _scan([only_stale], data_date=None)] == ["ADI.BA"]

    def test_near_miss_collection_never_sees_the_stale_bundle(self, monkeypatch):
        seen = {}

        def fake_collect(bundles, scan_date, phantom_days=frozenset()):
            seen["symbols"] = [b.metadata.symbol_ars for b in bundles]
            return []

        monkeypatch.setattr("analysis.reversal.near_miss_tracker.collect_near_misses", fake_collect)
        stale = _bundle("AIG.BA", FetchStatus.STALE, date(2026, 12, 9))
        fresh = _bundle("ROST.BA", FetchStatus.OK, REF)
        _scan([stale, fresh], record=True)
        assert seen["symbols"] == ["ROST.BA"]
