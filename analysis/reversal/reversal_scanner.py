"""Tactical reversal scanner — independent of the momentum pipeline.

Scans the full universe for mean-reversion opportunities: oversold tickers
with price near a relevant support level and at least one reversal catalyst.
See docs/DECISIONS.md #11 for the full design rationale.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date
from typing import TYPE_CHECKING, List, Optional, Tuple

import numpy as np
import pandas as pd

from data.cache import Cache
from data.models import AssetType, FetchStatus, TickerBundle
from data.dividends import SOURCE_UNVERIFIED_B3, ExDividendResult, check_ex_dividend
from data.earnings import check_earnings_warning
from analysis.filter2_deep_dive.filter2_models import FundamentalState
from analysis.reversal.volume_sessions import (
    compute_phantom_days,
    vol_clean_calendar,
    volume_ratio_clean,
)
from analysis.reversal.liquidity import check_liquidity, compute_adv_ars, compute_adv_median_ars
from analysis.reversal.instrumentation import (
    PriceInstrumentation,
    compute_price_instrumentation,
)

if TYPE_CHECKING:
    from analysis.reversal.fundamental_dossier import FundamentalDossier
    from analysis.reversal.news_check import NewsCheckResult

logger = logging.getLogger(__name__)

# ── Thresholds ─────────────────────────────────────────────────────────────────

MIN_BARS = 60           # minimum daily bars required
RSI_PERIOD = 14
RSI_LOW = 25.0          # lower bound of target RSI range
RSI_HIGH = 45.0         # upper bound of target RSI range
VOL_RATIO_THRESHOLD = 0.80   # vol_5d / vol_20d must be < this
SUPPORT_PROXIMITY_MAX = 0.05  # price must be within 5% of a support
SWING_LOW_LOOKBACK = 40      # bars to look back for swing low
DIVERGENCE_LOOKBACK = 10     # bars to look back for RSI divergence
MA200_PROXIMITY = 0.02       # 2% proximity for MA200 catalyst
INVALIDATION_BUFFER = 0.015  # 1.5% below support
ATR_PERIOD = 14              # Wilder ATR (instrumentation only, Fase B1)

SHORT_HISTORY_BARS = 200     # below this the MA200 cannot be computed (report warning only)

# Weekly trend thresholds
WEEKLY_STRENGTH_NEUTRAL_MIN = 8.0   # weekly_strength >= this → positive/neutral
WEEKLY_MA50_SLOPE_LOOKBACK = 8      # weeks for MA50 slope


# ── Output model ───────────────────────────────────────────────────────────────

@dataclass
class ReversalOpportunity:
    symbol: str
    name: str
    asset_type: str                  # "cedear" | "argentine_stock"
    score: float                     # 0-100
    rsi_14: float
    entry_price_ars: float           # close at scan date
    nearest_support: float           # ARS
    nearest_support_type: str        # "MA50" | "MA200" | "swing_low"
    distance_to_support_pct: float   # positive = price above support
    catalyst: List[str]              # detected catalysts
    volume_ratio: float              # vol_5d / vol_20d (the gate's ratio)
    weekly_trend: str                # "positive" | "neutral" | "negative"
    invalidation_level_ars: float
    invalidation_rationale: str
    warnings: List[str] = field(default_factory=list)
    tradeable: bool = True
    suppression_reason: Optional[str] = None
    is_scale_in: bool = False
    existing_position: Optional[object] = None  # data.positions_log.Position when set
    adv_ars: Optional[float] = None             # avg daily traded ARS (logged to signals.jsonl)
    adv_median_ars: Optional[float] = None      # median daily traded ARS; recorded only (Decision #54)
    # Fase B1 instrumentation — recorded only, never read by gates/score/ranking.
    instrumentation: PriceInstrumentation = field(default_factory=PriceInstrumentation)
    earnings_status: Optional[str] = None       # EarningsCheckStatus value; None if not a CEDEAR
    days_to_earnings: Optional[int] = None      # business days (see data/earnings.py)
    earnings_calendar_stale: Optional[bool] = None  # yfinance date already past
    # Decision #39: news check result, recorded only. None = check did not run.
    news_check: Optional["NewsCheckResult"] = None
    # Fase B3 — ex-dividend of the underlying; recorded only, never gates (data/dividends.py).
    ex_dividend: ExDividendResult = field(default_factory=ExDividendResult)
    # P2: 5d/20d over valid sessions (no phantom bars / underlying-market holidays); recorded only.
    volume_ratio_clean: Optional[float] = None
    vol_clean_calendar: Optional[str] = None    # "nyse" | "b3" | "none" (Decision #47)
    # Decision #56: fundamental dossier. The verdict is informational; only its hard
    # red flags can veto (via tradeable=False). None = the dossier did not run.
    fundamental_dossier: Optional["FundamentalDossier"] = None


# ── Bundle metrics (shared with near_miss_tracker) ────────────────────────────

@dataclass
class _BundleMetrics:
    symbol: str
    name: str
    asset_type: str
    close: np.ndarray
    df: "pd.DataFrame"
    entry_price_ars: float
    weekly_trend: str
    weekly_strength: float
    rsi: Optional[float]
    rsi_series: np.ndarray
    vol_ratio: Optional[float]
    support_result: Optional[Tuple[float, str, float]]  # (level, type, distance_pct)
    catalysts: List[str]
    fundamentals_ok: bool
    adv_ars: Optional[float]  # avg daily traded value (close × volume, 20 bars)
    instrumentation: PriceInstrumentation = field(default_factory=PriceInstrumentation)
    # P2: 5d/20d over valid sessions. Recorded only; the gate still uses vol_ratio.
    vol_ratio_clean: Optional[float] = None
    vol_clean_calendar: Optional[str] = None    # holiday calendar behind it (Decision #47)
    adv_median_ars: Optional[float] = None      # recorded only (Decision #54)


# ── RSI ────────────────────────────────────────────────────────────────────────

def _compute_rsi(closes: np.ndarray, period: int = RSI_PERIOD) -> Optional[float]:
    if len(closes) < period + 2:
        return None
    deltas = np.diff(closes.astype(float))
    gains = np.maximum(deltas, 0.0)
    losses = np.abs(np.minimum(deltas, 0.0))
    avg_gain = float(np.mean(gains[:period]))
    avg_loss = float(np.mean(losses[:period]))
    for i in range(period, len(gains)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period
    if avg_loss < 1e-10:
        return 100.0
    return float(100.0 - 100.0 / (1.0 + avg_gain / avg_loss))


def _compute_rsi_series(closes: np.ndarray, period: int = RSI_PERIOD) -> np.ndarray:
    """Wilder RSI for the full series. Returns array of same length (NaN for early bars)."""
    n = len(closes)
    rsi = np.full(n, np.nan)
    if n < period + 2:
        return rsi
    deltas = np.diff(closes.astype(float))
    gains = np.maximum(deltas, 0.0)
    losses = np.abs(np.minimum(deltas, 0.0))
    avg_gain = float(np.mean(gains[:period]))
    avg_loss = float(np.mean(losses[:period]))
    if avg_loss < 1e-10:
        rsi[period] = 100.0
    else:
        rsi[period] = 100.0 - 100.0 / (1.0 + avg_gain / avg_loss)
    for i in range(period, len(gains)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period
        if avg_loss < 1e-10:
            rsi[i + 1] = 100.0
        else:
            rsi[i + 1] = 100.0 - 100.0 / (1.0 + avg_gain / avg_loss)
    return rsi


# ── Slope helper ───────────────────────────────────────────────────────────────

def _norm_slope(series: np.ndarray) -> float:
    if len(series) < 2:
        return 0.0
    idx = np.arange(len(series), dtype=float)
    raw_slope, _ = np.polyfit(idx, series.astype(float), 1)
    last_val = float(series[-1])
    return raw_slope / last_val if abs(last_val) > 1e-10 else 0.0


# ── Weekly trend ───────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class _WeeklyTrendDetails:
    """Full output of the weekly-trend computation (Fase B1 instrumentation).

    label: "positive" | "neutral" | "negative" — the classification gate input.
    weekly_strength: up-weeks proxy (0-20); None when < 12 weekly bars.
    ma50w_slope: normalized slope of weekly MA50 over WEEKLY_MA50_SLOPE_LOOKBACK
        weeks; None when there are not enough weekly bars to compute it.
    """
    label: str
    weekly_strength: Optional[float]
    ma50w_slope: Optional[float]


def _weekly_trend(daily_df: pd.DataFrame) -> Tuple[str, float]:
    """Returns (trend_label, weekly_strength_proxy).

    trend_label: "positive" | "neutral" | "negative"
    weekly_strength_proxy: approximation comparable to DECISIONS #11 criterion.
    Thin wrapper over _weekly_trend_details; the classification is unchanged
    (pinned by tests/test_weekly_trend_golden.py).
    """
    details = _weekly_trend_details(daily_df)
    strength = details.weekly_strength if details.weekly_strength is not None else 0.0
    return details.label, strength


def _weekly_trend_details(daily_df: pd.DataFrame) -> _WeeklyTrendDetails:
    weekly = daily_df.resample("W-FRI").agg({"close": "last"}).dropna()
    close_w = weekly["close"].astype(float).values

    if len(close_w) < 12:
        return _WeeklyTrendDetails("neutral", None, None)

    last = float(close_w[-1])

    ma50w = float(np.mean(close_w[-50:])) if len(close_w) >= 50 else None

    # Weekly strength: up-weeks in last 24 weeks (6 months)
    lookback_weeks = min(24, len(close_w) - 1)
    recent = close_w[-(lookback_weeks + 1):]
    up_weeks = sum(1 for i in range(1, len(recent)) if recent[i] > recent[i - 1])
    weekly_strength = up_weeks / lookback_weeks * 20  # scale 0-20

    # MA50 slope over last WEEKLY_MA50_SLOPE_LOOKBACK weeks. The classification
    # treats a non-computable slope as 0.0; the recorded value stays None.
    ma50_slope_computed: Optional[float] = None
    if ma50w is not None and len(close_w) >= 50 + WEEKLY_MA50_SLOPE_LOOKBACK:
        ma50_series = np.array([
            np.mean(close_w[i - 50:i]) for i in range(50, len(close_w) + 1)
        ])
        if len(ma50_series) >= WEEKLY_MA50_SLOPE_LOOKBACK:
            ma50_slope_computed = _norm_slope(ma50_series[-WEEKLY_MA50_SLOPE_LOOKBACK:])
    ma50_slope = ma50_slope_computed if ma50_slope_computed is not None else 0.0

    below_ma50 = ma50w is not None and last < ma50w
    # Structural downtrend: price collapses faster than MA50 can reflect.
    significantly_below_ma50 = (
        ma50w is not None and (last - ma50w) / ma50w < -0.10
    )

    # Clearly negative: >10% below MA50, OR below with negative slope,
    # OR steep downtrend, OR fewer than 30% up-weeks in 24 weeks.
    clearly_negative = (
        significantly_below_ma50
        or (below_ma50 and ma50_slope < -0.001)
        or (ma50_slope < -0.005)
        or (weekly_strength < 6.0)
    )

    if clearly_negative:
        return _WeeklyTrendDetails("negative", weekly_strength, ma50_slope_computed)

    # Clearly positive: above MA50 AND slope positive AND strong up-weeks
    clearly_positive = (
        not below_ma50
        and ma50_slope > 0.001
        and weekly_strength >= 10.0
    )

    if clearly_positive:
        return _WeeklyTrendDetails("positive", weekly_strength, ma50_slope_computed)

    return _WeeklyTrendDetails("neutral", weekly_strength, ma50_slope_computed)


# ── Supports ───────────────────────────────────────────────────────────────────

def _find_nearest_support(
    close: np.ndarray,
) -> Optional[Tuple[float, str, float]]:
    """Find the nearest support below (or very close to) current price.

    Returns (support_level, support_type, distance_pct) or None if none within 5%.
    distance_pct > 0 means price is above support.
    """
    n = len(close)
    last = float(close[-1])

    candidates: List[Tuple[float, str]] = []

    if n >= 50:
        ma50 = float(np.mean(close[-50:]))
        candidates.append((ma50, "MA50"))
    if n >= 200:
        ma200 = float(np.mean(close[-200:]))
        candidates.append((ma200, "MA200"))

    # Swing low: lowest close in the last SWING_LOW_LOOKBACK bars (excluding last bar)
    lookback = min(SWING_LOW_LOOKBACK, n - 1)
    if lookback > 0:
        swing_low = float(np.min(close[-(lookback + 1):-1]))
        candidates.append((swing_low, "swing_low"))

    # Filter: support must be below or equal to last price, within 5%
    valid = [
        (level, stype)
        for level, stype in candidates
        if level < last and (last - level) / last <= SUPPORT_PROXIMITY_MAX
    ]

    if not valid:
        return None

    # Pick the closest (largest level that is still below price)
    best_level, best_type = max(valid, key=lambda x: x[0])
    distance_pct = (last - best_level) / last
    return best_level, best_type, distance_pct


# ── Catalysts ─────────────────────────────────────────────────────────────────

def _detect_rsi_divergence(
    close: np.ndarray,
    rsi_series: np.ndarray,
) -> bool:
    """Bullish RSI divergence: price makes a lower low, RSI makes a higher low.

    Looks for two RSI troughs within the last DIVERGENCE_LOOKBACK bars.
    """
    n = len(close)
    if n < DIVERGENCE_LOOKBACK + 3:
        return False

    window_close = close[-DIVERGENCE_LOOKBACK:]
    window_rsi = rsi_series[-DIVERGENCE_LOOKBACK:]

    if np.any(np.isnan(window_rsi)):
        return False

    # Find RSI troughs: local minima (rsi[i] < rsi[i-1] and rsi[i] < rsi[i+1])
    troughs = [
        i for i in range(1, len(window_rsi) - 1)
        if window_rsi[i] < window_rsi[i - 1] and window_rsi[i] < window_rsi[i + 1]
    ]

    if len(troughs) < 2:
        return False

    # Compare the two most recent troughs
    t1, t2 = troughs[-2], troughs[-1]  # t1 is earlier, t2 is later
    price_lower_low = float(window_close[t2]) < float(window_close[t1])
    rsi_higher_low = float(window_rsi[t2]) > float(window_rsi[t1])

    return price_lower_low and rsi_higher_low


def _detect_reversal_candle(df: pd.DataFrame) -> bool:
    """Detect a bullish reversal candle on the last bar with above-avg volume.

    Checks:
    - Hammer: lower_shadow > 2 * body_size AND close > open
    - Bullish engulfing: close > prev_open AND open < prev_close
    Both require volume > 20-day average.
    """
    if len(df) < 21:
        return False

    o = df["open"].astype(float).values
    h = df["high"].astype(float).values
    l = df["low"].astype(float).values
    c = df["close"].astype(float).values
    v = df["volume"].astype(float).values

    avg_vol_20 = float(np.mean(v[-21:-1]))
    last_vol = float(v[-1])
    if last_vol <= avg_vol_20:
        return False

    last_o, last_h, last_l, last_c = o[-1], h[-1], l[-1], c[-1]
    body_size = abs(last_c - last_o)
    lower_shadow = min(last_o, last_c) - last_l

    # Hammer
    if body_size > 1e-10 and lower_shadow > 2 * body_size and last_c > last_o:
        return True

    # Bullish engulfing
    prev_o, prev_c = o[-2], c[-2]
    if last_c > prev_o and last_o < prev_c:
        return True

    return False


def _detect_ma200_bounce(close: np.ndarray) -> bool:
    """Price within 2% of MA200, or just crossed above it from below in last 3 bars."""
    n = len(close)
    if n < 200:
        return False
    ma200 = float(np.mean(close[-200:]))
    last = float(close[-1])

    # Within 2%
    if abs(last - ma200) / ma200 <= MA200_PROXIMITY:
        return True

    # Crossed above: was below MA200 in any of last 3 prior bars, now above
    if last > ma200:
        for i in range(2, min(4, n)):
            if float(close[-i]) < ma200:
                return True

    return False


# ── ATR (instrumentation only) ────────────────────────────────────────────────

def _compute_atr(
    high: np.ndarray,
    low: np.ndarray,
    close: np.ndarray,
    period: int = ATR_PERIOD,
) -> Optional[float]:
    """Wilder ATR on the last bar, in price units. None if not computable.

    True range needs the previous close, so bar 0 yields no TR. Leading
    non-finite TRs (e.g. NaN rows before the first ffill value) are dropped;
    the ATR is computed on the trailing all-finite run and requires at least
    `period` true ranges.
    """
    h = np.asarray(high, dtype=float)
    l = np.asarray(low, dtype=float)
    c = np.asarray(close, dtype=float)
    if len(c) < period + 1:
        return None
    prev_c = c[:-1]
    tr = np.maximum.reduce([
        h[1:] - l[1:],
        np.abs(h[1:] - prev_c),
        np.abs(l[1:] - prev_c),
    ])
    bad = np.flatnonzero(~np.isfinite(tr))
    if bad.size:
        tr = tr[bad[-1] + 1:]
    if len(tr) < period:
        return None
    atr = float(np.mean(tr[:period]))
    for x in tr[period:]:
        atr = (atr * (period - 1) + float(x)) / period
    return atr if np.isfinite(atr) else None


# ── Volume ratio ──────────────────────────────────────────────────────────────

def _volume_ratio(volume: np.ndarray) -> Optional[float]:
    n = len(volume)
    if n < 20:
        return None
    avg_5 = float(np.mean(volume[-5:]))
    avg_20 = float(np.mean(volume[-20:]))
    if avg_20 < 1e-10:
        return None
    return avg_5 / avg_20


# ── Score ─────────────────────────────────────────────────────────────────────

def _compute_score(
    rsi: float,
    distance_to_support_pct: float,
    catalysts: List[str],
    vol_ratio: float,
) -> float:
    """Reversal score 0-100 per DECISIONS.md #11."""

    # RSI position (0-25)
    if rsi <= 30:
        rsi_pts = 25.0
    elif rsi <= 40:
        rsi_pts = 15.0
    else:
        rsi_pts = 8.0

    # Proximity to support (0-25)
    dist_pct = distance_to_support_pct * 100  # convert to percentage
    if dist_pct <= 1.0:
        prox_pts = 25.0
    elif dist_pct <= 3.0:
        prox_pts = 15.0
    elif dist_pct <= 5.0:
        prox_pts = 8.0
    else:
        prox_pts = 0.0

    # Catalyst quality (0-30, capped)
    cat_pts = 0.0
    for cat in catalysts:
        if "divergence" in cat.lower():
            cat_pts += 30.0
        elif "reversal candle" in cat.lower():
            cat_pts += 25.0
        elif "ma200" in cat.lower():
            cat_pts += 20.0
    cat_pts = min(cat_pts, 30.0)

    # Volume decreasing (0-20)
    if vol_ratio < 0.60:
        vol_pts = 20.0
    elif vol_ratio < 0.80:
        vol_pts = 10.0
    else:
        vol_pts = 0.0

    return min(rsi_pts + prox_pts + cat_pts + vol_pts, 100.0)


