"""Ex-dividend instrumentation (Fase B3) — recorded only, never gates anything.

Captures the next ex-dividend date of a CEDEAR's underlying so a later analysis
can flag signals whose price path is contaminated by the dividend drop (the
ex-date gap can trip the stop with no reversal failure). No decision is stored
at write time: the "contaminated" filter is computed in analysis/query.py.

Fields (all None when there is no data — same pattern as calendar_stale):
  ex_div_date_raw   ISO date as Yahoo reports it: the UTC date of the
                    ``exDividendDate`` epoch (see _fetch_raw: ``Ticker.calendar``
                    converts it with the LOCAL timezone and lands a day early
                    east of UTC-0, DECISIONS #52).
  ex_div_date       EFFECTIVE ISO date of the ADR/CEDEAR ex-dividend. Equal to
                    ex_div_date_raw. The +1 business day shift for ADRs of B3
                    companies (DECISIONS #41) is DISABLED since #52: it
                    compensated the timezone artifact, Yahoo's UTC date already is
                    the ADR's ex-date. ``shift_b3`` stays in the pure builder.
  ex_div_amount     USD per underlying share.
  ex_div_yield_pct  amount / last underlying close, as a FRACTION (0.034 = 3.4%),
                    the same unit as stop_dist_pct so both compare directly.
  ex_div_source     provenance of date/amount (see SOURCE_* below).
  ex_div_stale      True when the effective date is <= data_date (the entry bar
                    already includes the drop); False when it is later; None when
                    there is no date or no data_date to compare against.

yfinance only exposes the upcoming ex-date (``Ticker.calendar`` / ``info``); the upcoming
*amount* is not published until after the ex-date. When no dividend entry
matches the ex-date, ``lastDividendValue`` is used as an estimate and the source
says so — it is never presented as the confirmed amount.

B3/BOVESPA underlyings: when the check is empty, ex_div_source is
``SOURCE_UNVERIFIED_B3`` and every other field stays None (explicit "not verified").

Only applicable to CEDEARs (symbol_underlying != None). Never raises.
"""
from __future__ import annotations

import logging
import math
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeoutError
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any, Callable, Dict, Optional

import numpy as np
import yfinance as yf

from data.earnings import _is_excluded_underlying
from data.market_calendar import CALENDAR_B3, calendar_for_market

logger = logging.getLogger(__name__)

EX_DIV_FETCH_TIMEOUT_SEC = 20
# Calendar vs dividend-history dates can differ by a day (US ex-date vs the
# date Yahoo stamps the cash dividend); prior dividends are months away.
AMOUNT_MATCH_TOLERANCE_DAYS = 1
_ROUND_AMOUNT = 4
_ROUND_YIELD = 4

# ADRs (NYSE/NASDAQ underlyings) of companies listed on B3. DECISIONS #41 shifted their
# Yahoo date +1 business day (B3 date -> NYSE/BYMA date). DECISIONS #52 showed that the
# date it shifted was Yahoo's epoch converted with the local timezone (one day early):
# the UTC date already equals the ADR's dividend-history date (UGP, VALE, ITUB, PBR,
# BBD, ABEV, GGB: 7/7), so the shift is no longer applied. The set is kept (tests and
# the offset evidence below) in case a B3-date source is added.
# Explicit on purpose: the universe has no country field and data/ must not
# import from analysis/. tests/test_dividends.py cross-checks this set against
# the universe snapshot and the Brazil table in analysis/reversal/news_check.py.
#   Offset evidence (ADR history date - B3 date, business days):
#     +1 in 84% of 75 events: UGP, VALE, PBR, BBD, ITUB, ABEV
#     +1 in 7/7 GGB, 5/6 BSBR, 1/1 LND, +1/+2 SUZ
#     inconclusive: TIMB (scattered 0..+5)
#     no Yahoo dividend data (unverified): BAK, BRFS, CBRD, EBR, ELP, ERJ, SID
B3_ADR_UNDERLYINGS = frozenset({
    "ABEV", "BAK", "BBD", "BRFS", "BSBR", "CBRD", "EBR", "ELP", "ERJ", "GGB",
    "ITUB", "LND", "PBR", "SID", "SUZ", "TIMB", "UGP", "VALE",
})
# Brazil-based ADRs deliberately NOT shifted, with the reason.
B3_ADR_NOT_SHIFTED = {
    "VIV": "evidence against: ADR date == B3 date in 16 of 18 events",
    "XP": "no primary B3 listing (BDR only)",
    "PAGS": "no primary B3 listing (BDR only)",
    "STNE": "no primary B3 listing (BDR only)",
}

