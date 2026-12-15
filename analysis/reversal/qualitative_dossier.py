"""Fundamental dossier — phase 2: qualitative layer via web search (DECISIONS.md #58).

Phase 1 (fundamental_dossier.py) rates numbers. This layer reads what numbers cannot
say, from the company's last earnings coverage and the last 30 days of news:

    guidance           raised / maintained / cut
    reaction_narrative why the stock moved after the last report (capex, FCF, debt ...)
    legal_regulatory   material litigation, regulatory action or management change

Design rules:
  * Severity, not presence. The existing news check flags 19 of 22 candidates (86 %),
    so "found something" carries no information. Here the model must grade a finding as
    material (cut / negative / material) or not, and the default answer is ``none_found``.
  * Grounding. A finding other than ``none_found`` counts only if it is verifiably backed:
    either a web-search citation is attached to the text that states it, or the page URL the
    model names for it is one the search actually returned. Otherwise it is rated ``unknown``
    (the rule #39 left pending until n >= 20, now met). Citations alone are not enough: the
    API attaches them only in some answers (the same ORCL prompt gave cited fragments in one
    run and a single uncited block in the next), so the URL check is what makes the rule
    reliable.
  * Informational only. These dimensions feed the verdict but never veto; only the hard
    red flags of phase 1 can (#56).
  * Fail-open. Any API error, refusal, malformed answer or missing citation yields
    ``unknown`` — never an exception and never a veto.

Runs only on the 0-5 published candidates (cost), cached one day per ticker.
"""

from __future__ import annotations

import hashlib
import logging
import re
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Dict, List, Optional, Sequence, Tuple

from analysis.reversal.dossier_thresholds import QUAL_MAX_AGE_DAYS
from analysis.reversal.fundamental_dossier import (
    NEGATIVE,
    NEUTRAL,
    POSITIVE,
    UNKNOWN,
    DossierDimension,
)

logger = logging.getLogger(__name__)

# ── Constants ─────────────────────────────────────────────────────────────────

QUAL_MODEL = "claude-sonnet-5-5"
QUAL_PROMPT_VERSION = "2026-12-q2"   # bump on any change to the prompt or the parsing rules
QUAL_MAX_SEARCHES = 5
QUAL_MAX_TOKENS = 4096
QUAL_MAX_CONTINUATIONS = 3           # pause_turn resumes per ticker
QUAL_CACHE_TTL_DAYS = 1
QUAL_CACHE_STAGE = "dossier_qual"

DIM_GUIDANCE = "guidance"
DIM_REACTION = "reaction_narrative"
DIM_LEGAL = "legal_regulatory"
QUAL_DIMENSIONS: Tuple[str, ...] = (DIM_GUIDANCE, DIM_REACTION, DIM_LEGAL)

# field name in the answer → (dimension, label → rating)
_FIELDS: Dict[str, Tuple[str, Dict[str, str]]] = {
    "GUIDANCE": (DIM_GUIDANCE, {"raised": POSITIVE, "maintained": NEUTRAL, "cut": NEGATIVE}),
    "REACTION": (DIM_REACTION, {"positive": POSITIVE, "mixed": NEUTRAL, "negative": NEGATIVE}),
    "LEGAL_REG": (DIM_LEGAL, {"material": NEGATIVE}),
}
_NONE = "none_found"

# A label other than none_found whose own first sentence admits nothing was found
# (WFC 2026-12-15: "REACTION: mixed | I found no coverage of the immediate move ...").
_ADMITS_NOTHING = re.compile(
    r"^\s*(i\s+(found\s+no|could\s+not\s+find|did\s+not\s+find|couldn't\s+find)|no\s+(coverage|material|evidence)|nothing\b)",
    re.IGNORECASE,
)


# ── Types ─────────────────────────────────────────────────────────────────────