# ── Fundamentals gate ─────────────────────────────────────────────────────────

def _fundamentals_ok(bundle: TickerBundle) -> bool:
    """Return False if fundamentals are explicitly deteriorating; True otherwise."""
    if bundle.fundamentals is None:
        # Argentine stocks with no fundamentals: criterion omitted per DECISIONS #11
        if bundle.metadata.asset_type == AssetType.ARGENTINE_STOCK:
            return True
        # CEDEARs with missing fundamentals: treat as non-deteriorating (benefit of doubt)
        return True

    # Import here to avoid circular; FundamentalState is a string enum so compare by value
    try:
        from analysis.filter2_deep_dive.fundamental_quality import compute_fundamental_quality
        state_val = compute_fundamental_quality(bundle).fundamental_state
    except Exception as exc:
        # Fail open (don't discard), but never silently: a bare `except` here hid a
        # wrong import name and turned criterion 6 into a no-op.
        logger.warning(
            "%s: fundamentals scoring failed — %s; criterion 6 skipped",
            bundle.metadata.symbol_ars, exc,
        )
        return True

    return state_val != FundamentalState.DETERIORATING


# ── Per-ticker metrics (shared with near_miss_tracker) ────────────────────────

def _compute_metrics(
    bundle: TickerBundle,
    phantom_days: frozenset = frozenset(),
) -> Optional["_BundleMetrics"]:
    """Compute all technical metrics for a bundle without applying any gates.

    Returns None only if data is insufficient to compute metrics at all
    (missing prices, fetch error, or fewer than MIN_BARS). Gate logic lives
    in _evaluate_bundle and near_miss_tracker.
    """
    symbol = bundle.metadata.symbol_ars

    if bundle.prices_ars is None or bundle.prices_ars.data.empty:
        logger.debug("%s: skipped — no price data", symbol)
        return None

    if bundle.status in (FetchStatus.MISSING, FetchStatus.ERROR):
        logger.debug("%s: skipped — fetch status %s", symbol, bundle.status)
        return None

    df = bundle.prices_ars.data.copy()
    df.columns = [c.lower() for c in df.columns]
    df = df.sort_index()

    for col in ["open", "high", "low", "close", "volume"]:
        if col in df.columns:
            df[col] = df[col].astype(float).ffill()

    if len(df) < MIN_BARS:
        logger.debug("%s: skipped — only %d bars (need %d)", symbol, len(df), MIN_BARS)
        return None

    close = df["close"].values
    entry_price = float(close[-1])

    weekly_trend_label, weekly_strength = _weekly_trend(df)
    rsi = _compute_rsi(close)
    rsi_series = _compute_rsi_series(close)
    vol_ratio = _volume_ratio(df["volume"].values) if "volume" in df.columns else None
    vol_ratio_clean: Optional[float] = None
    clean_calendar = vol_clean_calendar(bundle)
    if "volume" in df.columns:
        try:
            vol_ratio_clean = volume_ratio_clean(df, phantom_days, clean_calendar)
        except Exception as exc:
            logger.warning("%s: vol_ratio_clean failed — %s; recorded as null", symbol, exc)
    adv_ars = compute_adv_ars(df) if "volume" in df.columns else None
    adv_median_ars = compute_adv_median_ars(df) if "volume" in df.columns else None
    support_result = _find_nearest_support(close)

    catalysts: List[str] = []
    if _detect_rsi_divergence(close, rsi_series):
        catalysts.append("RSI bullish divergence")
    if "volume" in df.columns and _detect_reversal_candle(df):
        catalysts.append("Reversal candle in support with volume")
    if _detect_ma200_bounce(close):
        catalysts.append("MA200 bounce/proximity")

    fundamentals_ok = _fundamentals_ok(bundle)

    # Fase B1 instrumentation: recorded only. A failure here must never drop
    # the ticker from the scan, so it degrades to all-None fields (logged).
    invalidation_candidate = (
        support_result[0] * (1.0 - INVALIDATION_BUFFER) if support_result else None
    )
    try:
        instrumentation = compute_price_instrumentation(
            df,
            asset_type=bundle.metadata.asset_type,
            ccl_series=bundle.ccl_series,
            entry_price=entry_price,
            invalidation=invalidation_candidate,
        )
    except Exception as exc:
        logger.warning("%s: instrumentation failed — %s; fields recorded as null", symbol, exc)
        instrumentation = PriceInstrumentation()

    return _BundleMetrics(
        symbol=symbol,
        name=bundle.metadata.name,
        asset_type=bundle.metadata.asset_type.value,
        close=close,
        df=df,
        entry_price_ars=entry_price,
        weekly_trend=weekly_trend_label,
        weekly_strength=weekly_strength,
        rsi=rsi,
        rsi_series=rsi_series,
        vol_ratio=vol_ratio,
        support_result=support_result,
        catalysts=catalysts,
        fundamentals_ok=fundamentals_ok,
        adv_ars=adv_ars,
        instrumentation=instrumentation,
        vol_ratio_clean=vol_ratio_clean,
        vol_clean_calendar=clean_calendar,
        adv_median_ars=adv_median_ars,
    )


