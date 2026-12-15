"""Tests for the qualitative dossier layer (Decision #58) — offline, the API is never reached."""

from __future__ import annotations

import json
from datetime import date
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

import analysis.reversal.qualitative_dossier as qd
from analysis.reversal.fundamental_dossier import (
    NEGATIVE,
    NEUTRAL,
    POSITIVE,
    UNKNOWN,
    DossierDimension,
    FundamentalDossier,
)
from analysis.reversal.qualitative_dossier import (
    DIM_GUIDANCE,
    DIM_LEGAL,
    DIM_REACTION,
    QualResult,
    QualTarget,
    analyze,
    analyze_all,
    apply_to_dossier,
    collect_text_spans,
    parse_findings,
)

TODAY = date(2026, 12, 15)
_REAL_CALL_MODEL = qd._call_model   # captured before conftest's autouse patch replaces it


def _blk(text, urls=()):
    return SimpleNamespace(
        type="text", text=text,
        citations=[SimpleNamespace(type="web_search_result_location", url=u) for u in urls],
    )


def _parse(blocks, retrieved=()):
    text, spans = collect_text_spans(blocks)
    return {f.dimension: f for f in parse_findings(text, spans, TODAY, retrieved)}


# The shape the API really returns (ORCL, 2026-12-15): each line split into fragments, with
# the citations attached to the claims, not to the label or the source suffix.
ORCL_BLOCKS = [
    SimpleNamespace(type="server_tool_use"),
    SimpleNamespace(type="web_search_tool_result"),
    _blk("GUIDANCE: raised | "),
    _blk("Oracle raised its non-GAAP EPS outlook to at least $8.10", ["https://investing.com/a"]),
    _blk(". | Investing.com (Q2 FY27 slides), Dec 14-15, 2026\n\nREACTION: mixed | "),
    _blk("free cash flow was negative $24.4B", ["https://tradingkey.com/b"]),
    _blk(". | TradingKey, Dec 15, 2026\n\nLEGAL_REG: material | "),
    _blk("A judge rejected Oracle's bid to dismiss a bondholder class action", ["https://bloomberg.com/c"]),
    _blk(". | Bloomberg, Dec 2, 2026"),
]


# ── Parsing and grounding ─────────────────────────────────────────────────────

