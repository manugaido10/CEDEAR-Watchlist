"""Fundamental dossier for reversal candidates — phase 1, structured data only (DECISIONS.md #56).

Answers one question per candidate: *does the business back the technical bounce?*
It rates a handful of independent dimensions from data that is already structured
(yfinance — no LLM cost) and condenses them into a verdict plus a short list of
hard red flags.

    earnings_surprise  EPS vs consensus, last report and last 4 quarters
    market_reaction    price move after the last report ("beat but sold off")
    trend_8q           existing 8-quarter revenue/EPS/FCF trend (filter2)
    cash_leverage      TTM free cash flow, net debt / EBITDA, interest coverage
    analyst_revisions  EPS estimate revisions (analyst_revision.py)
    event_risk         earnings inside the trade window (data/earnings.py)

Roles (Decision #56):
  * The verdict (SOLIDO / MIXTO / DEBIL / NO_VERIFICADO) is informational and
    recorded in signals.jsonl and near_misses.jsonl. It never changes score or ranking.
  * ``red_flags`` are the only output that can veto: they reuse the existing
    ``tradeable=False`` path, so a vetoed signal keeps its counterfactual outcome.
  * Everything is best-effort and fail-open: a missing source yields ``unknown``,
    never an exception, and never a veto.

Out of scope here (phase 2): guidance, narrative of the reaction, legal/regulatory
risk — those need web search and a grounding rule.

Called ONLY on post-cap candidates (0-5 published + near-misses), never on the
full universe. Thresholds live in ``dossier_thresholds.py`` (CALIBRACIÓN PENDIENTE).
"""

from __future__ import annotations

import logging
import math
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Sequence, Tuple

from analysis.reversal import dossier_thresholds as T

logger = logging.getLogger(__name__)

# ── Vocabulary ────────────────────────────────────────────────────────────────

POSITIVE = "positive"
NEUTRAL = "neutral"
NEGATIVE = "negative"
UNKNOWN = "unknown"

VERDICT_SOLID = "solido"
VERDICT_MIXED = "mixto"
VERDICT_WEAK = "debil"
VERDICT_UNVERIFIED = "no_verificado"

DIMENSION_ORDER: Tuple[str, ...] = (
    "earnings_surprise",
    "market_reaction",
    "trend_8q",
    "cash_leverage",
    "analyst_revisions",
    "event_risk",
)

_CACHE_KEY_PREFIX = "dossier_v1_"

# Financial-sector tickers are structurally FCF-negative / leveraged by design.
# Same set filter2 uses; kept in sync manually (see fundamental_quality.py).
_FINANCIAL_SECTORS = frozenset({"Financial Services", "Financial"})


# ── Output types ──────────────────────────────────────────────────────────────

@dataclass
class DossierDimension:
    name: str
    rating: str
    detail: str = ""


@dataclass
class FundamentalDossier:
    verdict: str
    dimensions: List[DossierDimension] = field(default_factory=list)
    red_flags: List[str] = field(default_factory=list)
    metrics: Dict[str, Any] = field(default_factory=dict)
    version: str = T.DOSSIER_VERSION
    has_raw: bool = True                       # False when no structured data was fetched
    qualitative: Optional[Dict[str, Any]] = None   # phase 2 record (DECISIONS #58); None = did not run

    def rating(self, name: str) -> str:
        for d in self.dimensions:
            if d.name == name:
                return d.rating
        return UNKNOWN

    def to_record(self) -> Dict[str, Any]:
        """Nested dict stored under ``fundamental_dossier`` in signals/near_misses."""
        rec: Dict[str, Any] = {
            "version": self.version,
            "verdict": self.verdict,
            "ratings": {d.name: d.rating for d in self.dimensions},
            "red_flags": list(self.red_flags),
            "metrics": dict(self.metrics),
        }
        if self.qualitative is not None:
            rec["qualitative"] = self.qualitative
        return rec


@dataclass
class DossierTarget:
    """Everything the dossier needs about one candidate (no network involved)."""
    symbol_ars: str
    symbol_underlying: Optional[str]
    bundle: Optional[Any] = None             # TickerBundle (for the 8-quarter trend)
    analyst_trend: Optional[str] = None      # "up" | "down" | "stable" | "no_data"
    earnings_status: Optional[str] = None    # EarningsCheckStatus value
    days_to_earnings: Optional[int] = None


