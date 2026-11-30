"""One-shot correction of the vol_ratio_clean history (Decision #47).

The 14 records of scan_date 2026-11-30 (3 signals, 11 near-misses) carry vol_ratio_clean
but not vol_clean_calendar, and PETR3.BA was measured with the NYSE calendar instead of
B3's. Recomputes the 14 from the local price cache (no network), with bars up to their
data_date only, and writes nothing unless every check passes:

  - exactly 14 records, all with data_date 2026-11-27;
  - PETR3.BA (signal) gives ~0.096 with the b3 calendar;
  - the other 13 match the stored value within TOL.

Then it stores the corrected PETR3.BA value and adds vol_clean_calendar to the 14. No
other field and no other line changes. Idempotent: a second run finds nothing to do.

Usage:
    python -m scripts.backfill_vol_clean_calendar [--dry-run]
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Callable, Dict, List, Optional, Tuple

import pandas as pd

from analysis.reversal.volume_sessions import compute_phantom_days, volume_ratio_clean
from data.market_calendar import calendar_for_market

SIGNALS_PATH = Path("data/reversal_tracking/signals.jsonl")
NEAR_MISSES_PATH = Path("data/reversal_tracking/near_misses.jsonl")
SCAN_DATE, DATA_DATE = "2026-11-30", "2026-11-27"
EXPECTED_ROWS = 14
CORRECTED = {("signals", "PETR3.BA"): 0.096}
TOL = 1e-3


class BackfillAborted(Exception):
    """A verification failed: nothing was written."""


def with_calendar(record: Dict, value: float, calendar: str) -> Dict:
    """Copy with the value set and vol_clean_calendar right after it (registry order)."""
    out: Dict = {}
    for k, v in record.items():
        out[k] = value if k == "vol_ratio_clean" else v
        if k == "vol_ratio_clean":
            out["vol_clean_calendar"] = calendar
    return out


def plan(
    lines: Dict[str, List[str]],
    markets: Dict[str, Optional[str]],
    histories: Dict[str, pd.DataFrame],
) -> Tuple[Dict[str, List[str]], List[str]]:
    """({file: new lines}, report). Raises BackfillAborted on any failed check."""
    cut = pd.Timestamp(DATA_DATE)
    hist = {s: h.sort_index()[lambda d: d.index <= cut] for s, h in histories.items()}
    phantom = compute_phantom_days(SimpleNamespace(prices_ars=SimpleNamespace(data=h)) for h in hist.values())

    out: Dict[str, List[str]] = {}
    problems, report, n = [], [], 0
    for name, file_lines in lines.items():
        new_lines = []
        for line in file_lines:
            r = json.loads(line)
            if r["scan_date"] != SCAN_DATE or r.get("vol_ratio_clean") is None:
                new_lines.append(line)
                continue
            n += 1
            if "vol_clean_calendar" in r:           # already corrected
                new_lines.append(line)
                continue
            sym, label = r["symbol"], f"{name} {r['symbol']}"
            cal = calendar_for_market(markets.get(sym))
            value = volume_ratio_clean(hist[sym], phantom, cal) if sym in hist else None
            target = CORRECTED.get((name, sym), r["vol_ratio_clean"])
            if r.get("data_date") != DATA_DATE:
                problems.append(f"{label}: data_date {r.get('data_date')}")
            elif value is None or abs(value - target) > TOL:
                problems.append(f"{label}: recomputed {value} with {cal}, expected {target}")
            else:
                stored = round(value, 3) if (name, sym) in CORRECTED else r["vol_ratio_clean"]
                new_lines.append(json.dumps(with_calendar(r, stored, cal), ensure_ascii=False))
                report.append(f"{label}: {r['vol_ratio_clean']} -> {stored} ({cal})")
        out[name] = new_lines
    if n != EXPECTED_ROWS:
        problems.append(f"{n} records with vol_ratio_clean, expected {EXPECTED_ROWS}")
    if problems:
        raise BackfillAborted("\n".join(problems))
    return out, report


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)

    from data.cache import Cache
    from data.universe import load_universe

    cache, markets = Cache(), {t.symbol_ars: t.market for t in load_universe()}
    histories = {s: h for s in markets if (h := cache.load_prices(s)) is not None}
    paths = {"signals": SIGNALS_PATH, "near_misses": NEAR_MISSES_PATH}
    lines = {n: p.read_text(encoding="utf-8").splitlines() for n, p in paths.items()}
    try:
        new, report = plan(lines, markets, histories)
    except BackfillAborted as exc:
        print(f"ABORTED, nothing written:\n{exc}")
        return 1
    print("\n".join(report) or "nothing to correct: files untouched")
    if args.dry_run or not report:
        return 0
    for n, p in paths.items():
        tmp = p.with_suffix(".jsonl.tmp")
        tmp.write_text("\n".join(new[n]) + "\n", encoding="utf-8")
        os.replace(tmp, p)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