class TestGrounding:
    def test_real_shape_each_line_picks_up_its_own_citation(self):
        f = _parse(ORCL_BLOCKS)
        assert f[DIM_GUIDANCE].rating == POSITIVE and f[DIM_GUIDANCE].urls == ["https://investing.com/a"]
        assert f[DIM_REACTION].rating == NEUTRAL and f[DIM_REACTION].urls == ["https://tradingkey.com/b"]
        assert f[DIM_LEGAL].rating == NEGATIVE and f[DIM_LEGAL].urls == ["https://bloomberg.com/c"]

    def test_a_citation_never_leaks_into_a_neighbouring_line(self):
        f = _parse(ORCL_BLOCKS)
        assert "https://tradingkey.com/b" not in f[DIM_GUIDANCE].urls
        assert "https://bloomberg.com/c" not in f[DIM_REACTION].urls

    def test_finding_without_any_citation_is_unknown(self):
        blocks = [_blk("GUIDANCE: cut | Guidance was cut to $5. | Reuters, Dec 10, 2026")]
        f = _parse(blocks)[DIM_GUIDANCE]
        assert f.rating == UNKNOWN and f.note == "sin cita ni URL que lo respalde" and f.n_citations == 0

    def test_only_the_ungrounded_line_is_downgraded(self):
        blocks = [
            _blk("GUIDANCE: cut | cut to $5 | Reuters, Dec 10, 2026\n"),
            _blk("REACTION: negative | fell on weak margins", ["https://x.com/1"]),
            _blk(" | Reuters, Dec 10, 2026"),
        ]
        f = _parse(blocks)
        assert f[DIM_GUIDANCE].rating == UNKNOWN and f[DIM_REACTION].rating == NEGATIVE

    def test_citation_without_url_does_not_count(self):
        blocks = [SimpleNamespace(type="text", text="LEGAL_REG: material | suit | Bloomberg, Dec 2, 2026",
                                  citations=[SimpleNamespace(type="web_search_result_location", url=None)])]
        assert _parse(blocks)[DIM_LEGAL].rating == UNKNOWN

    def test_none_found_is_unknown_and_needs_no_source(self):
        f = _parse([_blk("LEGAL_REG: none_found | nothing material | none, none")])[DIM_LEGAL]
        assert f.rating == UNKNOWN and f.note == "sin hallazgos"

    def test_missing_source_is_unknown(self):
        f = _parse([_blk("GUIDANCE: raised | raised to $9", ["https://x.com/1"])])[DIM_GUIDANCE]
        assert f.rating == UNKNOWN and f.note == "sin fuente"

    def test_unrecognised_label_is_unknown(self):
        f = _parse([_blk("GUIDANCE: sideways | meh | X, Dec 1, 2026", ["https://x.com/1"])])[DIM_GUIDANCE]
        assert f.rating == UNKNOWN and "no reconocida" in f.note

    def test_future_dated_finding_is_rejected(self):
        f = _parse([_blk("GUIDANCE: cut | cut | Reuters, December 30, 2026", ["https://x.com/1"])])[DIM_GUIDANCE]
        assert f.rating == UNKNOWN and f.note == "fecha futura"

    def test_stale_finding_is_rejected(self):
        f = _parse([_blk("GUIDANCE: cut | cut | Reuters, July 1, 2026", ["https://x.com/1"])])[DIM_GUIDANCE]
        assert f.rating == UNKNOWN and "viejo" in f.note

    def test_answer_that_admits_it_found_nothing_is_not_trusted(self):
        """WFC 2026-12-15: 'REACTION: mixed | I found no coverage of the immediate move ...'."""
        blocks = [_blk("REACTION: mixed | I found no coverage of the immediate share-price move.", ["https://x.com/1"]),
                  _blk(" | Reuters, Dec 9, 2026")]
        f = _parse(blocks)[DIM_REACTION]
        assert f.rating == UNKNOWN and "admite" in f.note

    def test_label_is_case_and_decoration_insensitive(self):
        f = _parse([_blk("guidance: **Raised** | up | Reuters, Dec 10, 2026", ["https://x.com/1"])])[DIM_GUIDANCE]
        assert f.rating == POSITIVE

    def test_first_occurrence_of_a_field_wins(self):
        blocks = [_blk("GUIDANCE: raised | a | X, Dec 10, 2026", ["https://x.com/1"]),
                  _blk("\nGUIDANCE: cut | b | X, Dec 11, 2026", ["https://x.com/2"])]
        assert _parse(blocks)[DIM_GUIDANCE].rating == POSITIVE

    def test_no_recognisable_lines_gives_no_findings(self):
        assert _parse([_blk("I could not search.")]) == {}


RETRIEVED = [
    "https://www.investing.com/news/company-news/oracle-q2-fy27-slides-cloud-infrastructure-surges",
    "https://www.bloomberg.com/news/articles/2026-12-02/oracle-fails-to-get-suit",
]
ONE_UNCITED_BLOCK = lambda url: [_blk(f"GUIDANCE: raised | EPS outlook raised to $8.10 | Investing.com, Dec 14, 2026 | {url}")]  # noqa: E731