# ── Small helpers ─────────────────────────────────────────────────────────────

def _num(value: Any) -> Optional[float]:
    """float(value), or None for None / NaN / non-numeric."""
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(f) or math.isinf(f) else f


def _musd(value: Optional[float]) -> Optional[float]:
    return None if value is None else round(value / 1e6, 1)


def _fmt_pct(value: float) -> str:
    return f"{value:+.1f}%"


def _surprise_pct(report: Dict[str, Any]) -> Optional[float]:
    """EPS surprise in % — computed from estimate/actual; falls back to the provider's value."""
    est, act = _num(report.get("eps_est")), _num(report.get("eps_act"))
    if est is not None and act is not None and abs(est) > 0.01:
        return (act - est) / abs(est) * 100.0
    return _num(report.get("surprise_pct"))


def _parse_date(value: Any) -> Optional[date]:
    try:
        return datetime.fromisoformat(str(value)).date()
    except (TypeError, ValueError):
        return None


# ── Reaction to the last report (pure, testable) ──────────────────────────────

def compute_reaction(
    closes: Sequence[Tuple[date, float]],
    report_dt: datetime,
) -> Optional[Tuple[float, str]]:
    """Close-to-close move that absorbed the report. Returns ``(pct, basis)`` or None.

    ``report_dt`` carries the publication time in the listing's own timezone:
      * before the open (hour < 12)  → same-day move   (close[d] vs close[d-1])
      * after the close (hour >= 12) → next-day move   (close[d+1] vs close[d])
      * date only (hour == 0)        → two-day span    (close[d+1] vs close[d-1])
    ``closes`` is ``[(session_date, close)]`` in any order. None when the
    sessions needed are not available yet.
    """
    series = sorted((d, c) for d, c in closes if c is not None and c > 0)
    if len(series) < 2:
        return None
    d0 = report_dt.date()
    before = [p for p in series if p[0] < d0]
    on_or_before = [p for p in series if p[0] <= d0]
    after = [p for p in series if p[0] > d0]
    on_day = [p for p in series if p[0] == d0]

    if report_dt.hour == 0 and report_dt.minute == 0:
        if not before or not after:
            return None
        return (after[0][1] / before[-1][1] - 1.0) * 100.0, "span2"
    if report_dt.hour < 12:
        if not before or not on_day:
            return None
        return (on_day[0][1] / before[-1][1] - 1.0) * 100.0, "same_day"
    if not on_or_before or not after or on_or_before[-1][0] != d0:
        return None
    return (after[0][1] / on_or_before[-1][1] - 1.0) * 100.0, "next_day"


# ── Raw fetch (yfinance) ──────────────────────────────────────────────────────

def _sorted_cols(df: Any) -> List[Any]:
    try:
        return sorted(df.columns, reverse=True)
    except Exception:
        return list(df.columns)


def _ttm(df: Any, candidates: Sequence[str]) -> Optional[float]:
    """Sum of the newest 4 quarterly values of the first matching row; None if any is missing."""
    if df is None or getattr(df, "empty", True):
        return None
    row = next((r for r in candidates if r in df.index), None)
    if row is None:
        return None
    cols = _sorted_cols(df)[:4]
    if len(cols) < 4:
        return None
    vals = [_num(df.loc[row, c]) for c in cols]
    return None if any(v is None for v in vals) else float(sum(vals))


def _latest(df: Any, candidates: Sequence[str]) -> Optional[float]:
    if df is None or getattr(df, "empty", True):
        return None
    row = next((r for r in candidates if r in df.index), None)
    if row is None:
        return None
    cols = _sorted_cols(df)
    return _num(df.loc[row, cols[0]]) if cols else None