SOURCE_YFINANCE = "yfinance"  # date from calendar; amount confirmed in history, or absent
SOURCE_YFINANCE_ESTIMATE = "yfinance_last_dividend_estimate"  # amount = last paid dividend
# Underlying listed on B3/BOVESPA whose check came back empty (today: the B3 codes are in
# yfinance_exclusions.json, so no query is made; the bare code, e.g. "PETR3", is also
# unknown to Yahoo). "No data" there means "not verified", not "no dividend" (DECISIONS
# #51). Only ex_div_source is set; date, amount, yield and stale stay None, so the gate
# (fail-open on a missing date) behaves exactly as before.
SOURCE_UNVERIFIED_B3 = "unverified_b3"


@dataclass
class ExDividendResult:
    ex_div_date_raw: Optional[date] = None
    ex_div_date: Optional[date] = None
    ex_div_amount: Optional[float] = None
    ex_div_yield_pct: Optional[float] = None
    ex_div_source: Optional[str] = None
    ex_div_stale: Optional[bool] = None

    def to_record(self) -> Dict[str, Any]:
        """Always-present keys for signals.jsonl; None when not computable."""
        return {
            "ex_div_date_raw": self.ex_div_date_raw.isoformat() if self.ex_div_date_raw else None,
            "ex_div_date": self.ex_div_date.isoformat() if self.ex_div_date else None,
            "ex_div_amount": self.ex_div_amount,
            "ex_div_yield_pct": self.ex_div_yield_pct,
            "ex_div_source": self.ex_div_source,
            "ex_div_stale": self.ex_div_stale,
        }


@dataclass
class RawExDividend:
    """Network output, kept separate so the builder is pure and testable offline."""

    calendar_ex_date: Any = None
    dividends: Dict[date, float] = field(default_factory=dict)  # recent history
    last_close: Optional[float] = None
    last_dividend_value: Optional[float] = None


def _as_date(value: Any) -> Optional[date]:
    if isinstance(value, datetime):  # includes pandas.Timestamp
        return value.date()
    if isinstance(value, date):
        return value
    return None


def _positive_finite(value: Any) -> Optional[float]:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) and v > 0 else None


def is_b3_adr(symbol_underlying: str) -> bool:
    return symbol_underlying in B3_ADR_UNDERLYINGS


def _next_business_day(d: date) -> date:
    """d + 1 weekday (weekend-aware; exchange holidays are not modelled)."""
    return np.busday_offset(np.datetime64(d, "D"), 1, roll="forward").astype("datetime64[D]").item()


def build_ex_dividend_result(
    raw: RawExDividend,
    data_date: Optional[date],
    shift_b3: bool = False,
) -> ExDividendResult:
    """Pure: RawExDividend -> ExDividendResult. No date, no record.

    ``shift_b3`` moves the effective date one business day after Yahoo's (B3)
    date. ``data_date`` is the date of the last price bar used by the scan;
    without it ``ex_div_stale`` stays None.
    """
    raw_date = _as_date(raw.calendar_ex_date)
    if raw_date is None:
        return ExDividendResult()
    ex_date = _next_business_day(raw_date) if shift_b3 else raw_date
    stale = (ex_date <= data_date) if data_date is not None else None

    if stale:
        # Effective date already in the entry bar: kept for audit, but amount
        # and yield describe a payment that is not ahead of the entry.
        return ExDividendResult(
            ex_div_date_raw=raw_date, ex_div_date=ex_date,
            ex_div_source=SOURCE_YFINANCE, ex_div_stale=True,
        )

    amount: Optional[float] = None
    source = SOURCE_YFINANCE
    for d, value in raw.dividends.items():
        if abs((d - ex_date).days) <= AMOUNT_MATCH_TOLERANCE_DAYS:
            amount = _positive_finite(value)
            break
    if amount is None:
        amount = _positive_finite(raw.last_dividend_value)
        if amount is not None:
            source = SOURCE_YFINANCE_ESTIMATE

    close = _positive_finite(raw.last_close)
    yield_frac = round(amount / close, _ROUND_YIELD) if amount and close else None
    return ExDividendResult(
        ex_div_date_raw=raw_date,
        ex_div_date=ex_date,
        ex_div_amount=round(amount, _ROUND_AMOUNT) if amount else None,
        ex_div_yield_pct=yield_frac,
        ex_div_source=source,
        ex_div_stale=stale,
    )