class TestUrlGrounding:
    """The API attaches citations only in some answers; the named URL is the reliable evidence."""

    def test_uncited_text_is_grounded_by_a_retrieved_url(self):
        f = _parse(ONE_UNCITED_BLOCK(RETRIEVED[0]), RETRIEVED)[DIM_GUIDANCE]
        assert f.rating == POSITIVE and f.grounding == "url" and f.n_citations == 0 and f.url == RETRIEVED[0]

    def test_a_url_the_search_never_returned_is_rejected(self):
        f = _parse(ONE_UNCITED_BLOCK("https://www.investing.com/news/invented-page-about-oracle"), RETRIEVED)[DIM_GUIDANCE]
        assert f.rating == UNKNOWN and f.grounding == "none" and "no figura entre las páginas" in f.note

    def test_a_bare_domain_cannot_vouch_for_a_claim(self):
        f = _parse(ONE_UNCITED_BLOCK("https://www.investing.com"), RETRIEVED)[DIM_GUIDANCE]
        assert f.rating == UNKNOWN and f.grounding == "none"

    def test_no_url_and_no_citation_is_rejected(self):
        blocks = [_blk("GUIDANCE: raised | EPS outlook raised | Investing.com, Dec 14, 2026")]
        f = _parse(blocks, RETRIEVED)[DIM_GUIDANCE]
        assert f.rating == UNKNOWN and f.note == "sin cita ni URL que lo respalde"

    def test_url_is_matched_loosely_on_scheme_www_trailing_slash_and_truncation(self):
        for u in ("http://investing.com/news/company-news/oracle-q2-fy27-slides-cloud-infrastructure-surges/",
                  "https://www.investing.com/news/company-news/oracle-q2-fy27-slides-cloud"):
            assert _parse(ONE_UNCITED_BLOCK(u), RETRIEVED)[DIM_GUIDANCE].grounding == "url", u

    def test_an_attached_citation_still_grounds_without_a_url(self):
        f = _parse([_blk("GUIDANCE: raised | up | X, Dec 14, 2026", ["https://x.com/a"])])[DIM_GUIDANCE]
        assert f.rating == POSITIVE and f.grounding == "citation"

    def test_url_does_not_leak_into_the_source_or_detail(self):
        f = _parse(ONE_UNCITED_BLOCK(RETRIEVED[0]), RETRIEVED)[DIM_GUIDANCE]
        assert "http" not in f.source and "http" not in f.detail and f.source == "Investing.com, Dec 14, 2026"

    def test_url_in_parentheses_or_with_trailing_punctuation_is_extracted(self):
        blocks = [_blk(f"GUIDANCE: raised | up | Investing.com, Dec 14, 2026 | ({RETRIEVED[0]}).")]
        assert _parse(blocks, RETRIEVED)[DIM_GUIDANCE].grounding == "url"

    def test_collect_retrieved_urls_dedupes_and_ignores_error_blocks(self):
        err = SimpleNamespace(type="web_search_tool_result", content=SimpleNamespace(error_code="max_uses_exceeded"))
        assert qd.collect_retrieved_urls([SEARCH_RESULT, err]) == [
            "https://www.investing.com/news/oracle-q2-fy27-slides", "https://www.bloomberg.com/news/oracle-bond-suit"]

    def test_cache_keeps_the_retrieved_urls_so_grounding_survives_a_cache_hit(self, monkeypatch):
        out = (ONE_UNCITED_BLOCK(RETRIEVED[0])[0].text, [(0, 10, [])], 1, "end_turn", RETRIEVED)
        monkeypatch.setattr(qd, "_call_model", lambda prompt: out)
        cache = _FakeCache()
        first, second = analyze(TARGET, cache, TODAY), analyze(TARGET, cache, TODAY)
        assert second.from_cache and first.findings[0].grounding == second.findings[0].grounding == "url"


class TestQualResult:
    def test_dimensions_are_fixed_order_and_missing_ones_are_unknown(self):
        res = qd.result_from_text(*collect_text_spans(ORCL_BLOCKS), TODAY)
        assert [d.name for d in res.dimensions()] == [DIM_GUIDANCE, DIM_REACTION, DIM_LEGAL]
        partial = QualResult(findings=[], error="error de API")
        assert [d.rating for d in partial.dimensions()] == [UNKNOWN] * 3
        assert partial.dimensions()[0].detail == "error de API"

    def test_unusable_text_sets_the_error(self):
        assert qd.result_from_text("hello", [], TODAY).error == "respuesta sin el formato esperado"

    def test_record_is_json_serialisable(self):
        res = qd.result_from_text(*collect_text_spans(ORCL_BLOCKS), TODAY, web_search_requests=2, stop_reason="end_turn")
        rec = json.loads(json.dumps(res.to_record()))
        assert rec["model"] == qd.QUAL_MODEL and len(rec["findings"]) == 3 and rec["web_search_requests"] == 2


