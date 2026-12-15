# Handoff — Dossier fundamental del scanner de reversiones (#56–#58) — 2026-12-15

Contexto del proyecto: `CLAUDE.md` del repo y `docs/DECISIONS.md` (autoritativo; ignorar el de la raíz). Leé primero #56, #57 y #58.

## Qué quedó hecho (todo commiteado en `main`, 760 tests verdes)

**#56 — Dossier fundamental, fase 1 (yfinance, sin LLM).**
- `analysis/reversal/fundamental_dossier.py` califica 6 dimensiones por candidato post-cap: `earnings_surprise`, `market_reaction`, `trend_8q`, `cash_leverage`, `analyst_revisions` y `event_risk`.
- Produce un veredicto `solido` / `mixto` / `debil` / `no_verificado`. Es informativo y no cambia score ni ranking.
- **Único veto: banderas duras.**
  - RF1: EPS ≤ −10% bajo consenso más caída del precio tras ese reporte.
  - RF2: estrés de solvencia, es decir FCF TTM negativo junto con deuda/EBITDA alto, cobertura de intereses baja o EBITDA no positivo con deuda.
- El veto reusa `tradeable=False` / `suppression_reason`, así que la señal queda `suppressed` con su outcome contrafactual (#45).
- Se registra en `signals.jsonl` (clave `fundamental_dossier`, siempre presente, `null` = no corrió) y en `near_misses.jsonl` (solo si corrió; los near-misses nunca vetan).
- También corre en `--dry-run`. Umbrales en `dossier_thresholds.py` (CALIBRACIÓN PENDIENTE).
- `lxml` agregado a `requirements.txt`: sin él la reacción del precio es `unknown` y RF1 no puede dispararse.

**#57 — Gate de bundles STALE.**
- El 2026-12-15 yfinance falló y el scanner publicó ADI.BA con el cierre del 09/12 (39.780), cuando el real del 14/12 era 38.560, ya debajo de su invalidación (38.748). También contaminó el near-miss AIG.BA.
- Causa: ante fallo de red el fetcher cae a caché (`STALE`) y el scanner solo descartaba `MISSING`/`ERROR`.
- Fix: `stale_bundles_behind()` en `run_integrity.py`; `scan_reversals` omite los `STALE` con última barra anterior a `data_date`. También sacó a ORAN.BA y ROKU.BA (excluidos, con barras de semanas atrás).
- La corrida de la mañana se revirtió (`f83210a`) y se repitió limpia (`48c4f96`): 4 señales (ROST, FDX, WFC, UGP) y 24 near-misses, todos con dossier.

**#58 — Dossier fase 2 (capa cualitativa por web search).**
- `analysis/reversal/qualitative_dossier.py`: una llamada por candidato publicado, con `claude-sonnet-5-5` (constante `QUAL_MODEL`), `web_search_20250305` y esfuerzo `low` (~6 s, ~USD 0,07 por ticker).
- Suma 3 dimensiones: `guidance`, `reaction_narrative` y `legal_regulatory`. Califica **severidad**, no presencia, y la respuesta por defecto es `none_found`.
- **Grounding:** un hallazgo cuenta si tiene una cita adjunta o si la URL que nombra figura entre las páginas que su propia búsqueda devolvió. La API adjunta citas solo en algunas respuestas, y exigirlas dejó todo en `unknown`.
- Nunca veta. Solo corre en corridas oficiales (`record=True`) con caché: no en dry-run ni en near-misses.
- Registra un bloque `qualitative` dentro de `fundamental_dossier`. `prompt_version = "2026-12-q2"`.

**Extra sin entrada en DECISIONS (solo reporte):** advertencia "Historial corto: N barras (menos de 200) — sin MA200" (commit `52ab8b0`). Los ~55 `PARTIAL` de la primera corrida del día son CEDEARs recién listados, no truncamiento de yfinance; la nota de memoria `yfinance_fetch_baseline.md` quedó actualizada.

## Pendiente (en orden sugerido)
1. **Primer uso real de la fase 2.** Ocurre en la próxima corrida oficial. Revisar:
   - las líneas `dossier-qual:` del log;
   - que `signals.jsonl` traiga `qualitative`;
   - la tasa de hallazgos con grounding `url` vs `citation` vs `none`;
   - latencia y costo.
2. **Bug previo sin decidir:** `_fundamentals_ok` (`reversal_scanner.py`) importa `score_fundamental_quality`, que no existe (la función es `compute_fundamental_quality`). El `except` lo oculta y el criterio 6 **nunca descartó ninguna señal**. Arreglarlo cambia qué se publica, así que es decisión del usuario.
3. **Calibración** contra los R-múltiplos de `outcomes_v2` (modelo principal S3), cuando haya n suficiente (piso n≥40). Puntos a tener presentes:
   - Las señales llevan 9 dimensiones y los near-misses 6, así que sus veredictos no son comparables; las calificaciones por dimensión sí.
   - `legal_regulatory = material` puede inflar negativos en empresas grandes con litigio permanente (FDX).
   - Excluir los tickers con menos de 200 barras al calibrar `no_catalyst` (no tienen MA200).
4. **News check:** la regla de grounding y la migración a Haiku 5.5 que #39 dejó pendientes **no se aplicaron ahí**. Sus 22 registros dan 19 WARN (86%), así que casi no discrimina.
5. **Gate STALE:** solo se probó con tests y con el dry-run (ORAN y ROKU). Falta verlo en una caída real de yfinance.

## Estado del working tree (del usuario, sin commitear: no tocar)
`data/sources/yfinance_exclusions.json`, `data/universe_snapshot.json`, `scripts/refresh_universe.py`, la sección #55 de `docs/DECISIONS.md`, `data/sources/cedear_ratio_overrides.yaml` (nuevo) y `tests/test_refresh_universe_ratio_overrides.py` (nuevo).

## Cosas a tener en cuenta al trabajar
- **Commitear `DECISIONS.md`:** mi sección y el #55 del usuario conviven sin commitear. Hay que stagear solo la propia, componiendo `HEAD + sección` con `git hash-object -w` y `git update-index --cacheinfo`.
- **Horario:** una corrida oficial o con `--force` debe hacerse antes de las 11:00 ART. Después aborta la guarda de mercado y el chequeo intradiario (exit 1 o 3). `--sample` implica dry-run.
- **Tests:** `conftest.py` tiene guards autouse offline para `_fetch_raw`, `_call_model` y ex-dividendo. La API key no está en el entorno de tests: solo `run_reversals.py` carga `.env`. Un test con caché no nula también activa el news check, hay que parchearlo.
- **Protocolo:** antes de commitear cambios en `analysis/` u `output/` correr `PRECOMMIT_CHECKLIST.md` (niveles 1 y 2). Para módulos nuevos, `FEATURE_VALIDATION.md`. En esta sesión se corrieron después del commit y debió ser antes.
- **macOS:** `sed -i` necesita `''` y no existe `timeout`.
- **Búsqueda web:** `web_search_20260209` (filtrado dinámico) tardó más de 5 min por ticker; por eso se usa la básica.
- **Umbrales:** son calibración pendiente. Cambios de número no van a `DECISIONS.md`; cambios de lógica sí.
