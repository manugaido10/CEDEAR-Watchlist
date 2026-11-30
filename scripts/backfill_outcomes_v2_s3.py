"""One-shot backfill: add the S3 fields to existing outcomes_v2.jsonl records (Decision #49).

Order, all in memory before anything is written:
  1. Re-assess EVERY record and compare its S1/S2 result with the stored one (as of the
     record's own assessed_at). Any difference aborts without writing.
  2. Compute S3 with the live logic (assess_v2, the same the report uses), then again
     with only the bars up to the event date (the S3 exit bar). Both must agree: the
     stored value comes from the truncated run, so it cannot see later bars. Any
     difference aborts without writing.
  3. Append S3_FIELDS to each record. No existing field changes: every line must equal
     the original one once the new fields are removed.

Idempotent: a record that already carries ``status_s3`` is left byte for byte (a
pending S3 is completed by the live run, not here). Prices come from the local cache
(no network). Writes only outcomes_v2.jsonl, atomically.

Usage:
    python -m scripts.backfill_outcomes_v2_s3 [--dry-run]
"""

from __future__ import annotations

import argparse
import json
import os
from collections import Counter
from datetime import date
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

import pandas as pd

from analysis.reversal import outcomes_v2 as v2

SIGNALS_PATH = Path("data/reversal_tracking/signals.jsonl")
OUTCOMES_V1_PATH = Path("data/reversal_tracking/outcomes.jsonl")

# The S1/S2 result and everything it is computed from.
S2_FIELDS = ("status_v2", "data_error_reason", "entry_price_close_ars", "stop_ars", "risk_orig_ars",
             "entry_open_ars", "entry_session_date", "entered", "days_to_outcome",
             "exit_s1_ars", "exit_s2_ars", "r_s1", "r_s2", "r_s2_open_risk", "basis_factor",
             "basis_adjusted", "max_bar_jump", "data_flags")


class BackfillAborted(Exception):
    """A verification failed: nothing was written."""


def _load_jsonl(path: Path) -> List[Dict]:
    return [json.loads(l) for l in Path(path).read_text(encoding="utf-8").splitlines() if l.strip()]


def backfill_records(
    records: List[Dict],
    signals: Dict[Tuple[str, str], Dict],
    v1: Dict[Tuple[str, str], Dict],
    load_history: Callable[[str], Optional[pd.DataFrame]],
    today: date,
) -> Tuple[List[Dict], Dict[str, int]]:
    """(records with S3, counters). Raises BackfillAborted on any verification failure."""
    overrides = v2.load_entry_bar_overrides()
    hist: Dict[str, Optional[pd.DataFrame]] = {}
    problems: List[str] = []
    out: List[Dict] = []
    stats = {"total": len(records), "already_s3": 0, "filled": 0, "s3_pending": 0}

    for r in records:
        key = (r["scan_date"], r["symbol"])
        label = f"{r['symbol']} {r['scan_date']}"
        if key not in signals:
            problems.append(f"{label}: no signal")
            continue
        if r["symbol"] not in hist:
            hist[r["symbol"]] = load_history(r["symbol"])
        h = hist[r["symbol"]]

        then = v2.assess_v2(signals[key], h, v1.get(key), date.fromisoformat(r["assessed_at"]), overrides)
        diff = {f: (r.get(f), then.get(f)) for f in S2_FIELDS if r.get(f) != then.get(f)}
        if diff:
            problems.append(f"{label}: S2 differs from the stored value {diff}")
            continue

        if "status_s3" in r:
            stats["already_s3"] += 1
            out.append(r)
            continue

        new = v2.assess_v2(signals[key], h, v1.get(key), today, overrides)
        if new["exit_s3_date"] is not None:
            upto = h[h.index <= pd.Timestamp(new["exit_s3_date"])]
            cut = v2.assess_v2(signals[key], upto, v1.get(key), today, overrides)
            sdiff = {f: (new[f], cut[f]) for f in v2.S3_FIELDS if new[f] != cut[f]}
            if sdiff:
                problems.append(f"{label}: S3 depends on bars after the event {sdiff}")
                continue
            new = cut
        out.append({**r, **{f: new[f] for f in v2.S3_FIELDS}})
        stats["filled"] += 1
        stats["s3_pending"] += new["status_s3"] == v2.ST_PENDING

    if problems:
        raise BackfillAborted("\n".join(problems))
    for old, new in zip(records, out):
        if {k: x for k, x in new.items() if k not in v2.S3_FIELDS or k in old} != old:
            raise BackfillAborted(f"{old['symbol']} {old['scan_date']}: an existing field changed")
    return out, stats


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)

    path = v2.OUTCOMES_V2_PATH
    records = _load_jsonl(path)
    signals = {(s["scan_date"], s["symbol"]): s for s in _load_jsonl(SIGNALS_PATH)}
    v1 = {(o["scan_date"], o["symbol"]): o for o in _load_jsonl(OUTCOMES_V1_PATH)}
    try:
        out, stats = backfill_records(records, signals, v1, v2.cache_history_loader, date.today())
    except BackfillAborted as exc:
        print(f"ABORTED, nothing written:\n{exc}")
        return 1

    print(stats)
    print("status_s3:", dict(Counter(r["status_s3"] for r in out)))
    if args.dry_run or not stats["filled"]:
        print("dry-run: nothing written" if args.dry_run else "nothing to fill: file untouched")
        return 0
    tmp = path.with_suffix(".jsonl.tmp")
    v2.save_v2(out, tmp)
    os.replace(tmp, path)
    print(f"wrote {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