# ── analyze (cache, failures) ─────────────────────────────────────────────────

class _FakeCache:
    def __init__(self):
        self.store = {}

    def news_is_fresh(self, key, ttl_days):
        return key in self.store

    def load_news(self, key):
        return self.store.get(key)

    def save_news(self, key, data):
        self.store[key] = data


def _model_output(blocks=ORCL_BLOCKS, stop="end_turn", n=2):
    text, spans = collect_text_spans(blocks)
    return text, spans, n, stop, []


TARGET = QualTarget("ORCL.BA", "Oracle", "ORCL")


class TestAnalyze:
    def test_success(self, monkeypatch):
        monkeypatch.setattr(qd, "_call_model", lambda prompt: _model_output())
        res = analyze(TARGET, None, TODAY)
        assert res.error is None and res.web_search_requests == 2
        assert [f.rating for f in res.findings] == [POSITIVE, NEUTRAL, NEGATIVE]

    def test_second_call_is_served_from_cache_with_identical_ratings(self, monkeypatch):
        calls = []
        monkeypatch.setattr(qd, "_call_model", lambda prompt: calls.append(prompt) or _model_output())
        cache = _FakeCache()
        first, second = analyze(TARGET, cache, TODAY), analyze(TARGET, cache, TODAY)
        assert len(calls) == 1 and second.from_cache is True and first.from_cache is False
        assert [f.rating for f in first.findings] == [f.rating for f in second.findings]
        assert [f.urls for f in first.findings] == [f.urls for f in second.findings]

    def test_unusable_answers_are_never_cached(self, monkeypatch):
        monkeypatch.setattr(qd, "_call_model", lambda prompt: ("no format here", [], 1, "end_turn", []))
        cache = _FakeCache()
        assert analyze(TARGET, cache, TODAY).error == "respuesta sin el formato esperado"
        assert cache.store == {}

    @pytest.mark.parametrize("out,expected", [
        (None, "error de API"),
        (("", [], None, "refusal", []), "el modelo rechazó la consulta"),
        (("GUIDANCE: raised | x", [], None, "max_tokens", []), "respuesta vacía o truncada"),
        (("   ", [], 0, "end_turn", []), "respuesta vacía o truncada"),
    ])
    def test_failures_degrade_to_unknown_without_raising(self, monkeypatch, out, expected):
        monkeypatch.setattr(qd, "_call_model", lambda prompt: out)
        res = analyze(TARGET, None, TODAY)
        assert res.error == expected and all(d.rating == UNKNOWN for d in res.dimensions())

    def test_exception_inside_is_contained(self, monkeypatch):
        def boom(prompt):
            raise RuntimeError("x")
        monkeypatch.setattr(qd, "_call_model", boom)
        assert analyze(TARGET, None, TODAY).error == "error inesperado"

    def test_ticker_falls_back_to_the_ars_symbol_without_underlying(self, monkeypatch):
        seen = []
        monkeypatch.setattr(qd, "_call_model", lambda prompt: seen.append(prompt) or None)
        analyze(QualTarget("GGAL.BA", "Galicia", None), None, TODAY)
        assert "(GGAL)" in seen[0]

    def test_prompt_pins_the_date_and_the_answer_format(self):
        p = qd.build_prompt("Oracle", "ORCL", TODAY)
        assert "Today is 2026-12-15" in p and "GUIDANCE:" in p and "LEGAL_REG:" in p and "none_found" in p