def _fetch_raw(symbol: str) -> Optional[Dict[str, Any]]:
    """Pull the structured inputs for one underlying. Never raises.

    Each section is independent: a failing one is left out and the others are
    kept. Returns None when nothing at all could be read.
    """
    try:
        import yfinance as yf
        tk = yf.Ticker(symbol)
    except Exception as exc:
        logger.warning("dossier: %s — yfinance unavailable (%s)", symbol, exc)
        return None

    raw: Dict[str, Any] = {"symbol": symbol, "fetched_at": date.today().isoformat()}
    got = 0

    # EPS vs consensus per quarter. `earnings_history` needs no optional dependency;
    # its index is the quarter end (not the report date) and surprisePercent is a fraction.
    reports: List[Dict[str, Any]] = []
    try:
        eh = tk.earnings_history
        if eh is not None and not eh.empty:
            for quarter, row in eh.sort_index(ascending=False).iterrows():
                act = _num(row.get("epsActual"))
                if act is None:
                    continue
                sp = _num(row.get("surprisePercent"))
                reports.append({
                    "quarter": quarter.isoformat(),
                    "eps_est": _num(row.get("epsEstimate")),
                    "eps_act": act,
                    "surprise_pct": sp * 100.0 if sp is not None else None,
                })
    except Exception as exc:
        logger.debug("dossier: %s earnings_history failed — %s", symbol, exc)
    raw["reports"] = reports
    got += 1 if reports else 0

    # Market reaction needs the real report timestamp, which only get_earnings_dates
    # provides — and it requires `lxml`. Without it the reaction stays unknown (and the
    # hard flag that depends on it cannot fire): fail-open, never an error.
    try:
        ed = tk.get_earnings_dates(limit=8)
        report_ts = None
        if ed is not None and not ed.empty:
            for ts, row in ed.sort_index(ascending=False).iterrows():
                if _num(row.get("Reported EPS")) is not None:
                    report_ts = ts
                    break
        if report_ts is not None:
            d0 = report_ts.date()
            hist = tk.history(start=d0 - timedelta(days=7), end=d0 + timedelta(days=8))
            closes = [
                (i.date(), _num(c)) for i, c in hist["Close"].dropna().items()
            ] if hist is not None and not hist.empty else []
            res = compute_reaction(closes, report_ts.to_pydatetime())
            if res is not None:
                raw["reaction"] = {
                    "report_date": d0.isoformat(), "pct": round(res[0], 2), "basis": res[1],
                }
    except ImportError as exc:
        logger.info("dossier: reacción al reporte deshabilitada — %s", exc)
    except Exception as exc:
        logger.debug("dossier: %s earnings dates/reaction failed — %s", symbol, exc)

    # Cash flow, balance sheet, income statement (quarterly → TTM).
    try:
        cf = tk.quarterly_cashflow
        raw["fcf_ttm"] = _ttm(cf, ["Free Cash Flow"])
        raw["ocf_ttm"] = _ttm(cf, ["Operating Cash Flow", "Cash Flow From Continuing Operating Activities"])
        raw["capex_ttm"] = _ttm(cf, ["Capital Expenditure"])
        got += 1 if raw["fcf_ttm"] is not None else 0
    except Exception as exc:
        logger.debug("dossier: %s cash flow section failed — %s", symbol, exc)
    try:
        bs = tk.quarterly_balance_sheet
        nd = _latest(bs, ["Net Debt"])
        if nd is None:
            debt, cash = _latest(bs, ["Total Debt"]), _latest(
                bs, ["Cash Cash Equivalents And Short Term Investments", "Cash And Cash Equivalents"])
            nd = debt - cash if debt is not None and cash is not None else None
        raw["net_debt"] = nd
        got += 1 if nd is not None else 0
    except Exception as exc:
        logger.debug("dossier: %s balance section failed — %s", symbol, exc)
    try:
        inc = tk.quarterly_income_stmt
        raw["ebitda_ttm"] = _ttm(inc, ["EBITDA", "Normalized EBITDA"])
        raw["op_income_ttm"] = _ttm(inc, ["Operating Income", "Total Operating Income As Reported"])
        interest = _ttm(inc, ["Interest Expense", "Interest Expense Non Operating"])
        raw["interest_ttm"] = abs(interest) if interest is not None else None
        got += 1 if raw["op_income_ttm"] is not None else 0
    except Exception as exc:
        logger.debug("dossier: %s income section failed — %s", symbol, exc)

    # Context only (never rated in phase 1): sector, forward P/E, analyst target.
    try:
        info = tk.info or {}
        raw["sector"] = info.get("sector")
        raw["forward_pe"] = _num(info.get("forwardPE"))
        target, price = _num(info.get("targetMeanPrice")), _num(
            info.get("currentPrice") or info.get("regularMarketPrice"))
        raw["analyst_upside_pct"] = (
            round((target / price - 1.0) * 100.0, 1) if target and price else None
        )
    except Exception as exc:
        logger.debug("dossier: %s info section failed — %s", symbol, exc)

    if got == 0:
        logger.warning("dossier: %s — no structured data available", symbol)
        return None
    return raw