# ── Per-ticker evaluation ─────────────────────────────────────────────────────

def _evaluate_bundle(
    bundle: TickerBundle,
    total_capital_ars: Optional[float] = None,
    data_date: Optional[date] = None,
    phantom_days: frozenset = frozenset(),
) -> Optional[ReversalOpportunity]:
    m = _compute_metrics(bundle, phantom_days)
    if m is None:
        return None

    # ── Criterion 1: weekly trend not negative ─────────────────────────────────
    if m.weekly_trend == "negative":
        logger.debug("%s: skipped — weekly trend negative", m.symbol)
        return None

    # ── Criterion 2: RSI in 25-45 range ───────────────────────────────────────
    if m.rsi is None or not (RSI_LOW <= m.rsi <= RSI_HIGH):
        logger.debug(
            "%s: skipped — RSI %.1f outside [%.0f, %.0f]",
            m.symbol, m.rsi or -1, RSI_LOW, RSI_HIGH,
        )
        return None

    # ── Criterion 3: volume decreasing in the decline ─────────────────────────
    if m.vol_ratio is None or m.vol_ratio >= VOL_RATIO_THRESHOLD:
        logger.debug(
            "%s: skipped — vol_ratio %.2f >= %.2f",
            m.symbol, m.vol_ratio or 999, VOL_RATIO_THRESHOLD,
        )
        return None

    # ── Criterion 4: relevant support within 5% ───────────────────────────────
    if m.support_result is None:
        logger.debug("%s: skipped — no support within 5%%", m.symbol)
        return None
    nearest_support, support_type, distance_pct = m.support_result

    # ── Criterion 5: at least one catalyst ────────────────────────────────────
    if not m.catalysts:
        logger.debug("%s: skipped — no catalyst detected", m.symbol)
        return None

    # ── Criterion 6: fundamentals not deteriorating ───────────────────────────
    if not m.fundamentals_ok:
        logger.debug("%s: skipped — fundamentals deteriorating", m.symbol)
        return None

    # ── Criterion 7: liquidity — hard pre-opportunity discard ────────────────
    # Gate uses a fixed ADV floor (ADV_MIN_ARS) so it operates without capital.
    # Fail-open only when adv_ars is None (volume data unavailable). See DECISIONS.md #28.
    liquidity_reason = check_liquidity(m.adv_ars, total_capital_ars)
    if liquidity_reason is not None:
        logger.debug("%s: skipped — %s", m.symbol, liquidity_reason)
        return None

    # ── Score ─────────────────────────────────────────────────────────────────
    score = _compute_score(m.rsi, distance_pct, m.catalysts, m.vol_ratio)

    # ── Invalidation: support minus 1.5% buffer ───────────────────────────────
    invalidation = nearest_support * (1.0 - INVALIDATION_BUFFER)

    # Guardrail: invalidation must always be below entry price. The code
    # invariant (support < close[-1] → invalidation < close[-1]) prevents this
    # under normal conditions, but intraday-snapshot prices or future data
    # changes could break it. Reject rather than publish an inverted signal.
    if invalidation >= m.entry_price_ars:
        logger.error(
            "%s: rejected — invalidation %.2f >= entry_price %.2f "
            "(support %s=%.2f is above current price; possible intraday scan artifact)",
            m.symbol, invalidation, m.entry_price_ars, support_type, nearest_support,
        )
        return None

    rationale = (
        f"{support_type} at {nearest_support:.2f} ARS"
        f" — stop {INVALIDATION_BUFFER:.1%} below ({invalidation:.2f} ARS)"
    )

    opp = ReversalOpportunity(
        symbol=m.symbol,
        name=m.name,
        asset_type=m.asset_type,
        score=round(score, 1),
        rsi_14=round(m.rsi, 1),
        entry_price_ars=round(m.entry_price_ars, 2),
        nearest_support=round(nearest_support, 2),
        nearest_support_type=support_type,
        distance_to_support_pct=round(distance_pct, 4),
        catalyst=m.catalysts,
        volume_ratio=round(m.vol_ratio, 3),
        volume_ratio_clean=(
            round(m.vol_ratio_clean, 3) if m.vol_ratio_clean is not None else None
        ),
        vol_clean_calendar=m.vol_clean_calendar,
        weekly_trend=m.weekly_trend,
        invalidation_level_ars=round(invalidation, 2),
        invalidation_rationale=rationale,
        adv_ars=round(m.adv_ars, 0) if m.adv_ars is not None else None,
        adv_median_ars=round(m.adv_median_ars, 0) if m.adv_median_ars is not None else None,
        instrumentation=m.instrumentation,
    )

    # Informational only: a recently listed CEDEAR has a genuinely short history, so the
    # MA200 (support and catalyst) cannot exist for it. Never gates or scores.
    if len(m.close) < SHORT_HISTORY_BARS:
        opp.warnings.append(
            f"⚠ Historial corto: {len(m.close)} barras (menos de {SHORT_HISTORY_BARS}) — "
            "sin MA200; soporte y catalizadores se limitan a MA50, mínimo reciente y divergencia"
        )

    if bundle.metadata.symbol_underlying:
        result = check_earnings_warning(bundle.metadata.symbol_underlying)
        if result.message:
            opp.warnings.append(result.message)
        opp.earnings_status = result.status.value
        opp.days_to_earnings = result.days_to_earnings
        opp.earnings_calendar_stale = result.calendar_stale
        opp.ex_dividend = check_ex_dividend(
            bundle.metadata.symbol_underlying,
            data_date=data_date,
            market=bundle.metadata.market,
        )
        if opp.ex_dividend.ex_div_source == SOURCE_UNVERIFIED_B3:
            opp.warnings.append("⚠ Ex-dividendo no verificable (subyacente B3)")

    return opp


