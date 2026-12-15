"""Criterion 6 of the reversal scanner: fundamentals not deteriorating.

Regression: `_fundamentals_ok` imported a function that does not exist
(`score_fundamental_quality`) and a bare `except` swallowed the ImportError, so
the gate returned True for every ticker and never discarded anything.
"""

from __future__ import annotations

import logging
from datetime import date
from unittest.mock import MagicMock, patch

from analysis.accumulation.accumulation_scanner import _fundamentals_ok as _acc_fundamentals_ok
from analysis.reversal.reversal_scanner import _fundamentals_ok
from data.models import AssetType, FundamentalsSnapshot


def _bundle(fundamentals, symbol="XYZ.BA", asset_type=AssetType.CEDEAR):
    b = MagicMock()
    b.fundamentals = fundamentals
    b.metadata.symbol_ars = symbol
    b.metadata.asset_type = asset_type
    return b


def _snap(revenue, eps, fcf):
    return FundamentalsSnapshot(
        symbol_underlying="XYZ", as_of=date(2026, 12, 15),
        eps_quarterly=eps, revenue_quarterly=revenue, free_cash_flow=fcf,
    )


DECLINING_REVENUE = [1000.0, 950.0, 900.0, 840.0, 780.0, 720.0, 660.0, 600.0]
FALLING_EPS = [2.0, 1.7, 1.4, 1.1, 0.8, 0.5, 0.2, -0.1]
GROWING_REVENUE = [600.0, 660.0, 720.0, 780.0, 840.0, 900.0, 950.0, 1000.0]
GROWING_EPS = [0.5, 0.6, 0.7, 0.8, 0.9, 1.0, 1.1, 1.2]


class TestFundamentalsGate:
    def test_deteriorating_fundamentals_are_rejected(self):
        assert _fundamentals_ok(_bundle(_snap(DECLINING_REVENUE, FALLING_EPS, -50.0))) is False

    def test_confirmed_fundamentals_pass(self):
        assert _fundamentals_ok(_bundle(_snap(GROWING_REVENUE, GROWING_EPS, 100.0))) is True

    def test_missing_fundamentals_pass(self):
        assert _fundamentals_ok(_bundle(None)) is True

    def test_scoring_failure_fails_open_but_warns(self, caplog):
        with patch(
            "analysis.filter2_deep_dive.fundamental_quality.compute_fundamental_quality",
            side_effect=RuntimeError("boom"),
        ):
            with caplog.at_level(logging.WARNING, logger="analysis.reversal.reversal_scanner"):
                ok = _fundamentals_ok(_bundle(_snap(GROWING_REVENUE, GROWING_EPS, 100.0)))
        assert ok is True
        assert any("criterion 6 skipped" in r.getMessage() for r in caplog.records)


class TestAccumulationFundamentalsGate:
    """Same wrong-import regression existed in the accumulation scanner."""

    def test_deteriorating_fundamentals_are_rejected(self):
        assert _acc_fundamentals_ok(_bundle(_snap(DECLINING_REVENUE, FALLING_EPS, -50.0))) is False

    def test_confirmed_fundamentals_pass(self):
        assert _acc_fundamentals_ok(_bundle(_snap(GROWING_REVENUE, GROWING_EPS, 100.0))) is True

    def test_missing_fundamentals_pass(self):
        assert _acc_fundamentals_ok(_bundle(None)) is True

    def test_scoring_failure_fails_open_but_warns(self, caplog):
        with patch(
            "analysis.filter2_deep_dive.fundamental_quality.compute_fundamental_quality",
            side_effect=RuntimeError("boom"),
        ):
            with caplog.at_level(logging.WARNING, logger="analysis.accumulation.accumulation_scanner"):
                ok = _acc_fundamentals_ok(_bundle(_snap(GROWING_REVENUE, GROWING_EPS, 100.0)))
        assert ok is True
        assert any("gate skipped" in r.getMessage() for r in caplog.records)