# ── Dimension ratings (pure) ──────────────────────────────────────────────────

def rate_earnings_surprise(raw: Optional[Dict[str, Any]]) -> DossierDimension:
    name = "earnings_surprise"
    reports = (raw or {}).get("reports") or []
    surprises = [_surprise_pct(r) for r in reports]
    if not surprises or surprises[0] is None:
        return DossierDimension(name, UNKNOWN, "sin historial de reportes")
    last = surprises[0]
    window = [s for s in surprises[: T.SURPRISE_LOOKBACK] if s is not None]
    beats = sum(1 for s in window if s >= T.SURPRISE_BEAT_PCT)
    misses = sum(1 for s in window if s <= T.SURPRISE_MISS_PCT)
    streak = f"{beats}/{len(window)} beats"
    detail = f"EPS {_fmt_pct(last)} vs consenso; {streak}"
    enough = len(window) >= T.SURPRISE_MIN_QUARTERS
    if last <= T.SURPRISE_MISS_PCT or (enough and misses >= 2):
        return DossierDimension(name, NEGATIVE, detail)
    if last >= T.SURPRISE_BEAT_PCT and enough and beats >= T.SURPRISE_MIN_QUARTERS:
        return DossierDimension(name, POSITIVE, detail)
    return DossierDimension(name, NEUTRAL, detail)


def rate_market_reaction(raw: Optional[Dict[str, Any]], today: date) -> DossierDimension:
    name = "market_reaction"
    reaction = (raw or {}).get("reaction")
    rdate = _parse_date((reaction or {}).get("report_date"))
    pct = _num((reaction or {}).get("pct"))
    if reaction is None or rdate is None or pct is None:
        return DossierDimension(name, UNKNOWN, "reacción al reporte no disponible")
    age = (today - rdate).days
    if age > T.REACTION_MAX_AGE_DAYS:
        return DossierDimension(name, UNKNOWN, f"último reporte hace {age} días")
    detail = f"{_fmt_pct(pct)} tras el reporte del {rdate.isoformat()}"
    if pct >= T.REACTION_POSITIVE_PCT:
        return DossierDimension(name, POSITIVE, detail)
    if pct <= T.REACTION_NEGATIVE_PCT:
        return DossierDimension(name, NEGATIVE, detail)
    return DossierDimension(name, NEUTRAL, detail)


_TREND_RATING = {"confirmed": POSITIVE, "neutral": NEUTRAL, "deteriorating": NEGATIVE, "unknown": UNKNOWN}


def rate_trend_8q(state: Optional[str]) -> DossierDimension:
    name = "trend_8q"
    rating = _TREND_RATING.get(state or "unknown", UNKNOWN)
    return DossierDimension(name, rating, f"tendencia de 8 trimestres: {state or 'sin datos'}")


def _leverage_metrics(raw: Dict[str, Any]) -> Dict[str, Optional[float]]:
    nd, ebitda = _num(raw.get("net_debt")), _num(raw.get("ebitda_ttm"))
    opinc, interest = _num(raw.get("op_income_ttm")), _num(raw.get("interest_ttm"))
    ocf, capex = _num(raw.get("ocf_ttm")), _num(raw.get("capex_ttm"))
    return {
        "fcf_ttm": _num(raw.get("fcf_ttm")),
        "net_debt": nd,
        "ebitda": ebitda,
        "nd_to_ebitda": nd / ebitda if nd is not None and ebitda is not None and ebitda > 0 else None,
        "coverage": opinc / interest if opinc is not None and interest and interest > 0 else None,
        "capex_to_ocf": abs(capex) / ocf if capex is not None and ocf and ocf > 0 else None,
    }


