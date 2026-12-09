"""NYSE and B3 holiday calendars (fixed lists) — used to discount sessions in which
a CEDEAR's underlying did not trade.

Fixed list instead of ``exchange_calendars`` (decision P2, 2026-11-27): ~10 dates a
year do not justify a heavy dependency, and a literal list is auditable. The list
must be extended every year; ``LAST_COVERED_YEAR`` + a test make a stale list loud.
Dates outside the covered range are treated as open (and logged once).
"""
from __future__ import annotations

import logging
from datetime import date
from typing import Optional

logger = logging.getLogger(__name__)

FIRST_COVERED_YEAR = 2025
LAST_COVERED_YEAR = 2027

NYSE_CLOSED_DATES = frozenset(
    date.fromisoformat(s)
    for s in (
        # 2025 (01-09: national day of mourning, President Carter)
        "2025-01-01", "2025-01-09", "2025-01-20", "2025-02-17", "2025-04-18",
        "2025-05-26", "2025-06-19", "2025-07-04", "2025-09-01", "2025-11-27",
        "2025-12-25",
        # 2026 (07-03: Independence Day observed)
        "2026-01-01", "2026-01-19", "2026-02-16", "2026-04-03", "2026-05-25",
        "2026-06-19", "2026-07-03", "2026-09-07", "2026-11-26", "2026-12-25",
        # 2027 (06-18 and 07-05 and 12-24: observed holidays)
        "2027-01-01", "2027-01-18", "2027-02-15", "2027-03-26", "2027-05-31",
        "2027-06-18", "2027-07-05", "2027-09-06", "2027-11-25", "2027-12-24",
    )
)

_warned_uncovered = False


def nyse_closed(d: date) -> bool:
    """True when NYSE had no session on ``d`` (weekend or listed holiday)."""
    global _warned_uncovered
    if d.weekday() >= 5:
        return True
    if not (FIRST_COVERED_YEAR <= d.year <= LAST_COVERED_YEAR):
        if not _warned_uncovered:
            logger.warning(
                "market_calendar: %s outside covered years %d-%d; treated as open — extend the list",
                d, FIRST_COVERED_YEAR, LAST_COVERED_YEAR,
            )
            _warned_uncovered = True
        return False
    return d in NYSE_CLOSED_DATES


# ── B3 (São Paulo) ────────────────────────────────────────────────────────────
# Days with no equities session. Source (official B3 trading calendar, read 2026-11-30):
# https://www.b3.com.br/en_us/solutions/platforms/puma-trading-system/for-members-and-traders/trading-calendar/holidays/
#   2026: transcribed from that page (Ash Wednesday 02-18 is a partial session: open).
#   2027: NOT PUBLISHED there yet. PROVISIONAL: derived from the same national-holiday
#         rules (Easter 2027-03-28). Re-check against the page when B3 publishes it.
B3_FIRST_COVERED_YEAR = 2026
B3_LAST_COVERED_YEAR = 2027

B3_CLOSED_DATES = frozenset(
    date.fromisoformat(s)
    for s in (
        # 2026 (official)
        "2026-01-01", "2026-02-16", "2026-02-17", "2026-04-03", "2026-04-21",
        "2026-05-01", "2026-06-04", "2026-09-07", "2026-10-12", "2026-11-02",
        "2026-11-20", "2026-12-24", "2026-12-25", "2026-12-31",
        # 2027 (provisional; 05-01, 11-20 and 12-25 fall on Saturday)
        "2027-01-01", "2027-02-08", "2027-02-09", "2027-03-26", "2027-04-21",
        "2027-05-27", "2027-09-07", "2027-10-12", "2027-11-02", "2027-11-15",
        "2027-12-24", "2027-12-31",
    )
)

_warned_b3_uncovered = False


def b3_closed(d: date) -> bool:
    """True when B3 had no equities session on ``d`` (weekend or listed holiday)."""
    global _warned_b3_uncovered
    if d.weekday() >= 5:
        return True
    if not (B3_FIRST_COVERED_YEAR <= d.year <= B3_LAST_COVERED_YEAR):
        if not _warned_b3_uncovered:
            logger.warning(
                "market_calendar: %s outside covered B3 years %d-%d; treated as open — extend the list",
                d, B3_FIRST_COVERED_YEAR, B3_LAST_COVERED_YEAR,
            )
            _warned_b3_uncovered = True
        return False
    return d in B3_CLOSED_DATES