@dataclass
class QualFinding:
    dimension: str
    label: str                     # as answered (lower-case), "" when the line was missing
    detail: str = ""
    source: str = ""
    n_citations: int = 0           # citations attached to the text that states it
    urls: List[str] = field(default_factory=list)
    url: str = ""                  # page URL the model named for it
    grounding: str = "none"        # "citation" | "url" | "none"
    rating: str = UNKNOWN
    note: str = ""                 # why a finding was downgraded to unknown, if it was

    def to_record(self) -> Dict[str, Any]:
        return {
            "dimension": self.dimension, "label": self.label, "rating": self.rating,
            "detail": self.detail, "source": self.source,
            "n_citations": self.n_citations, "urls": list(self.urls), "url": self.url,
            "grounding": self.grounding, "note": self.note,
        }


@dataclass
class QualResult:
    findings: List[QualFinding] = field(default_factory=list)
    model: str = QUAL_MODEL
    prompt_version: str = QUAL_PROMPT_VERSION
    from_cache: bool = False
    web_search_requests: Optional[int] = None
    stop_reason: Optional[str] = None
    error: Optional[str] = None    # set when the call failed or the answer was unusable

    def dimensions(self) -> List[DossierDimension]:
        """The three qualitative dimensions, in fixed order (unknown when absent)."""
        by_dim = {f.dimension: f for f in self.findings}
        out = []
        for name in QUAL_DIMENSIONS:
            f = by_dim.get(name)
            if f is None:
                out.append(DossierDimension(name, UNKNOWN, self.error or "sin respuesta"))
            else:
                out.append(DossierDimension(name, f.rating, f.detail or f.note))
        return out

    def to_record(self) -> Dict[str, Any]:
        return {
            "model": self.model, "prompt_version": self.prompt_version,
            "from_cache": self.from_cache, "web_search_requests": self.web_search_requests,
            "stop_reason": self.stop_reason, "error": self.error,
            "findings": [f.to_record() for f in self.findings],
        }


# ── Prompt ────────────────────────────────────────────────────────────────────

def build_prompt(name: str, ticker: str, today: date) -> str:
    return (
        f"You are assessing whether the BUSINESS backs a short-term mean-reversion trade "
        f"(hold of about 6.5 trading days) on {name} ({ticker}). The stock is oversold; the "
        "question is whether fundamentals support a bounce or the decline has a fundamental cause.\n\n"
        f"Today is {today.isoformat()}. Search the web for the company's most recent quarterly "
        "earnings report and the coverage of it, and for material news from the last 30 days. "
        "Ignore anything dated after today.\n\n"
        "Answer with EXACTLY these three lines and nothing else:\n"
        "GUIDANCE: <raised|maintained|cut|none_found> | <one sentence with the key figure> | <source, date> | <page URL>\n"
        "REACTION: <positive|negative|mixed|none_found> | <one sentence: why the stock moved after the "
        "last report (capex, free cash flow, margins, debt, guidance...)> | <source, date> | <page URL>\n"
        "LEGAL_REG: <material|none_found> | <one sentence> | <source, date> | <page URL>\n\n"
        "Rules:\n"
        "- GUIDANCE is the company's own forward guidance, given with the last report or in the last 30 days.\n"
        "- Use cut / negative / material only when the item is material to revenue, earnings or cash flow. "
        "Minor items are maintained / none_found.\n"
        "- Every answer other than none_found must name its source and date and give the full URL of a page "
        "that your search returned and that supports it. If you cannot, answer none_found.\n"
        "- Do not add any other text."
    )


# ── Parsing and grounding (pure) ──────────────────────────────────────────────

_LINE_RE = re.compile(r"^\s*(GUIDANCE|REACTION|LEGAL_REG)\s*:\s*(.+?)\s*$", re.IGNORECASE | re.MULTILINE)


def collect_text_spans(
    blocks: Sequence[Any],
) -> Tuple[str, List[Tuple[int, int, List[str]]]]:
    """Concatenate the text blocks of a response and remember each block's citations.

    Returns ``(full_text, [(start, end, [url, ...]), ...])``. Blocks are read with
    getattr so a missing field never raises; only citations that carry a URL count.
    """
    text = ""
    spans: List[Tuple[int, int, List[str]]] = []
    for block in blocks:
        if getattr(block, "type", None) != "text":
            continue
        chunk = getattr(block, "text", "") or ""
        urls = [
            u for u in (getattr(c, "url", None) for c in (getattr(block, "citations", None) or []))
            if isinstance(u, str) and u
        ]
        spans.append((len(text), len(text) + len(chunk), urls))
        text += chunk
    return text, spans