def rate_cash_leverage(raw: Optional[Dict[str, Any]], is_financial: bool) -> DossierDimension:
    name = "cash_leverage"
    if is_financial:
        return DossierDimension(name, UNKNOWN, "no aplica a entidades financieras")
    if not raw:
        return DossierDimension(name, UNKNOWN, "sin datos de caja y deuda")
    m = _leverage_metrics(raw)
    fcf, nd, ebitda = m["fcf_ttm"], m["net_debt"], m["ebitda"]
    lev, cov = m["nd_to_ebitda"], m["coverage"]
    if fcf is None and lev is None and cov is None:
        return DossierDimension(name, UNKNOWN, "sin datos de caja y deuda")

    parts = []
    if fcf is not None:
        parts.append(f"FCF TTM {_musd(fcf):,.0f}M USD")
    if lev is not None:
        parts.append(f"deuda neta/EBITDA {lev:.1f}x")
    if cov is not None:
        parts.append(f"cobertura de intereses {cov:.1f}x")
    detail = "; ".join(parts)

    burning = fcf is not None and fcf < 0
    no_ebitda_with_debt = ebitda is not None and ebitda <= 0 and nd is not None and nd > 0
    if (
        (burning and lev is not None and lev > T.LEVERAGE_STRESS_ND_EBITDA)
        or (burning and no_ebitda_with_debt)
        or (cov is not None and cov < T.COVERAGE_STRESS)
    ):
        return DossierDimension(name, NEGATIVE, detail)
    leverage_ok = (nd is not None and nd <= 0) or (lev is not None and lev <= T.LEVERAGE_OK_ND_EBITDA)
    coverage_ok = cov is None or cov >= T.COVERAGE_STRESS
    if fcf is not None and fcf > 0 and leverage_ok and coverage_ok:
        return DossierDimension(name, POSITIVE, detail)
    return DossierDimension(name, NEUTRAL, detail)


_ANALYST_RATING = {"up": POSITIVE, "down": NEGATIVE, "stable": NEUTRAL}


def rate_analyst_revisions(trend: Optional[str]) -> DossierDimension:
    name = "analyst_revisions"
    rating = _ANALYST_RATING.get(trend or "", UNKNOWN)
    label = {"up": "al alza", "down": "a la baja", "stable": "estables"}.get(trend or "", "sin datos")
    return DossierDimension(name, rating, f"revisiones de estimados {label} (30 días)")


def rate_event_risk(status: Optional[str], days: Optional[int]) -> DossierDimension:
    name = "event_risk"
    if status == "verified_warning":
        when = f"en {days} días hábiles" if days is not None else "próximamente"
        return DossierDimension(name, NEGATIVE, f"earnings {when}")
    if status == "verified_clear":
        return DossierDimension(name, NEUTRAL, "sin earnings en la ventana")
    return DossierDimension(name, UNKNOWN, "calendario de earnings no verificado")


# ── Hard red flags and verdict ────────────────────────────────────────────────

def detect_red_flags(
    raw: Optional[Dict[str, Any]], is_financial: bool, today: date,
) -> List[str]:
    """Explicit, conjunctive conditions — the only dossier output allowed to veto.

    RF1  EPS far below consensus AND the stock sold off after that report, both recent:
         the oversold setup probably has a fundamental cause, not just weak price.
    RF2  Solvency stress: negative TTM FCF together with very high leverage,
         interest coverage below the floor, or EBITDA <= 0 with net debt.
    Financials are exempt from RF2 (FCF and leverage are not meaningful there).
    """
    if not raw:
        return []
    flags: List[str] = []

    reports = raw.get("reports") or []
    last = _surprise_pct(reports[0]) if reports else None
    reaction = raw.get("reaction") or {}
    rdate, rpct = _parse_date(reaction.get("report_date")), _num(reaction.get("pct"))
    if (
        last is not None and last <= T.SURPRISE_HARD_MISS_PCT
        and rpct is not None and rpct <= T.REACTION_NEGATIVE_PCT
        and rdate is not None and (today - rdate).days <= T.HARD_FLAG_REPORT_MAX_AGE_DAYS
    ):
        flags.append(
            f"EPS {_fmt_pct(last)} vs consenso y caída de {_fmt_pct(rpct)} tras el reporte del {rdate.isoformat()}"
        )

    if not is_financial:
        m = _leverage_metrics(raw)
        fcf, lev, cov = m["fcf_ttm"], m["nd_to_ebitda"], m["coverage"]
        if fcf is not None and fcf < 0:
            why = []
            if lev is not None and lev > T.HARD_FLAG_ND_EBITDA:
                why.append(f"deuda neta/EBITDA {lev:.1f}x")
            if cov is not None and cov < T.HARD_FLAG_COVERAGE:
                why.append(f"cobertura de intereses {cov:.1f}x")
            if m["ebitda"] is not None and m["ebitda"] <= 0 and (m["net_debt"] or 0) > 0:
                why.append("EBITDA no positivo con deuda neta")
            if why:
                flags.append(f"estrés de solvencia: FCF TTM {_musd(fcf):,.0f}M USD con " + ", ".join(why))
    return flags