# ── BYMA (Buenos Aires) ───────────────────────────────────────────────────────
# Days with no BYMA equities session. Used to compute the last expected trading day
# of the .BA price series (data/cache.py). Source: weekdays of 2026 with no bar and
# no volume in the cached GGAL/BMA/PAMP/YPFD/AAPL/KO/MELI .BA series, checked against
# the national holiday decrees (2026-12-09); the not-yet-elapsed dates (12-08, 12-25,
# 12-31) come from the national calendar and from BYMA closing on 2025-12-31.
# "Días no laborables con fines turísticos" (2026-03-23, 2026-07-10, 2026-12-07) are
# NOT listed: BYMA operated on them (bars with volume in the cache).
# A missing entry is safe (the fetch fails closed on a "stale" bar); a wrong extra
# entry would let a stale bar through — add only dates that are confirmed.
# 2027: NOT covered yet — extend when the decrees are published; until then dates
# are treated as open (fail-closed) and test_calendar_not_stale fails from 2027-01-01.
BYMA_FIRST_COVERED_YEAR = 2026
BYMA_LAST_COVERED_YEAR = 2026

BYMA_CLOSED_DATES = frozenset(
    date.fromisoformat(s)
    for s in (
        "2026-01-01", "2026-02-16", "2026-02-17", "2026-03-24", "2026-04-02",
        "2026-04-03", "2026-05-01", "2026-05-25", "2026-06-15", "2026-07-09",
        "2026-08-17", "2026-10-12", "2026-11-23", "2026-12-08", "2026-12-25",
        "2026-12-31",
    )
)

_warned_byma_uncovered = False


def byma_closed(d: date) -> bool:
    """True when BYMA had no equities session on ``d`` (weekend or listed holiday)."""
    global _warned_byma_uncovered
    if d.weekday() >= 5:
        return True
    if not (BYMA_FIRST_COVERED_YEAR <= d.year <= BYMA_LAST_COVERED_YEAR):
        if not _warned_byma_uncovered:
            logger.warning(
                "market_calendar: %s outside covered BYMA years %d-%d; treated as open — extend the list",
                d, BYMA_FIRST_COVERED_YEAR, BYMA_LAST_COVERED_YEAR,
            )
            _warned_byma_uncovered = True
        return False
    return d in BYMA_CLOSED_DATES


# ── Calendar by market ────────────────────────────────────────────────────────

CALENDAR_NYSE = "nyse"
CALENDAR_B3 = "b3"
CALENDAR_NONE = "none"

_CALENDAR_BY_MARKET = {
    "NYSE": CALENDAR_NYSE, "NYSE ARCA": CALENDAR_NYSE, "NEW YORK": CALENDAR_NYSE,
    "NASDAQ": CALENDAR_NYSE, "NASDAQ GS": CALENDAR_NYSE, "NASDAQ GM": CALENDAR_NYSE,
    "NASDAQ ARCA": CALENDAR_NYSE, "CBOE": CALENDAR_NYSE,
    "OTC": CALENDAR_NYSE, "OTC US": CALENDAR_NYSE,   # US OTC markets follow the NYSE holidays
    "B3": CALENDAR_B3, "BOVESPA": CALENDAR_B3,  # BOVESPA: B3's former name
}


def calendar_for_market(market: Optional[str]) -> str:
    """Holiday calendar of a listing market; any unmapped market is ``none``."""
    return _CALENDAR_BY_MARKET.get((market or "").strip().upper(), CALENDAR_NONE)


def market_closed(calendar: str, d: date) -> bool:
    """True when ``calendar`` has no session on ``d``; ``none`` never closes."""
    if calendar == CALENDAR_NYSE:
        return nyse_closed(d)
    if calendar == CALENDAR_B3:
        return b3_closed(d)
    if calendar == CALENDAR_NONE:
        return False
    raise ValueError(f"unknown calendar {calendar!r}")