def collect_retrieved_urls(blocks: Sequence[Any]) -> List[str]:
    """URLs of every page the web search returned, in order, deduplicated."""
    out: List[str] = []
    for block in blocks:
        if getattr(block, "type", None) != "web_search_tool_result":
            continue
        content = getattr(block, "content", None)
        if not isinstance(content, (list, tuple)):      # error shape: a single error object
            continue
        for item in content:
            u = getattr(item, "url", None)
            if isinstance(u, str) and u and u not in out:
                out.append(u)
    return out


def _urls_for_span(spans: Sequence[Tuple[int, int, List[str]]], start: int, end: int) -> List[str]:
    urls: List[str] = []
    for s, e, block_urls in spans:
        if s < end and e > start:                      # the block overlaps the line
            urls.extend(u for u in block_urls if u not in urls)
    return urls


_URL_RE = re.compile(r"https?://[^\s|<>\)\]]+", re.IGNORECASE)


def _split_answer(rest: str) -> Tuple[str, str, str, str]:
    """``"cut | detail | source, date | URL"`` → (label, detail, source, url). Missing parts are ''."""
    m = _URL_RE.search(rest)
    url = m.group(0).rstrip(".,;") if m else ""
    if m:
        rest = rest[: m.start()] + rest[m.end():]
    parts = [p.strip(" <>") for p in rest.split("|")]
    label = parts[0].lower().strip(" .<>*`")
    detail = parts[1] if len(parts) > 1 else ""
    source = " | ".join(p for p in parts[2:] if p)
    return label, detail, source, url


def _norm_url(url: str) -> str:
    u = re.sub(r"^https?://(www\.)?", "", url.strip().lower())
    return u.split("#")[0].rstrip("/")


def url_was_retrieved(url: str, retrieved: Sequence[str]) -> bool:
    """True when ``url`` names a page the search returned.

    Exact match after normalisation, or the named URL is a prefix of a retrieved one (models
    sometimes truncate long links). A bare domain never matches: it must carry a path, so a
    real site name cannot vouch for an invented claim.
    """
    n = _norm_url(url)
    if "/" not in n or len(n) < 20:
        return False
    return any(_norm_url(r) == n or _norm_url(r).startswith(n) for r in retrieved)


def parse_findings(
    text: str,
    spans: Sequence[Tuple[int, int, List[str]]],
    today: date,
    retrieved_urls: Sequence[str] = (),
) -> List[QualFinding]:
    """One finding per recognised line; applies the grounding and date rules.

    A line is **grounded** when a citation is attached to the text that states it, or when
    the URL it names is one of ``retrieved_urls`` (pages the search returned). A
    non-``none_found`` answer that is not grounded, is missing its source, carries a future
    date, or whose newest date is older than QUAL_MAX_AGE_DAYS is rated ``unknown`` with the
    reason in ``note`` — it is never trusted.
    """
    from analysis.reversal.news_check import _extract_dates

    findings: Dict[str, QualFinding] = {}
    for m in _LINE_RE.finditer(text):
        key = m.group(1).upper()
        dimension, labels = _FIELDS[key]
        if dimension in findings:                      # first occurrence wins
            continue
        label, detail, source, url = _split_answer(m.group(2))
        urls = _urls_for_span(spans, m.start(), m.end())
        grounding = "citation" if urls else ("url" if url and url_was_retrieved(url, retrieved_urls) else "none")
        f = QualFinding(dimension=dimension, label=label, detail=detail, source=source,
                        n_citations=len(urls), urls=urls, url=url, grounding=grounding)
        if label == _NONE:
            f.rating = UNKNOWN
            f.note = "sin hallazgos"
        elif label not in labels:
            f.note = f"respuesta no reconocida: '{label}'"
        elif _ADMITS_NOTHING.match(detail):
            f.note = "el detalle admite que no encontró nada"
        elif not source:
            f.note = "sin fuente"
        elif grounding == "none":
            f.note = (
                "la URL no figura entre las páginas que devolvió la búsqueda" if url
                else "sin cita ni URL que lo respalde"
            )
        else:
            dates = _extract_dates(f"{detail} {source}")
            if any(d > today for d in dates):
                f.note = "fecha futura"
            elif dates and (today - max(dates)).days > QUAL_MAX_AGE_DAYS:
                f.note = f"hallazgo viejo (>{QUAL_MAX_AGE_DAYS} días)"
            else:
                f.rating = labels[label]
        findings[dimension] = f
    return [findings[d] for d in QUAL_DIMENSIONS if d in findings]