def compute_verdict(dimensions: Sequence[DossierDimension], has_raw: bool) -> str:
    """Informational verdict from the count of positive / negative known dimensions."""
    if not has_raw:
        return VERDICT_UNVERIFIED
    known = [d for d in dimensions if d.rating != UNKNOWN]
    if len(known) < T.VERDICT_MIN_KNOWN_DIMENSIONS:
        return VERDICT_UNVERIFIED
    pos = sum(1 for d in known if d.rating == POSITIVE)
    neg = sum(1 for d in known if d.rating == NEGATIVE)
    if neg >= T.VERDICT_WEAK_MIN_NEGATIVE or (neg >= 1 and pos == 0):
        return VERDICT_WEAK
    if neg == 0 and pos >= T.VERDICT_SOLID_MIN_POSITIVE:
        return VERDICT_SOLID
    return VERDICT_MIXED


def build_dossier(
    raw: Optional[Dict[str, Any]],
    *,
    symbol_ars: str,
    trend_state: Optional[str],
    analyst_trend: Optional[str],
    earnings_status: Optional[str],
    days_to_earnings: Optional[int],
    today: Optional[date] = None,
    is_financial_ticker: bool = False,
) -> FundamentalDossier:
    """Assemble the dossier from already-fetched inputs. Pure — no network."""
    today = today or date.today()
    is_financial = is_financial_ticker or (raw or {}).get("sector") in _FINANCIAL_SECTORS
    dims = [
        rate_earnings_surprise(raw),
        rate_market_reaction(raw, today),
        rate_trend_8q(trend_state),
        rate_cash_leverage(raw, is_financial),
        rate_analyst_revisions(analyst_trend),
        rate_event_risk(earnings_status, days_to_earnings),
    ]
    flags = detect_red_flags(raw, is_financial, today)
    verdict = compute_verdict(dims, has_raw=raw is not None)

    metrics: Dict[str, Any] = {"sector": (raw or {}).get("sector")}
    if raw:
        lev = _leverage_metrics(raw)
        reports = raw.get("reports") or []
        reaction = raw.get("reaction") or {}
        rdate = _parse_date(reaction.get("report_date"))   # real report date; None without lxml
        last_surprise = _surprise_pct(reports[0]) if reports else None
        metrics.update({
            "last_surprise_pct": round(last_surprise, 1) if last_surprise is not None else None,
            "days_since_report": (today - rdate).days if rdate else None,
            "reaction_pct": _num(reaction.get("pct")),
            "fcf_ttm_musd": _musd(lev["fcf_ttm"]),
            "net_debt_musd": _musd(lev["net_debt"]),
            "nd_to_ebitda": round(lev["nd_to_ebitda"], 2) if lev["nd_to_ebitda"] is not None else None,
            "interest_coverage": round(lev["coverage"], 2) if lev["coverage"] is not None else None,
            "capex_to_ocf": round(lev["capex_to_ocf"], 2) if lev["capex_to_ocf"] is not None else None,
            "forward_pe": _num(raw.get("forward_pe")),          # context only, not rated
            "analyst_upside_pct": _num(raw.get("analyst_upside_pct")),  # context only, not rated
        })
    return FundamentalDossier(
        verdict=verdict, dimensions=dims, red_flags=flags, metrics=metrics, has_raw=raw is not None,
    )


# ── Orchestration ─────────────────────────────────────────────────────────────

