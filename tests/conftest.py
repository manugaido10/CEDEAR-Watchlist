"""Suite-wide guard: no test may reach the network through the ex-dividend check.

``analysis.reversal.reversal_scanner.check_ex_dividend`` calls yfinance. Tests
that exercise it on purpose (tests/test_dividends.py) inject a fetcher or patch
it themselves; everything else gets an empty, offline result.
"""
from __future__ import annotations

import pytest

from data.dividends import ExDividendResult


@pytest.fixture(autouse=True)
def _offline_ex_dividend(monkeypatch):
    monkeypatch.setattr(
        "analysis.reversal.reversal_scanner.check_ex_dividend",
        lambda symbol_underlying, *a, **k: ExDividendResult(),
    )


@pytest.fixture(autouse=True)
def _offline_fundamental_dossier(monkeypatch):
    """The dossier fetches from yfinance (Decision #56). Tests that exercise the
    fetch patch it themselves; everything else gets 'no data' offline."""
    monkeypatch.setattr(
        "analysis.reversal.fundamental_dossier._fetch_raw", lambda symbol: None,
    )


@pytest.fixture(autouse=True)
def _offline_qualitative_dossier(monkeypatch):
    """The qualitative dossier calls the Anthropic API (Decision #58). Tests that exercise
    it patch ``_call_model`` themselves; everything else gets 'API failed' offline."""
    monkeypatch.setattr(
        "analysis.reversal.qualitative_dossier._call_model", lambda prompt: None,
    )


# ── Tracking-data isolation ──────────────────────────────────────────────────
# The tracking modules default to relative paths under data/reversal_tracking/.
# Without redirection, any test that calls them without its own sandbox writes
# into the real corpus. Every path is pointed at tmp_path, and a session-level
# guard fails the run if the real directory changes anyway.

import hashlib
from pathlib import Path

_REAL_TRACKING_DIR = Path(__file__).resolve().parent.parent / "data" / "reversal_tracking"
_REAL_POSITIONS_LOG = Path(__file__).resolve().parent.parent / "data" / "positions_log.json"

# (module, attribute, file name)
_TRACKING_PATHS = [
    ("analysis.reversal.outcome_tracker", "OUTCOMES_PATH", "outcomes.jsonl"),
    ("analysis.reversal.outcome_tracker", "OUTCOMES_SUPPRESSED_PATH", "outcomes_suppressed.jsonl"),
    ("analysis.reversal.outcomes_v2", "OUTCOMES_V2_PATH", "outcomes_v2.jsonl"),
    ("analysis.reversal.outcomes_v2", "OUTCOMES_V2_SUPPRESSED_PATH", "outcomes_v2_suppressed.jsonl"),
    ("analysis.reversal.signal_registry", "SIGNALS_PATH", "signals.jsonl"),
    ("analysis.reversal.near_miss_tracker", "NEAR_MISSES_PATH", "near_misses.jsonl"),
    ("analysis.reversal.near_miss_outcomes", "NEAR_MISS_OUTCOMES_PATH", "near_miss_outcomes.jsonl"),
    ("analysis.reversal.regime_snapshot", "REGIME_SNAPSHOTS_PATH", "regime_snapshots.jsonl"),
]


def _fingerprint(root: Path) -> dict[str, str]:
    if not root.exists():
        return {}
    return {
        str(p.relative_to(root)): hashlib.md5(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob("*")) if p.is_file()
    }


@pytest.fixture(autouse=True)
def _isolate_tracking_paths(request, monkeypatch, tmp_path):
    """Redirect every reversal-tracking file to tmp_path (restored per test).

    Read-only tests that must see the real corpus (e.g. SQL-vs-Python parity in
    test_query.py) opt out with ``pytestmark = pytest.mark.real_tracking_readonly``;
    the session guard still fails the run if they write.
    """
    import importlib

    if request.node.get_closest_marker("real_tracking_readonly"):
        return

    base = tmp_path / "_tracking_default"
    for mod_name, attr, fname in _TRACKING_PATHS:
        mod = importlib.import_module(mod_name)
        monkeypatch.setattr(mod, attr, base / fname)


def _file_md5(path: Path):
    return hashlib.md5(path.read_bytes()).hexdigest() if path.exists() else None


@pytest.fixture(autouse=True)
def _isolate_positions_log(request, monkeypatch, tmp_path):
    """Redirect data/positions_log.json to tmp_path (restored per test).

    ``data.positions_log`` binds ``DEFAULT_PATH`` as a default ARGUMENT (evaluated at
    import time), so patching the module attribute alone changes nothing: any test that
    reaches ``open_position``/``close_position``/``load_positions`` without an explicit
    ``path`` (e.g. through ``signal_registry.record_signals``) wrote the real file.
    The defaults of every function in the module that equal ``DEFAULT_PATH`` are
    replaced too. Same opt-out as the tracking files; the session guard still fails the
    run if the real file changes.
    """
    import inspect

    from data import positions_log as pl

    if request.node.get_closest_marker("real_tracking_readonly"):
        return

    original = pl.DEFAULT_PATH
    redirected = tmp_path / "_positions_default" / "positions_log.json"
    monkeypatch.setattr(pl, "DEFAULT_PATH", redirected)
    for fn in vars(pl).values():
        if not inspect.isfunction(fn) or fn.__module__ != pl.__name__ or not fn.__defaults__:
            continue
        new_defaults = tuple(redirected if d == original else d for d in fn.__defaults__)
        if new_defaults != fn.__defaults__:
            monkeypatch.setattr(fn, "__defaults__", new_defaults)


@pytest.fixture(autouse=True, scope="session")
def _guard_real_tracking_dir():
    """Fail the session if any test modified data/reversal_tracking/ or data/positions_log.json."""
    before = _fingerprint(_REAL_TRACKING_DIR)
    positions_before = _file_md5(_REAL_POSITIONS_LOG)
    yield
    after = _fingerprint(_REAL_TRACKING_DIR)
    problems = []
    if before != after:
        changed = sorted(k for k in before.keys() | after.keys() if before.get(k) != after.get(k))
        problems.append("the real data/reversal_tracking/: " + ", ".join(changed))
    if positions_before != _file_md5(_REAL_POSITIONS_LOG):
        problems.append("the real data/positions_log.json")
    if problems:
        pytest.fail("Test suite modified " + "; ".join(problems), pytrace=False)


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "real_tracking_readonly: reads the real data/reversal_tracking/ (never writes)",
    )