# ── Main entry point ──────────────────────────────────────────────────────────

def _apply_ex_dividend_gate(opp: ReversalOpportunity, data_date: Optional[date]) -> None:
    """Ex-dividend gate (Decision #41): imminent ex-date whose yield alone can trip the stop.

    Runs after cooldown/open-position suppression and only on opportunities
    still tradeable, so an earlier reason is never overwritten. Reuses the
    existing tradeable=False / suppression_reason path: the report shows
    "NO OPERAR", signal_registry records it without opening a paper position,
    and outcome_tracker skips it. No score or threshold is involved.
    """
    if not opp.tradeable:
        return
    from analysis.reversal.suppression import check_ex_dividend_gate
    reason = check_ex_dividend_gate(
        opp.ex_dividend, opp.instrumentation.stop_dist_pct, data_date,
    )
    if reason is not None:
        opp.tradeable = False
        opp.suppression_reason = reason


def _apply_fundamental_gate(opp: ReversalOpportunity) -> None:
    """Fundamental hard-red-flag gate (Decision #56).

    Same mechanism as the ex-dividend gate: runs only on opportunities still
    tradeable (an earlier reason is never overwritten) and reuses
    tradeable=False / suppression_reason, so the signal is recorded as
    ``suppressed`` and keeps its counterfactual outcome (#45). The dossier
    verdict never vetoes — only its explicit red flags.
    """
    if not opp.tradeable:
        return
    from analysis.reversal.suppression import check_fundamental_gate
    reason = check_fundamental_gate(opp.fundamental_dossier)
    if reason is not None:
        opp.tradeable = False
        opp.suppression_reason = reason