class TestAnalyzeAll:
    def test_runs_every_target_and_keys_by_symbol(self, monkeypatch):
        monkeypatch.setattr(qd, "_call_model", lambda prompt: _model_output())
        out = analyze_all([QualTarget("A.BA", "A", "A"), QualTarget("B.BA", "B", "B")], None, TODAY)
        assert set(out) == {"A.BA", "B.BA"} and all(r.error is None for r in out.values())

    def test_one_failure_does_not_sink_the_rest(self, monkeypatch):
        monkeypatch.setattr(qd, "_call_model", lambda prompt: None if "(BAD)" in prompt else _model_output())
        out = analyze_all([QualTarget("BAD.BA", "Bad", "BAD"), QualTarget("OK.BA", "Ok", "OK")], None, TODAY)
        assert out["BAD.BA"].error == "error de API" and out["OK.BA"].error is None

    def test_unfinished_targets_are_reported_not_awaited(self, monkeypatch):
        import threading
        gate = threading.Event()
        monkeypatch.setattr(qd, "_call_model", lambda prompt: gate.wait(1.5) and None)
        out = analyze_all([QualTarget("SLOW.BA", "Slow", "SLOW")], None, TODAY, budget_sec=0.2)
        gate.set()
        assert out["SLOW.BA"].error == "no completó a tiempo"

    def test_empty_input(self):
        assert analyze_all([], None, TODAY) == {}


# ── The API call itself ───────────────────────────────────────────────────────

SEARCH_RESULT = SimpleNamespace(type="web_search_tool_result", content=[
    SimpleNamespace(type="web_search_result", url="https://www.investing.com/news/oracle-q2-fy27-slides"),
    SimpleNamespace(type="web_search_result", url="https://www.bloomberg.com/news/oracle-bond-suit"),
    SimpleNamespace(type="web_search_result", url="https://www.bloomberg.com/news/oracle-bond-suit"),   # duplicate
])


def _resp(stop="end_turn", content=None):
    return SimpleNamespace(
        stop_reason=stop, content=content if content is not None else [SEARCH_RESULT] + list(ORCL_BLOCKS),
        usage=SimpleNamespace(server_tool_use=SimpleNamespace(web_search_requests=3)),
    )


class TestCallModel:
    def _patch_client(self, monkeypatch, create):
        client = MagicMock()
        client.beta.messages.create.side_effect = create
        monkeypatch.setattr("anthropic.Anthropic", lambda **kw: client)
        return client

    def test_returns_text_spans_search_count_and_stop_reason(self, monkeypatch):
        self._patch_client(monkeypatch, lambda **kw: _resp())
        text, spans, n, stop, retrieved = _REAL_CALL_MODEL("prompt")
        assert text.startswith("GUIDANCE: raised") and n == 3 and stop == "end_turn" and spans
        assert retrieved == ["https://www.investing.com/news/oracle-q2-fy27-slides", "https://www.bloomberg.com/news/oracle-bond-suit"]

    def test_request_shape(self, monkeypatch):
        client = self._patch_client(monkeypatch, lambda **kw: _resp())
        _REAL_CALL_MODEL("prompt")
        kw = client.beta.messages.create.call_args.kwargs
        assert kw["model"] == qd.QUAL_MODEL and kw["fallbacks"] == "default"
        assert kw["betas"] == [qd.QUAL_FALLBACK_BETA] and kw["output_config"] == {"effort": "low"}
        assert kw["tools"][0]["type"] == "web_search_20250305" and kw["tools"][0]["max_uses"] == qd.QUAL_MAX_SEARCHES

    def test_pause_turn_is_resumed_with_the_assistant_content(self, monkeypatch):
        seq = [_resp("pause_turn", [SimpleNamespace(type="server_tool_use")]), _resp()]
        client = self._patch_client(monkeypatch, lambda **kw: seq.pop(0))
        out = _REAL_CALL_MODEL("prompt")
        assert out[3] == "end_turn" and client.beta.messages.create.call_count == 2
        second = client.beta.messages.create.call_args_list[1].kwargs["messages"]
        assert [m["role"] for m in second] == ["user", "assistant"]

    def test_pause_turn_loop_is_bounded(self, monkeypatch):
        client = self._patch_client(monkeypatch, lambda **kw: _resp("pause_turn"))
        _REAL_CALL_MODEL("prompt")
        assert client.beta.messages.create.call_count == 1 + qd.QUAL_MAX_CONTINUATIONS

    def test_api_error_returns_none(self, monkeypatch):
        def boom(**kw):
            raise RuntimeError("network")
        self._patch_client(monkeypatch, boom)
        assert _REAL_CALL_MODEL("prompt") is None

    def test_rejected_fallbacks_param_retries_without_it(self, monkeypatch):
        import anthropic
        bad = anthropic.BadRequestError("fallbacks not supported", response=MagicMock(status_code=400, headers={}), body=None)

        def beta_create(**kw):
            raise bad
        client = self._patch_client(monkeypatch, beta_create)
        client.messages.create.return_value = _resp()
        out = _REAL_CALL_MODEL("prompt")
        assert out is not None and client.messages.create.call_count == 1
        assert "fallbacks" not in client.messages.create.call_args.kwargs

    def test_credit_error_is_not_retried(self, monkeypatch):
        import anthropic
        bad = anthropic.BadRequestError("Your credit balance is too low", response=MagicMock(status_code=400, headers={}), body=None)

        def beta_create(**kw):
            raise bad
        client = self._patch_client(monkeypatch, beta_create)
        assert _REAL_CALL_MODEL("prompt") is None
        client.messages.create.assert_not_called()