def _utc_date_of_epoch(value: Any) -> Optional[date]:
    """UTC calendar date of a Yahoo epoch (seconds). None if not a finite number."""
    if isinstance(value, bool) or not isinstance(value, (int, float, np.integer, np.floating)):
        return None
    if not math.isfinite(float(value)):
        return None
    try:
        return datetime.fromtimestamp(float(value), tz=timezone.utc).date()
    except (OverflowError, OSError, ValueError):
        return None


def _utc_ex_date(calendar_date: Optional[date], info: Any) -> Optional[date]:
    """Ex-date from ``info['exDividendDate']`` read as UTC, falling back to the calendar's.

    ``Ticker.calendar`` builds its date with ``datetime.fromtimestamp(epoch)`` (LOCAL
    timezone); Yahoo stamps the epoch at 00:00 UTC, so on a machine east of UTC-0 (Buenos
    Aires) the date comes out one day early: ADI Monday 12-07 read as Sunday 12-06
    (DECISIONS #52). The epoch date is used only when it is within one day of the
    calendar's, so an unrelated or stale ``info`` value never replaces it.
    """
    epoch_date = _utc_date_of_epoch(info.get("exDividendDate") if isinstance(info, dict) else None)
    if epoch_date is not None and calendar_date is not None \
            and abs((epoch_date - calendar_date).days) <= 1:
        return epoch_date
    return calendar_date


def _fetch_raw(symbol_underlying: str) -> RawExDividend:
    """Network: calendar (+ history and info only when an ex-date exists).

    The ex-date is the UTC date of ``info['exDividendDate']`` (see _utc_ex_date)."""
    ticker = yf.Ticker(symbol_underlying)
    cal = ticker.calendar
    ex_date = cal.get("Ex-Dividend Date") if isinstance(cal, dict) else None
    raw = RawExDividend(calendar_ex_date=ex_date)
    if _as_date(ex_date) is None:
        return raw

    hist = ticker.history(period="1mo", auto_adjust=False)
    if hist is not None and not hist.empty:
        raw.last_close = float(hist["Close"].iloc[-1])
        if "Dividends" in hist.columns:
            paid = hist["Dividends"][hist["Dividends"] > 0]
            raw.dividends = {idx.date(): float(v) for idx, v in paid.items()}
    info = ticker.info
    raw.calendar_ex_date = _utc_ex_date(_as_date(ex_date), info)
    if isinstance(info, dict):
        raw.last_dividend_value = info.get("lastDividendValue")
    return raw


def check_ex_dividend(
    symbol_underlying: str,
    data_date: Optional[date] = None,
    fetcher: Callable[[str], RawExDividend] = _fetch_raw,
    market: Optional[str] = None,
) -> ExDividendResult:
    """Ex-dividend instrumentation for a CEDEAR underlying. Never raises.

    ``market`` is the listing market of the underlying. For B3/BOVESPA an empty
    result is returned as ``ExDividendResult(ex_div_source=SOURCE_UNVERIFIED_B3)``
    instead of the all-None result, so "no data" is explicit. A result with any
    data, and every non-B3 result, is returned untouched. No data source changes.
    """
    result = _check_ex_dividend(symbol_underlying, data_date, fetcher)
    if calendar_for_market(market) == CALENDAR_B3 and result == ExDividendResult():
        return ExDividendResult(ex_div_source=SOURCE_UNVERIFIED_B3)
    return result


def _check_ex_dividend(
    symbol_underlying: str,
    data_date: Optional[date],
    fetcher: Callable[[str], RawExDividend],
) -> ExDividendResult:
    if _is_excluded_underlying(symbol_underlying):
        logger.debug("check_ex_dividend(%s): skipped (yfinance_exclusions)", symbol_underlying)
        return ExDividendResult()

    executor = ThreadPoolExecutor(max_workers=1)
    try:
        future = executor.submit(fetcher, symbol_underlying)
        try:
            raw = future.result(timeout=EX_DIV_FETCH_TIMEOUT_SEC)
        except FuturesTimeoutError:
            logger.warning(
                "check_ex_dividend(%s): timeout after %ss — no data",
                symbol_underlying, EX_DIV_FETCH_TIMEOUT_SEC,
            )
            return ExDividendResult()
        # shift_b3 is not applied (DECISIONS #52): Yahoo's UTC date is already the ADR's.
        return build_ex_dividend_result(raw, data_date)
    except Exception as exc:
        logger.warning("check_ex_dividend(%s): %s — no data", symbol_underlying, exc)
        return ExDividendResult()
    finally:
        executor.shutdown(wait=False)