def _trend_state(bundle: Optional[Any]) -> Optional[str]:
    """State of the existing 8-quarter trend (filter2). None when it cannot be computed."""
    if bundle is None:
        return None
    try:
        from analysis.filter2_deep_dive.fundamental_quality import compute_fundamental_quality
        return compute_fundamental_quality(bundle).fundamental_state.value
    except Exception as exc:
        logger.debug("dossier: trend_8q unavailable for %s — %s", getattr(bundle, "metadata", "?"), exc)
        return None


def _get_raw(symbol: str, cache: Optional[Any], today: date) -> Optional[Dict[str, Any]]:
    from data.earnings import _is_excluded_underlying
    if _is_excluded_underlying(symbol):
        logger.debug("dossier: %s skipped (yfinance exclusions)", symbol)
        return None
    key = f"{_CACHE_KEY_PREFIX}{symbol}"
    if cache is not None:
        try:
            if cache.news_is_fresh(key, T.DOSSIER_CACHE_TTL_DAYS):
                cached = cache.load_news(key)
                if cached and cached.get("raw"):
                    return cached["raw"]
        except Exception as exc:
            logger.debug("dossier: cache read failed for %s — %s", symbol, exc)
    raw = _fetch_raw(symbol)
    if raw is not None and cache is not None:
        try:
            cache.save_news(key, {"cached_at": today.isoformat(), "raw": raw})
        except Exception as exc:
            logger.debug("dossier: cache write failed for %s — %s", symbol, exc)
    return raw


def build_dossiers(
    targets: Sequence[DossierTarget],
    cache: Optional[Any] = None,
    today: Optional[date] = None,
    *,
    max_workers: int = T.DOSSIER_MAX_WORKERS,
    budget_sec: float = T.DOSSIER_TOTAL_BUDGET_SEC,
) -> Dict[str, FundamentalDossier]:
    """Build one dossier per target that has an underlying. Never raises.

    Underlyings are fetched in parallel under a wall-clock budget; whatever has
    not arrived by then is rated from the local inputs only (→ NO_VERIFICADO).
    Targets without an underlying (Argentine stocks) are absent from the result,
    which means "the dossier did not run".
    """
    today = today or date.today()
    eligible = [t for t in targets if t.symbol_underlying]
    if not eligible:
        return {}

    symbols = sorted({t.symbol_underlying for t in eligible})
    raws: Dict[str, Optional[Dict[str, Any]]] = {s: None for s in symbols}
    executor = ThreadPoolExecutor(max_workers=max(1, min(max_workers, len(symbols))))
    try:
        futures = {executor.submit(_get_raw, s, cache, today): s for s in symbols}
        done, not_done = wait(futures, timeout=budget_sec)
        for fut in done:
            try:
                raws[futures[fut]] = fut.result()
            except Exception as exc:
                logger.warning("dossier: %s fetch failed — %s", futures[fut], exc)
        if not_done:
            logger.warning(
                "dossier: %d/%d underlyings not fetched within %.0fs budget — rated as unverified",
                len(not_done), len(symbols), budget_sec,
            )
    finally:
        executor.shutdown(wait=False, cancel_futures=True)

    result: Dict[str, FundamentalDossier] = {}
    for t in eligible:
        try:
            dossier = build_dossier(
                raws.get(t.symbol_underlying),
                symbol_ars=t.symbol_ars,
                trend_state=_trend_state(t.bundle),
                analyst_trend=t.analyst_trend,
                earnings_status=t.earnings_status,
                days_to_earnings=t.days_to_earnings,
                today=today,
                is_financial_ticker=_is_financial_symbol(t.symbol_ars),
            )
        except Exception as exc:
            logger.warning("dossier: %s build failed — %s", t.symbol_ars, exc)
            continue
        result[t.symbol_ars] = dossier
        logger.info(
            "dossier: %s → %s (flags=%d) %s", t.symbol_ars, dossier.verdict, len(dossier.red_flags),
            " ".join(f"{d.name}={d.rating}" for d in dossier.dimensions),
        )
    return result


def _is_financial_symbol(symbol_ars: str) -> bool:
    try:
        from analysis.filter2_deep_dive.fundamental_quality import _FINANCIAL_SECTOR_TICKERS
        return symbol_ars in _FINANCIAL_SECTOR_TICKERS
    except Exception:
        return False