def result_from_text(
    text: str, spans: Sequence[Tuple[int, int, List[str]]], today: date,
    *, web_search_requests: Optional[int] = None, stop_reason: Optional[str] = None,
    retrieved_urls: Sequence[str] = (),
) -> QualResult:
    findings = parse_findings(text, spans, today, retrieved_urls)
    res = QualResult(findings=findings, web_search_requests=web_search_requests, stop_reason=stop_reason)
    if not findings:
        res.error = "respuesta sin el formato esperado"
    return res


def cache_key(ticker: str, today: date) -> str:
    raw = f"{QUAL_CACHE_STAGE}:{QUAL_MODEL}:{QUAL_PROMPT_VERSION}:{ticker}:{today.isoformat()}"
    return hashlib.md5(raw.encode()).hexdigest()


# ── Model call ────────────────────────────────────────────────────────────────

# Basic web search at low effort: ~6 s per ticker. The dynamic-filtering variant
# (web_search_20260209) took more than 5 minutes on the same prompt (2026-12-15).
QUAL_SEARCH_TOOL = "web_search_20250305"
QUAL_EFFORT = "low"
QUAL_TIMEOUT_SEC = 90.0
QUAL_FALLBACK_BETA = "server-side-fallback-2026-07-01"


def _create_message(client: Any, messages: List[dict]) -> Any:
    """One Messages call with web search. Opts into the server-side refusal fallback."""
    import anthropic

    kwargs = dict(
        model=QUAL_MODEL,
        max_tokens=QUAL_MAX_TOKENS,
        tools=[{"type": QUAL_SEARCH_TOOL, "name": "web_search", "max_uses": QUAL_MAX_SEARCHES}],
        output_config={"effort": QUAL_EFFORT},
        messages=messages,
    )
    try:
        return client.beta.messages.create(betas=[QUAL_FALLBACK_BETA], fallbacks="default", **kwargs)
    except anthropic.BadRequestError as exc:
        if "credit" in str(exc).lower():
            raise
        logger.warning("dossier-qual: fallbacks request rejected (%s) — retrying without it", exc)
        return client.messages.create(**kwargs)


def _call_model(
    prompt: str,
) -> Optional[Tuple[str, List[Tuple[int, int, List[str]]], Optional[int], Optional[str], List[str]]]:
    """Run the search and return ``(text, spans, web_search_requests, stop_reason, retrieved_urls)``.

    Resumes ``pause_turn`` up to QUAL_MAX_CONTINUATIONS times. None on any failure
    (logged, never raised). A refusal or a truncated answer returns the stop reason with
    empty text so the caller can report why.
    """
    import anthropic

    try:
        client = anthropic.Anthropic(timeout=QUAL_TIMEOUT_SEC, max_retries=1)
        messages: List[dict] = [{"role": "user", "content": prompt}]
        response = _create_message(client, messages)
        for _ in range(QUAL_MAX_CONTINUATIONS):
            if getattr(response, "stop_reason", None) != "pause_turn":
                break
            messages = messages + [{"role": "assistant", "content": response.content}]
            response = _create_message(client, messages)
    except anthropic.BadRequestError as exc:
        level = logger.error if "credit" in str(exc).lower() else logger.warning
        level("dossier-qual: BadRequest — %s", exc)
        return None
    except Exception as exc:
        logger.warning("dossier-qual: API call failed — %s: %s", type(exc).__name__, exc)
        return None

    stop = getattr(response, "stop_reason", None)
    content = getattr(response, "content", None) or []
    text, spans = collect_text_spans(content)
    retrieved = collect_retrieved_urls(content)
    st = getattr(getattr(response, "usage", None), "server_tool_use", None)
    n = getattr(st, "web_search_requests", None)
    return text, spans, (n if isinstance(n, int) and not isinstance(n, bool) else None), stop, retrieved