def scan_reversals(
    bundles: List[TickerBundle],
    scan_date: str = "",
    record: bool = True,
    cache: Optional[Cache] = None,
    total_capital_ars: Optional[float] = None,
    positions: Optional[list] = None,
    outcomes: Optional[list] = None,
    data_date: Optional[str] = None,
    ccl_alignment: Optional[dict] = None,
) -> List[ReversalOpportunity]:
    """Scan all bundles for tactical reversal opportunities.

    Runs independently of Filter 1 and Filter 2 — evaluates the full universe
    with its own entry criteria. Returns opportunities sorted by score descending,
    capped at 5 (top-5 by score if more than 5 are detected).

    Suppression (Roadmap Fase 1.2): after the top-5 cap and before recording,
    each opportunity is evaluated against cooldown, open-position awareness
    and per-ticker sizing. Suppressed opportunities are NOT dropped from the
    audit trail — they carry ``tradeable=False`` and a Spanish
    ``suppression_reason`` so the report can visually mark them "no operar".

    When record=True (default):
    - Refreshes outcome assessments for prior pending signals (non-blocking).
    - Records new opportunities to signals.jsonl.
    - Collects and logs near-miss records.
    - Annotates repeated signals in opportunity.warnings.

    positions/outcomes/total_capital_ars are injected for testability; when
    left as None (and record=True) they are loaded from disk at call time.
    total_capital_ars=None skips only the sizing check (Parts A/B still run).

    data_date (Decision #35): date of the last price bar used, stamped on
    signals, near-misses and the regime snapshot. Computed from the bundles
    (run_integrity.compute_data_date) when not given.

    ccl_alignment (Decision #43): per-run CCL alignment record, passed through
    to the regime snapshot. The alignment itself happens before the scan
    (scripts/run_reversals.py); this function never reads it.
    """
    from datetime import date as _date

    if not scan_date:
        scan_date = str(_date.today())

    if record and data_date is None:
        from analysis.reversal.run_integrity import compute_data_date
        _dd = compute_data_date(bundles)
        data_date = _dd.isoformat() if _dd is not None else None

    # ── Refresh prior outcomes (non-blocking) ─────────────────────────────────
    if record:
        from analysis.reversal.outcome_tracker import run_at_scan_start
        run_at_scan_start()
        try:  # outcomes_v2 (P4): fail-open, after v1
            from analysis.reversal.outcomes_v2 import refresh_outcomes_v2
            refresh_outcomes_v2()
        except Exception as exc:
            logger.warning("outcomes_v2: hook failed (%s: %s) — scan continues",
                           type(exc).__name__, exc)

    # ── Evaluate opportunities ────────────────────────────────────────────────
    opportunities: List[ReversalOpportunity] = []
    data_dt = date.fromisoformat(data_date) if data_date else None

    # ── Stale-bundle gate (Decision #57) ──────────────────────────────────────
    # Prices that came from the cache with a last bar older than the run's data_date
    # are never evaluated: neither signals nor near-misses, nor the regime snapshot.
    from analysis.reversal.run_integrity import compute_data_date, stale_bundles_behind
    _stale = stale_bundles_behind(bundles, data_dt or compute_data_date(bundles))
    if _stale:
        _omitted = {sym for sym, _ in _stale}
        logger.warning(
            "scan_reversals: %d bundle(s) STALE omitidos por última barra anterior a la fecha "
            "de datos (#57): %s",
            len(_stale), ", ".join(f"{sym} ({bar})" for sym, bar in _stale[:10])
            + (f" … +{len(_stale) - 10}" if len(_stale) > 10 else ""),
        )
        bundles = [b for b in bundles if b.metadata.symbol_ars not in _omitted]

    phantom_days = compute_phantom_days(bundles)

    for bundle in bundles:
        try:
            opp = _evaluate_bundle(
                bundle, total_capital_ars=total_capital_ars, data_date=data_dt,
                phantom_days=phantom_days,
            )
            if opp is not None:
                opportunities.append(opp)
        except Exception as exc:
            logger.error("Error evaluating %s: %s", bundle.metadata.symbol_ars, exc)

    opportunities.sort(key=lambda x: x.score, reverse=True)

    if len(opportunities) > 5:
        logger.info(
            "scan_reversals: %d signals found, capping at top 5 by score",
            len(opportunities),
        )
        opportunities = opportunities[:5]

    # ── Deduplication warnings ────────────────────────────────────────────────
    if record:
        from analysis.reversal.signal_registry import check_recent
        for opp in opportunities:
            prior_date = check_recent(opp.symbol, scan_date, opp.entry_price_ars)
            if prior_date:
                opp.warnings.append(
                    f"🔁 Señal repetida: {opp.symbol} publicado el {prior_date}"
                    f" — precio sin movimiento significativo"
                )

    # ── Suppression: cooldown → open position → per-ticker sizing ─────────────
    # Runs on every scan (even when record=False) so tradeable/suppression_reason
    # are always populated on returned opportunities. Data sources default to the
    # canonical on-disk stores when not injected.
    from analysis.reversal.suppression import evaluate_suppressions
    if positions is None:
        from data.positions_log import load_positions
        try:
            positions = load_positions()
        except Exception as exc:
            logger.warning("scan_reversals: positions_log load failed — %s; treating as empty", exc)
            positions = []
    if outcomes is None:
        from analysis.reversal.outcome_tracker import _load_outcomes
        try:
            outcomes = list(_load_outcomes().values())
        except Exception as exc:
            logger.warning("scan_reversals: outcomes load failed — %s; treating as empty", exc)
            outcomes = []
    for opp in opportunities:
        result = evaluate_suppressions(
            symbol=opp.symbol,
            scan_date=scan_date,
            entry_price_ars=opp.entry_price_ars,
            outcomes=outcomes,
            positions=positions,
        )
        opp.tradeable = result.tradeable
        opp.suppression_reason = result.reason
        opp.is_scale_in = result.is_scale_in
        opp.existing_position = result.existing_position
        _apply_ex_dividend_gate(opp, data_dt)
        if not opp.tradeable:
            logger.info(
                "scan_reversals: %s suprimido (tradeable=false) — %s",
                opp.symbol, opp.suppression_reason,
            )
        elif result.is_scale_in:
            logger.info(
                "scan_reversals: %s marcado como scale-in (posición previa en cartera)",
                opp.symbol,
            )

    # ── News check enrichment (best-effort, post-cap, pre-record) ────────────
    # Runs ONLY on the 0-5 published opportunities — never on the full universe.
    # Decision #24: single-stage, warning-only (never a veto).
    if record and opportunities:
        if cache is not None:
            from analysis.reversal.news_check import fetch_news_context
            bundle_map = {b.metadata.symbol_ars: b for b in bundles}
            for opp in opportunities:
                bundle = bundle_map.get(opp.symbol)
                try:
                    result = fetch_news_context(bundle, cache) if bundle else None
                    if result:
                        opp.warnings.extend(result.warnings)
                        opp.news_check = result
                except Exception as exc:
                    logger.warning(
                        "scan_reversals: news check %s failed — %s", opp.symbol, exc
                    )
                    opp.warnings.append(
                        "⚠ NEWS [UNVERIFIED]: no se pudo verificar contexto de noticias"
                    )
        else:
            logger.warning(
                "scan_reversals: cache=None — news check omitido para todas las oportunidades"
            )
            for opp in opportunities:
                opp.warnings.append(
                    "⚠ NEWS [UNVERIFIED]: no se pudo verificar contexto de noticias (cache no disponible)"
                )

    # ── Analyst revision enrichment (best-effort, post-cap, pre-record) ───────
    # Runs ONLY on the 0-5 published opportunities — never on the full universe.
    # Failure of this block does not affect signal recording.
    # Also runs in dry-run (record=False): yfinance only, writes nothing, and the
    # dossier below needs the trend to show the same ratings as an official run.
    _analyst_enrichments: dict = {}
    if opportunities:
        from analysis.reversal.analyst_revision import fetch_revisions
        try:
            _analyst_enrichments = fetch_revisions(opportunities, bundles)
        except Exception as exc:
            logger.warning("scan_reversals: analyst revision enrichment failed — %s", exc)

    # ── Fundamental dossier (Decision #56) ────────────────────────────────────
    # Best-effort, post-cap, pre-record. Structured data only (no LLM). The verdict
    # is informational; only hard red flags veto, and only on still-tradeable
    # opportunities. Failure here never blocks signal recording. Runs in dry-run too
    # (no LLM cost, nothing is written) so a preview shows the verdict and the veto.
    if opportunities:
        try:
            from analysis.reversal.fundamental_dossier import DossierTarget, build_dossiers
            _bundle_by_symbol = {b.metadata.symbol_ars: b for b in bundles}
            _targets = []
            for opp in opportunities:
                _b = _bundle_by_symbol.get(opp.symbol)
                _targets.append(DossierTarget(
                    symbol_ars=opp.symbol,
                    symbol_underlying=_b.metadata.symbol_underlying if _b else None,
                    bundle=_b,
                    analyst_trend=(_analyst_enrichments.get(opp.symbol) or {}).get("trend"),
                    earnings_status=opp.earnings_status,
                    days_to_earnings=opp.days_to_earnings,
                ))
            _dossiers = build_dossiers(_targets, cache)
            for opp in opportunities:
                opp.fundamental_dossier = _dossiers.get(opp.symbol)
                _apply_fundamental_gate(opp)
                if opp.fundamental_dossier is not None and opp.fundamental_dossier.red_flags:
                    logger.info(
                        "scan_reversals: %s — bandera fundamental dura (tradeable=%s)",
                        opp.symbol, opp.tradeable,
                    )
        except Exception as exc:
            logger.warning("scan_reversals: fundamental dossier failed — %s", exc)

    # ── Qualitative dossier (Decision #58) ────────────────────────────────────
    # Phase 2: guidance, reaction narrative and legal/regulatory risk from a web search,
    # graded by severity and accepted only with a citation. Paid (one call per candidate),
    # so it runs like the news check: official runs with a cache only, never in dry-run.
    # Informational: it refreshes the verdict but never vetoes. Failure here is silent.
    if record and opportunities and cache is not None:
        try:
            from analysis.reversal.qualitative_dossier import (
                QualTarget, analyze_all, apply_to_dossier,
            )
            _qb = {b.metadata.symbol_ars: b for b in bundles}
            _qual_targets = [
                QualTarget(opp.symbol, opp.name, _qb[opp.symbol].metadata.symbol_underlying)
                for opp in opportunities
                if opp.fundamental_dossier is not None and opp.symbol in _qb
            ]
            for _sym, _qual in analyze_all(_qual_targets, cache).items():
                _opp = next(o for o in opportunities if o.symbol == _sym)
                apply_to_dossier(_opp.fundamental_dossier, _qual)
                logger.info(
                    "dossier-qual: %s → %s %s%s", _sym, _opp.fundamental_dossier.verdict,
                    " ".join(f"{f.dimension}={f.rating}" for f in _qual.findings) or "sin hallazgos",
                    f" (error: {_qual.error})" if _qual.error else "",
                )
        except Exception as exc:
            logger.warning("scan_reversals: qualitative dossier failed — %s", exc)

    # ── FX context enrichment (Decision #31 / Roadmap Fase A2) ────────────────
    # Best-effort, post-cap, pre-record. Applies to CEDEAR opportunities only;
    # argentine stocks are silently absent from the enrichment map. Failure of
    # this block does not affect signal recording.
    _fx_enrichments: dict = {}
    if record and opportunities:
        from analysis.reversal.fx_context import build_fx_enrichments
        try:
            _bundle_map = {b.metadata.symbol_ars: b for b in bundles}
            _fx_enrichments = build_fx_enrichments(_bundle_map, opportunities)
        except Exception as exc:
            logger.warning("scan_reversals: FX context enrichment failed — %s", exc)

    # ── Record signals ────────────────────────────────────────────────────────
    if record:
        from analysis.reversal.signal_registry import record_signals
        try:
            record_signals(
                opportunities,
                scan_date,
                enrichments=_analyst_enrichments,
                fx_enrichments=_fx_enrichments,
                data_date=data_date,
            )
        except Exception as exc:
            logger.warning("scan_reversals: failed to record signals — %s", exc)

    # ── Regime snapshot (Decision #31 / Roadmap Fase A3) ──────────────────────
    # Fires on every scan with record=True — including runs with zero
    # opportunities — except failed fetches (n_ma200_eligible=0), which
    # append_snapshot refuses to persist (Decision #35). Phase B needs the regime record for those runs to
    # correlate "adverse regime" ↔ "no signals". Best-effort: failure here
    # does not affect signal or near-miss recording.
    if record:
        from analysis.reversal.regime_snapshot import (
            append_snapshot,
            compute_snapshot,
        )
        try:
            _snapshot = compute_snapshot(
                bundles, scan_date, len(opportunities), data_date=data_date,
                ccl_alignment=ccl_alignment,
            )
            append_snapshot(_snapshot)
        except Exception as exc:
            logger.warning("scan_reversals: regime snapshot failed — %s", exc)

    # ── Near-miss tracking ────────────────────────────────────────────────────
    if record:
        from analysis.reversal.near_miss_tracker import collect_near_misses, record_near_misses
        try:
            near_misses = collect_near_misses(bundles, scan_date, phantom_days)
            # Analyst enrichment for near-misses: inner try/except so that an
            # enrichment failure never prevents near_miss recording from running.
            nm_enrichments: dict = {}
            if near_misses:
                from analysis.reversal.analyst_revision import fetch_revisions_for_symbols
                underlying_map = {
                    b.metadata.symbol_ars: b.metadata.symbol_underlying
                    for b in bundles
                }
                pairs = [
                    (nm.symbol, underlying_map.get(nm.symbol))
                    for nm in near_misses
                ]
                try:
                    nm_enrichments = fetch_revisions_for_symbols(pairs)
                except Exception as exc:
                    logger.warning(
                        "scan_reversals: near-miss analyst enrichment failed — %s", exc
                    )
            # Fundamental dossier for near-misses (Decision #56): recorded only, never
            # vetoes. It exists to grow the calibration sample for the verdict.
            nm_dossiers: dict = {}
            if near_misses:
                try:
                    from analysis.reversal.fundamental_dossier import DossierTarget, build_dossiers
                    _nm_bundles = {b.metadata.symbol_ars: b for b in bundles}
                    _nm_targets = [
                        DossierTarget(
                            symbol_ars=nm.symbol,
                            symbol_underlying=(
                                _nm_bundles[nm.symbol].metadata.symbol_underlying
                                if nm.symbol in _nm_bundles else None
                            ),
                            bundle=_nm_bundles.get(nm.symbol),
                            analyst_trend=(nm_enrichments.get(nm.symbol) or {}).get("trend"),
                        )
                        for nm in near_misses
                    ]
                    nm_dossiers = build_dossiers(_nm_targets, cache)
                except Exception as exc:
                    logger.warning("scan_reversals: near-miss dossier failed — %s", exc)
            record_near_misses(
                near_misses, scan_date, enrichments=nm_enrichments, data_date=data_date,
                dossiers=nm_dossiers,
            )
        except Exception as exc:
            logger.warning("scan_reversals: failed to record near-misses — %s", exc)

    return opportunities
