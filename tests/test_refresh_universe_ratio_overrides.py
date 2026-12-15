"""Tests for the CEDEAR ratio overrides in scripts/refresh_universe.py (DECISIONS #55).

Synthetic records and temp YAML files only — no PDF, no network.
Coverage:
  - override applied while the PDF still publishes `pdf_ratio`
  - override NOT applied when BYMA changed the ratio to something unexpected
  - override NOT applied (and flagged) when BYMA already publishes the new ratio
  - code absent from the universe → warning, nothing breaks
  - malformed YAML entries fail loudly (SystemExit), never skipped silently
  - the committed YAML parses, and HWM is in the committed snapshot as 52:1
"""
from __future__ import annotations

import importlib.util
import json
import logging
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location(
    "refresh_universe_under_test", _REPO / "scripts" / "refresh_universe.py"
)
ru = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ru)


def _rec(code: str, ratio: str) -> dict:
    num, den = ratio.split(":")
    return {
        "symbol_ars": f"{code}.BA",
        "cedear_ratio_str": ratio,
        "cedears_per_underlying": float(num) / float(den),
        "raw_ratio_from_pdf": ratio,
    }


_OV = {"HWM": {"ratio": "52:1", "pdf_ratio": "1:1"}}


def test_applies_while_pdf_still_publishes_old_ratio():
    recs = [_rec("HWM", "1:1"), _rec("AAPL", "20:1")]
    assert ru._apply_ratio_overrides(recs, _OV) == 1
    hwm = recs[0]
    assert hwm["cedear_ratio_str"] == "52:1"
    assert hwm["cedears_per_underlying"] == 52.0
    assert hwm["ratio_source"] == "override"
    assert hwm["raw_ratio_from_pdf"] == "1:1"  # PDF value stays auditable
    assert "ratio_source" not in recs[1]
    assert recs[1]["cedear_ratio_str"] == "20:1"


def test_not_applied_when_bymas_ratio_is_unexpected(caplog):
    recs = [_rec("HWM", "10:1")]
    with caplog.at_level(logging.WARNING):
        assert ru._apply_ratio_overrides(recs, _OV) == 0
    assert recs[0]["cedear_ratio_str"] == "10:1"
    assert "ratio_source" not in recs[0]
    assert "NOT applied" in caplog.text


def test_not_applied_and_flagged_when_pdf_caught_up(caplog):
    recs = [_rec("HWM", "52:1")]
    with caplog.at_level(logging.WARNING):
        assert ru._apply_ratio_overrides(recs, _OV) == 0
    assert "remove the override" in caplog.text
    assert "ratio_source" not in recs[0]


def test_code_not_in_universe_warns(caplog):
    with caplog.at_level(logging.WARNING):
        assert ru._apply_ratio_overrides([_rec("AAPL", "20:1")], _OV) == 0
    assert "not in universe" in caplog.text


def test_fractional_ratio_parses():
    assert ru._parse_ratio("1:3") == ("1:3", pytest.approx(1 / 3))


@pytest.mark.parametrize("bad", ["52", "0:1", "1:0", "a:b", "", None, "52:1:1", "-3:1"])
def test_parse_ratio_rejects_invalid(bad):
    with pytest.raises(ValueError):
        ru._parse_ratio(bad)


def _write(tmp_path: Path, body: str) -> Path:
    p = tmp_path / "ov.yaml"
    p.write_text(body, encoding="utf-8")
    return p


def test_load_normalizes_codes(tmp_path):
    p = _write(tmp_path, 'overrides:\n  hwm:\n    ratio: "52:1"\n    pdf_ratio: "1:1"\n')
    assert ru._load_ratio_overrides(p) == {"HWM": {"ratio": "52:1", "pdf_ratio": "1:1"}}


@pytest.mark.parametrize(
    "body",
    [
        'overrides:\n  HWM:\n    ratio: "52:1"\n',  # missing pdf_ratio
        'overrides:\n  HWM:\n    ratio: "oops"\n    pdf_ratio: "1:1"\n',
        "overrides:\n  HWM: 52\n",  # not a mapping
    ],
)
def test_load_fails_loudly_on_malformed_entry(tmp_path, body):
    with pytest.raises(SystemExit):
        ru._load_ratio_overrides(_write(tmp_path, body))


def test_load_missing_file_returns_empty(tmp_path):
    assert ru._load_ratio_overrides(tmp_path / "nope.yaml") == {}


def test_committed_yaml_is_valid_and_hwm_in_snapshot():
    ov = ru._load_ratio_overrides(ru._DEFAULT_RATIO_OVERRIDES_YAML)
    assert ov["HWM"]["ratio"] == "52:1"
    snap = json.loads((_REPO / "data" / "universe_snapshot.json").read_text())
    hwm = next(t for t in snap["tickers"] if t["symbol_ars"] == "HWM.BA")
    assert hwm["cedear_ratio_str"] == "52:1"
    assert hwm["cedears_per_underlying"] == 52.0
