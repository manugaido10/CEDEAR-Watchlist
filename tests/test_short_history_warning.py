"""Short-history warning in the reversal report — informational only, never gates or scores."""

from __future__ import annotations

from datetime import date
from unittest.mock import patch

import pytest

from analysis.reversal.reversal_scanner import SHORT_HISTORY_BARS, scan_reversals
from data.earnings import EarningsCheckResult, EarningsCheckStatus
from data.models import FetchStatus
from output.reversal_report import _build_markdown
from tests.test_stale_bundle_gate import _bundle, _metrics

REF = date(2026, 12, 14)


def _scan(n_bars: int):
    b = _bundle("SHW.BA", FetchStatus.OK, REF, n_bars=n_bars)
    clear = EarningsCheckResult(EarningsCheckStatus.VERIFIED_CLEAR)
    with patch("analysis.reversal.reversal_scanner._compute_metrics", side_effect=_metrics), \
         patch("analysis.reversal.reversal_scanner.check_earnings_warning", return_value=clear):
        return scan_reversals([b], scan_date="2026-12-15", record=False, positions=[],
                              outcomes=[], data_date="2026-12-14")


class TestShortHistoryWarning:
    def test_recent_listing_gets_the_warning_with_its_bar_count(self):
        (opp,) = _scan(66)
        warn = [w for w in opp.warnings if "Historial corto" in w]
        assert len(warn) == 1 and "66 barras" in warn[0] and "sin MA200" in warn[0]

    @pytest.mark.parametrize("n_bars,expected", [(SHORT_HISTORY_BARS - 1, True), (SHORT_HISTORY_BARS, False), (486, False)])
    def test_boundary(self, n_bars, expected):
        (opp,) = _scan(n_bars)
        assert any("Historial corto" in w for w in opp.warnings) is expected

    def test_warning_does_not_change_score_or_tradeability(self):
        (short,), (long_,) = _scan(66), _scan(486)
        assert (short.score, short.tradeable, short.suppression_reason) == (
            long_.score, long_.tradeable, long_.suppression_reason)

    def test_report_lists_it_under_advertencias(self):
        (opp,) = _scan(66)
        md = _build_markdown([opp], "2026-12-15")
        assert "### Advertencias" in md and "Historial corto: 66 barras" in md

    def test_long_history_report_has_no_such_line(self):
        (opp,) = _scan(486)
        assert "Historial corto" not in _build_markdown([opp], "2026-12-15")