# ── Dossier integration ───────────────────────────────────────────────────────

def _dossier(flags=(), verdict="mixto"):
    dims = [DossierDimension("earnings_surprise", POSITIVE), DossierDimension("cash_leverage", NEGATIVE),
            DossierDimension("event_risk", NEUTRAL)]
    return FundamentalDossier(verdict=verdict, dimensions=dims, red_flags=list(flags))


class TestApplyToDossier:
    def _qual(self):
        return qd.result_from_text(*collect_text_spans(ORCL_BLOCKS), TODAY)

    def test_appends_the_three_dimensions_and_recomputes_the_verdict(self):
        d = _dossier()
        apply_to_dossier(d, self._qual())
        assert [x.name for x in d.dimensions][-3:] == [DIM_GUIDANCE, DIM_REACTION, DIM_LEGAL]
        # 2 positives (EPS, guidance) vs 2 negatives (cash, legal) -> debil by the existing rule
        assert d.verdict == "debil" and d.qualitative["prompt_version"] == qd.QUAL_PROMPT_VERSION

    def test_red_flags_are_never_touched_by_the_qualitative_layer(self):
        d = _dossier(flags=["estrés de solvencia: ..."])
        apply_to_dossier(d, self._qual())
        assert d.red_flags == ["estrés de solvencia: ..."]
        d2 = _dossier()
        apply_to_dossier(d2, self._qual())
        assert d2.red_flags == []          # a 'material' legal finding alone cannot create a flag

    def test_applying_twice_does_not_duplicate_dimensions(self):
        d = _dossier()
        apply_to_dossier(d, self._qual())
        apply_to_dossier(d, self._qual())
        assert [x.name for x in d.dimensions].count(DIM_GUIDANCE) == 1

    def test_failed_qualitative_call_adds_unknowns_and_keeps_the_structured_verdict(self):
        d = _dossier()
        before = d.verdict
        apply_to_dossier(d, QualResult(error="error de API"))
        assert d.verdict == before and d.qualitative["error"] == "error de API"

    def test_without_structured_data_the_verdict_stays_unverified(self):
        d = _dossier()
        d.has_raw = False
        apply_to_dossier(d, self._qual())
        assert d.verdict == "no_verificado"

    def test_record_nests_the_qualitative_block(self):
        d = _dossier()
        assert "qualitative" not in d.to_record()
        apply_to_dossier(d, self._qual())
        rec = json.loads(json.dumps(d.to_record()))
        assert set(rec["ratings"]) >= {DIM_GUIDANCE, DIM_REACTION, DIM_LEGAL} and len(rec["qualitative"]["findings"]) == 3


# ── End to end through scan_reversals(record=True) ───────────────────────────

