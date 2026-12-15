"""Thresholds for the fundamental dossier (DECISIONS.md #56).

Every constant here is CALIBRACIÓN PENDIENTE: none has been fitted against
outcomes. They exist so the dossier produces a readable verdict from day one;
the values are meant to be moved by the user while watching the system run,
not defended. A number change does not need a DECISIONS entry — a change in
*what* is evaluated or *how* does.

Criterion trace: CRITERIOS_INVERSION.md, Filtro 2, técnica 2 (fundamentals como
filtro de calidad, no como señal de entrada) and Filtro 1 (descarte rápido por
earnings en caída / deuda impagable).
"""

from __future__ import annotations

# ── Earnings surprise (EPS actual vs consensus, in %) ─────────────────────────
SURPRISE_BEAT_PCT: float = 2.0        # >= this is a beat
SURPRISE_MISS_PCT: float = -2.0       # <= this is a miss
SURPRISE_HARD_MISS_PCT: float = -10.0  # <= this feeds the hard red flag
SURPRISE_LOOKBACK: int = 4            # quarters used for the beat/miss count
SURPRISE_MIN_QUARTERS: int = 3        # fewer reported quarters → unknown for the streak

# ── Market reaction to the last report (close-to-close, in %) ─────────────────
REACTION_POSITIVE_PCT: float = 2.0
REACTION_NEGATIVE_PCT: float = -4.0
REACTION_MAX_AGE_DAYS: int = 60       # an older report says little about today → unknown

# ── Cash and leverage ─────────────────────────────────────────────────────────
LEVERAGE_OK_ND_EBITDA: float = 2.0        # net debt / TTM EBITDA at or below → healthy
LEVERAGE_STRESS_ND_EBITDA: float = 2.0    # above this with negative FCF → negative (burning cash on debt)
COVERAGE_STRESS: float = 2.0              # TTM operating income / interest below → negative

# ── Hard red flags (the only dossier output that can veto — see #56) ──────────
HARD_FLAG_REPORT_MAX_AGE_DAYS: int = 30   # the miss + sell-off must be recent
HARD_FLAG_COVERAGE: float = 1.5           # interest coverage below, with FCF < 0
HARD_FLAG_ND_EBITDA: float = 6.0          # net debt / EBITDA above, with FCF < 0

# ── Verdict aggregation ───────────────────────────────────────────────────────
VERDICT_MIN_KNOWN_DIMENSIONS: int = 3     # fewer known dimensions → NO_VERIFICADO
VERDICT_SOLID_MIN_POSITIVE: int = 2       # SÓLIDO: 0 negatives and at least this many positives
VERDICT_WEAK_MIN_NEGATIVE: int = 2        # DÉBIL: this many negatives (or 1 with 0 positives)

# ── Qualitative layer (phase 2, DECISIONS #58) ────────────────────────────────
QUAL_MAX_AGE_DAYS: int = 120              # a finding whose newest date is older is stale → unknown

# ── Fetch ─────────────────────────────────────────────────────────────────────
DOSSIER_CACHE_TTL_DAYS: int = 1           # same-day freshness, like the news check
DOSSIER_MAX_WORKERS: int = 4
DOSSIER_TOTAL_BUDGET_SEC: float = 90.0    # wall-clock cap per batch; the rest stays unknown
DOSSIER_VERSION: str = "2026-12-v1"       # bump on any change to what is rated or how