# ── Orchestration ─────────────────────────────────────────────────────────────

@dataclass
class QualTarget:
    symbol_ars: str
    name: str
    symbol_underlying: Optional[str]


def analyze(target: QualTarget, cache: Optional[Any], today: date) -> QualResult:
    """Qualitative read of one candidate. Cached one day; never raises."""
    ticker = target.symbol_underlying or target.symbol_ars.replace(".BA", "")
    key = cache_key(ticker, today)
    try:
        if cache is not None and cache.news_is_fresh(key, QUAL_CACHE_TTL_DAYS):
            cached = cache.load_news(key)
            if cached and cached.get("text"):
                spans = [(int(s), int(e), list(u)) for s, e, u in cached.get("spans", [])]
                res = result_from_text(cached["text"], spans, today,
                                       web_search_requests=cached.get("web_search_requests"),
                                       stop_reason=cached.get("stop_reason"),
                                       retrieved_urls=cached.get("retrieved_urls") or [])
                res.from_cache = True
                return res

        out = _call_model(build_prompt(target.name, ticker, today))
        if out is None:
            return QualResult(error="error de API")
        text, spans, n_search, stop, retrieved = out
        if stop == "refusal":
            return QualResult(error="el modelo rechazó la consulta", stop_reason=stop)
        if stop == "max_tokens" or not text.strip():
            return QualResult(error="respuesta vacía o truncada", stop_reason=stop,
                              web_search_requests=n_search)
        res = result_from_text(text, spans, today, web_search_requests=n_search, stop_reason=stop,
                               retrieved_urls=retrieved)
        if cache is not None and res.findings:     # never cache unusable answers (#14)
            cache.save_news(key, {
                "stage": QUAL_CACHE_STAGE, "ticker": ticker, "cached_at": today.isoformat(),
                "text": text, "spans": [[s, e, u] for s, e, u in spans],
                "web_search_requests": n_search, "stop_reason": stop, "retrieved_urls": retrieved,
            })
        return res
    except Exception as exc:
        logger.warning("dossier-qual: %s failed — %s", target.symbol_ars, exc)
        return QualResult(error="error inesperado")


def analyze_all(
    targets: Sequence[QualTarget], cache: Optional[Any], today: Optional[date] = None,
    *, max_workers: int = 5, budget_sec: float = 150.0,
) -> Dict[str, QualResult]:
    """Run ``analyze`` for every target in parallel under a wall-clock budget."""
    from concurrent.futures import ThreadPoolExecutor, wait

    today = today or date.today()
    if not targets:
        return {}
    results: Dict[str, QualResult] = {t.symbol_ars: QualResult(error="no completó a tiempo") for t in targets}
    executor = ThreadPoolExecutor(max_workers=max(1, min(max_workers, len(targets))))
    try:
        futures = {executor.submit(analyze, t, cache, today): t.symbol_ars for t in targets}
        done, not_done = wait(futures, timeout=budget_sec)
        for fut in done:
            try:
                results[futures[fut]] = fut.result()
            except Exception as exc:
                logger.warning("dossier-qual: %s failed — %s", futures[fut], exc)
        if not_done:
            logger.warning("dossier-qual: %d/%d not finished within %.0fs", len(not_done), len(targets), budget_sec)
    finally:
        executor.shutdown(wait=False, cancel_futures=True)
    return results


def apply_to_dossier(dossier: Any, qual: QualResult) -> None:
    """Append the three qualitative dimensions to a phase-1 dossier and refresh its verdict.

    The red flags are untouched: qualitative findings never veto (DECISIONS #58).
    """
    from analysis.reversal.fundamental_dossier import compute_verdict

    dossier.dimensions = [d for d in dossier.dimensions if d.name not in QUAL_DIMENSIONS] + qual.dimensions()
    dossier.verdict = compute_verdict(dossier.dimensions, has_raw=getattr(dossier, "has_raw", True))
    dossier.qualitative = qual.to_record()