class TestScannerIntegration:
    @staticmethod
    def _scan(monkeypatch, *, cache, raw=None, model_out=None):
        from analysis.reversal import fundamental_dossier as fd
        from analysis.reversal import signal_registry
        from analysis.reversal.reversal_scanner import scan_reversals
        from data.earnings import EarningsCheckResult, EarningsCheckStatus
        from tests.test_liquidity import _build_bundle, _passing_metrics
        from tests.test_fundamental_dossier import _raw

        bundle, df = _build_bundle("XYZ.BA", volume=1_000_000.0)
        bundle.metadata.symbol_underlying = "XYZ"
        bundle.metadata.name = "XYZ Corp"
        bundle.ccl_series = None
        bundle.mep_series = None
        metrics = _passing_metrics("XYZ.BA", df, adv_ars=100_000_000.0)
        monkeypatch.setattr(fd, "_fetch_raw", lambda s: raw if raw is not None else _raw())
        monkeypatch.setattr("analysis.reversal.analyst_revision._fetch_one", lambda s: {"trend": "up", "n_analysts": 9})
        monkeypatch.setattr(qd, "_call_model", lambda prompt: model_out)
        # a non-null cache also enables the (paid) news check: keep it offline and instant
        monkeypatch.setattr("analysis.reversal.news_check._web_search", lambda prompt: ("", None))
        monkeypatch.setattr("analysis.reversal.news_check.time.sleep", lambda s: None)
        with patch("analysis.reversal.reversal_scanner._compute_metrics", return_value=metrics), \
             patch("analysis.reversal.reversal_scanner.check_earnings_warning",
                   return_value=EarningsCheckResult(EarningsCheckStatus.VERIFIED_CLEAR)):
            opps = scan_reversals([bundle], scan_date="2026-12-15", record=True, cache=cache,
                                  positions=[], outcomes=[], data_date="2026-12-14")
        return opps, signal_registry.load_signals()

    def test_qualitative_findings_reach_the_report_object_and_signals(self, monkeypatch):
        opps, rows = self._scan(monkeypatch, cache=_FakeCache(), model_out=_model_output())
        d = opps[0].fundamental_dossier
        assert d.rating(DIM_GUIDANCE) == POSITIVE and d.rating(DIM_LEGAL) == NEGATIVE
        assert rows[-1]["fundamental_dossier"]["qualitative"]["findings"][0]["dimension"] == DIM_GUIDANCE

    def test_a_negative_legal_finding_never_vetoes(self, monkeypatch):
        opps, rows = self._scan(monkeypatch, cache=_FakeCache(), model_out=_model_output())
        assert opps[0].tradeable is True and rows[-1]["outcome_status"] == "pending"

    def test_hard_flag_still_vetoes_and_the_qualitative_layer_still_runs(self, monkeypatch):
        from tests.test_fundamental_dossier import _raw
        raw = _raw(fcf_ttm=-1_000e6, net_debt=40_000e6, ebitda_ttm=5_000e6)
        opps, rows = self._scan(monkeypatch, cache=_FakeCache(), raw=raw, model_out=_model_output())
        assert opps[0].tradeable is False and rows[-1]["outcome_status"] == "suppressed"
        assert rows[-1]["fundamental_dossier"]["qualitative"] is not None

    def test_without_a_cache_the_paid_call_is_skipped(self, monkeypatch):
        opps, rows = self._scan(monkeypatch, cache=None, model_out=_model_output())
        assert opps[0].fundamental_dossier.qualitative is None
        assert "qualitative" not in rows[-1]["fundamental_dossier"]

    def test_api_failure_leaves_the_structured_dossier_intact(self, monkeypatch):
        opps, rows = self._scan(monkeypatch, cache=_FakeCache(), model_out=None)
        d = opps[0].fundamental_dossier
        assert d.qualitative["error"] == "error de API" and d.verdict != "no_verificado"
        assert opps[0].tradeable is True

    def test_report_shows_the_new_icons(self, monkeypatch):
        from output.reversal_report import _dossier_lines
        opps, _ = self._scan(monkeypatch, cache=_FakeCache(), model_out=_model_output())
        text = "\n".join(_dossier_lines(opps[0].fundamental_dossier))
        assert "guidance ✅" in text and "legal/reg ❌" in text and "narrativa ➖" in text
