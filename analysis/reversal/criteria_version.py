"""Version of the reversal scanner's selection criteria (DECISIONS #65).

A criteria version identifies the rules that decide WHAT gets published and
whether it is tradeable: gates, thresholds, score, publication cap, suppression
and veto rules. It is bumped ONLY when one of those changes. Measurement fixes
(how a field is computed or recorded), new instrumentation fields and report
changes do NOT bump it.

Every new record in signals.jsonl and near_misses.jsonl carries
`criteria_version` = CRITERIA_VERSION. Historical records (written before #65)
do not have the field; readers derive it from the scan_date with
`criteria_version_of(record)`, using CRITERIA_HISTORY. The tracking files are
append-only and are never rewritten for this.

Near-miss membership depends only on the scan gates (RSI, support, catalyst,
volume, weekly trend): the ex-dividend gate (#41), the dossier veto (#56) and
criterion 6 (#59) do not change which tickers are near-misses. Near-misses carry
the same scanner version anyway: it says which rules were in force, not that
each of them could have affected the record.

Tripwire: CRITERIA_FINGERPRINT pins a hash of the named selection constants
(see `selection_constants`). A test fails when any of them changes. The fix is
either to bump CRITERIA_VERSION (new CRITERIA_HISTORY entry, new fingerprint,
DECISIONS entry) or, if the change does not affect selection, to re-pin the
fingerprint and say why in the commit. The tripwire does NOT cover logic
changes or constants written inline (e.g. score weights, the publication
cap `opportunities[:5]` in scan_reversals): those rely on the
PRECOMMIT_CHECKLIST item.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any, Dict, Mapping, Optional, Tuple


@dataclass(frozen=True)
class CriteriaVersion:
    version: str
    first_scan_date: str          # inclusive; the version applies from this scan_date on
    decisions: Tuple[int, ...]    # DECISIONS entries that define the change
    summary: str


# Ordered by first_scan_date. The boundary is the first run AFTER the commit
# that changed the criteria (commit time vs. the tracking auto-commit time).
CRITERIA_HISTORY: Tuple[CriteriaVersion, ...] = (
    CriteriaVersion(
        "rev-0", "0000-01-01", (),
        "before the clean corpus (scan_date < 2026-09-11); several changes, not split",
    ),
    CriteriaVersion(
        "rev-1", "2026-09-11", (27, 30),
        "clean-corpus baseline (cache fix); no ex-dividend gate, criterion 6 inert",
    ),
    CriteriaVersion(
        "rev-2", "2026-11-27", (40, 41),
        "ex-dividend gate: 'no operable: ex-dividendo' (commit 2b98842, 11-25 13:37, "
        "after the 11-25 run)",
    ),
    CriteriaVersion(
        "rev-3", "2026-12-15", (56,),
        "fundamental dossier veto by hard red flags (2329f58, 10:10; the 12-15 re-run "
        "at 10:25 used it); criterion 6 still inert",
    ),
    CriteriaVersion(
        "rev-4", "2026-12-16", (57, 59),
        "criterion 6 'fundamentals not deteriorating' active (5bd6325, 12-15 11:49); "
        "STALE-bundle gate (#57, a data-integrity fix, inside the same boundary)",
    ),
)

CRITERIA_VERSION: str = CRITERIA_HISTORY[-1].version

# sha256 (first 16 hex) of selection_constants() for CRITERIA_VERSION.
CRITERIA_FINGERPRINT: str = "d479c1a89d17ea1b"


def criteria_version_for(scan_date: str) -> str:
    """Version in force on a scan_date (ISO 'YYYY-MM-DD'), from CRITERIA_HISTORY."""
    found = CRITERIA_HISTORY[0].version
    for v in CRITERIA_HISTORY:
        if scan_date >= v.first_scan_date:
            found = v.version
        else:
            break
    return found


def criteria_version_of(record: Mapping[str, Any]) -> str:
    """The stored `criteria_version` of a record, or the one derived from its scan_date."""
    stored: Optional[str] = record.get("criteria_version")
    return stored if stored else criteria_version_for(record["scan_date"])


def selection_constants() -> Dict[str, Any]:
    """Named constants that decide what is published / tradeable. Imported lazily
    (the scanner imports the registry, which imports this module)."""
    from analysis.reversal import dossier_thresholds as dt
    from analysis.reversal import liquidity, reversal_scanner as rs, suppression

    return {
        "scanner": {k: getattr(rs, k) for k in (
            "MIN_BARS", "RSI_PERIOD", "RSI_LOW", "RSI_HIGH", "VOL_RATIO_THRESHOLD",
            "SUPPORT_PROXIMITY_MAX", "SWING_LOW_LOOKBACK", "DIVERGENCE_LOOKBACK",
            "MA200_PROXIMITY", "INVALIDATION_BUFFER", "WEEKLY_STRENGTH_NEUTRAL_MIN",
            "WEEKLY_MA50_SLOPE_LOOKBACK",
        )},
        "liquidity": {k: getattr(liquidity, k) for k in (
            "TRAILING_TRADING_DAYS", "POSITION_PCT_MID", "ADV_MIN_ARS",
        )},
        "suppression": {k: getattr(suppression, k) for k in (
            "COOLDOWN_WINDOW_BUSINESS_DAYS", "SCALE_IN_TOLERANCE_PCT",
        )},
        # Only the thresholds that feed the hard red flags (the veto). The verdict
        # thresholds are informative and do not change publication.
        "dossier_veto": {k: getattr(dt, k) for k in (
            "SURPRISE_HARD_MISS_PCT", "REACTION_NEGATIVE_PCT", "HARD_FLAG_REPORT_MAX_AGE_DAYS",
            "HARD_FLAG_COVERAGE", "HARD_FLAG_ND_EBITDA",
        )},
    }


def criteria_fingerprint() -> str:
    blob = json.dumps(selection_constants(), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]
