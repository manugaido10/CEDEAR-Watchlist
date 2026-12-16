# ROADMAP — Scanner de reversiones CEDEAR

**Fecha:** 2026-12-02 · **Repo:** `main` en `e3d2c41` · **Modo:** paper (sin capital asignado)

Este archivo es el mapa de qué está hecho y qué falta. **No decide nada:** la fuente de verdad de cada decisión es `docs/DECISIONS.md` (numerado; ignorar el `DECISIONS.md` de la raíz). Si este archivo y DECISIONS discrepan, gana DECISIONS y se corrige acá.

Reemplaza como vista de conjunto a `docs/ROADMAP_CONFIABILITY.md` y `docs/ROADMAP_COOLDOWN_POSICIONES.md` (ambos de septiembre; sus tablas de estado están desactualizadas, ver sección 5).

---

## 1. Dónde estamos

- **Sin evidencia de ventaja.** Modelo de salida principal: **S3** (cierre bajo el stop → venta en la apertura siguiente), porque es lo único ejecutable en Cocos (no admite órdenes stop). S2 y S1 son sensibilidad (#49).
- **Punto de decisión (#49):** no se asigna capital hasta tener expectativa neta S3 positiva, medida por fecha, sobre **≥ 36 fechas** del corpus limpio deduplicado (desde 2026-09-11). **Al 2026-11-30: 13/36 fechas; −0,283 R/fecha neto (EE 0,390).** No recalculado hoy; se actualiza corriendo `scripts/outcomes_v2_report.py`.
- **Congelado hasta tener muestra:** gates, umbrales y score. Nada de calibración con `near_miss_outcomes` hasta cerrar v2 fase 2 (#50).
- **Lectura de los JSONL al 2026-12-02** (corpus total, incluye backfill contaminado): 110 señales; 99 filas en `outcomes_v2`; `status_s3`: 40 stop_hit, 24 target, 15 lateral, 8 no_entry_gap, 9 not_instrumented, 2 unresolved_data_error, 1 pending (PETR3 11-30).
- **Suite al 11-30:** 545 passed, 24 skipped (no re-corrida hoy).

---

## 2. Hecho

| Bloque | Qué quedó | Ref. |
|---|---|---|
| **Audit layer** | Near-misses, registro de señales, outcome tracking; asimetría stop (mínima) / target (cierre) | #18, #19, #20, #21, #23 |
| **Integridad de datos** | news gate, caché envenenado, earnings warning y timeouts, freshness de precios, exclusiones, `.BA` next-day, reancle del corpus limpio (2026-09-11) | #14–#17, #27–#30, #38 |
| **Seguimiento y near-misses** | `outcome_tracker` siempre loguea; near-miss outcomes | 2026-09-01, #26 |
| **Posiciones y supresión** | Reconciliador CSV↔log; cooldown post-stop-hit, conciencia de posición, cap 8 % por ticker; gate de liquidez; scale-in | 2026-09-01, 2026-09-03 (raíz) |
| **Paper trading** | Se elimina el capital del pipeline de reversiones | #28 |
| **Fase A de confiabilidad** | R-múltiplo, descomposición FX, snapshot de régimen (+ `n_rsi_eligible`) | #31, #33 |
| **Capa de consulta** | DuckDB sobre los JSONL | #32 |
| **Integridad de corrida** | dry-run, health gate, `run_failed`, `data_date`; auto-commit de tracking (incl. `positions_log.json`) | #35, #48 |
| **Instrumentación B** | Precio/CCL/earnings; barra de entrada y gap; news check registrado; ex-dividendo (registro + gate) | #36, #37, #39, #40, #41 |
| **Hallazgos 11-27 (P1–P4)** | P1 alineación CCL (#43) · P2 `vol_ratio_clean` solo registro (#42) · P3 estado `suppressed` + contrafactual (#45) · P4 `outcomes_v2` fase 1 (#44) | #42–#45 |
| **Modelo de salida** | S3 como sensibilidad (#46) y luego principal, con campos persistidos y backfill (#49) | #46, #49 |
| **Corrección de medición** | `vol_ratio_clean` con calendario del mercado del subyacente (OTC → NYSE) | #47 |
| **Ex-dividendo, ronda dic.** | Estado explícito `unverified_b3` (no cambia el gate); fecha ex en UTC (corrige corrimiento de zona horaria); se quita el +1 día hábil de ADRs B3 | #51, #52 |
| **Documentado, sin código** | Base de precios mixta de los `.BA` (dividendos mal ajustados por Yahoo) | #50 |

---

## 3. Pendiente — foco `reversals`

Cada ítem lleva un **cierre binario** (cómo se sabe que terminó). Modelo/esfuerzo y rama son recomendación; regla general: `main` para trabajo secuencial, rama solo para experimentos riesgosos.

### Bloque A — Desbloquea la calibración (hacer primero)

| # | Tarea | Cierre binario | Modelo / rama |
|---|---|---|---|
| **A1** | **v2 fase 2: near-misses en v2** (#50). Congelar outcomes y usar `basis_factor`. HWM debe dar `basis_mismatch`; FMCC debe quedar marcado. Arreglar el bug latente de `next_open_ars` sin reescalar (`outcomes_v2.py:426` y `:688`, verificado vigente hoy; hoy afecta 0 filas). Sumar la comparación del mismo día (señales vs near-misses) como métrica fija (auditoría, rec. 5). | Near-misses con outcomes congelados; re-corrida sin cambios de estado en filas resueltas; HWM/FMCC marcados; test sintético del dividendo de 1 % (entrada 1000, no 990) pasa; métrica del mismo día en el reporte. | Opus, esfuerzo alto, conversación nueva · `main` (aditivo) |
| **A2** | **Migrar el gate de volumen a `vol_ratio_clean`** antes del **2027-01-18** (MLK, NYSE cerrado). Hoy el gate sigue usando `vol_ratio` (`reversal_scanner.py:653`); `vol_ratio_clean` solo se registra. Considerar el desplazamiento de ventana visto en GS. **Depende de A1** (la comparación de near-misses tiene que ser confiable). | Entrada nueva en DECISIONS con la comparación de near-misses; gate migrado; tests; ningún cambio inesperado en las señales de la corrida de verificación. | Opus para el diseño, Sonnet para implementar · **rama** (cambia qué señales se publican) |
| **A3** | **Deduplicación de exposición y `summarize()` sobre v2** (hoy v1: stop por mínima). Medido en #51: con S3 los veredictos de las 18 señales desde 11-01 no cambian, así que el riesgo de migrar es bajo. | `_is_exposure_duplicate` y `summarize()` leen S3; punto de decisión y reporte coinciden; DECISIONS actualizada. | Sonnet medio · `main` |

### Bloque B — Calidad de datos y gates

| # | Tarea | Cierre binario | Modelo / rama |
|---|---|---|---|
| **B1** | **Confirmar ex-dividendo de PETR3** (urgente por fechas): leer el 6-K de Petrobras del 2026-11-23 (ex 12-08, R$ 1,21035949, según Manu) vs fuentes secundarias (ex 12-22, R$ 1,18732774). Hay señales abiertas de PETR3 (11-27, 11-30, 12-01). | Fecha y monto confirmados contra el documento y anotados en DECISIONS. | Manual + Sonnet bajo |
| **B2** | **Decidir qué hacer con el chequeo B3** (#51): habilitar `.SA`, sacar B3 de las exclusiones, u otra fuente; y cómo tratar el corrimiento de fecha de los subyacentes locales (#41/#52). Depende de B1. | Entrada nueva en DECISIONS; `ex_div_in_window` de PETR3 deja de ser `null` o se documenta por qué no. | Opus (decisión) · rama si cambia fuente |
| **B3** | **Revisión formal del diff 2b98842** (gate de ex-dividendo; nunca revisado). #51 y #52 verificaron el comportamiento del gate pero no hay registro de revisión del diff. Incluye el límite de #52: `data/earnings.py` usa la misma conversión de fecha local de `Ticker.calendar`, y la aritmética de días hábiles no modela feriados. | Checklist de `cedear-feature-validation` sobre el diff, resultado binario. | Sonnet medio |
| **B4** | **`earnings_calendar_stale`:** con calendario vencido no debería salir `verified_clear`. Vigente hoy: `data/earnings.py` devuelve `VERIFIED_CLEAR` con `calendar_stale=True` (HIMS 11-30 salió así). Alineado con el principio fail-closed de tres estados. Evaluar impacto en qué se publica antes de cambiar. | Calendario vencido → estado no-clear (p. ej. `unverified`); entrada en DECISIONS; test. | Sonnet medio · `main` |
| **B5** | **CCL:** contador de corridas ambiguas consecutivas + nota en #43 que separe cifras exploratorias de finales. **No encontrado hoy** ni en el código (`data/ccl_alignment.py` solo tiene el estado) ni en #43. | Contador visible en el log/registro; nota agregada en #43. | Sonnet bajo |

### Bloque C — Medición y documentación (bajo riesgo)

| # | Tarea | Cierre binario | Modelo / rama |
|---|---|---|---|
| **C1** | **Retornos en USD de los outcomes.** El P&L válido es en USD vía **MEP** (CCL solo para prima); P1 ya está activo. No hay cálculo en USD en `outcomes_v2.py` hoy. Solo medición. | Columna/vista USD en el reporte, con n. | Sonnet medio |
| **C2** | **Actualizar la entrada 2026-09-01 (brecha del stop)** en DECISIONS: hoy dice +1,69 % promedio, n=16 y habla de `close`; el corpus limpio da 3,23 % promedio, 1,81 % mediana, n=20, medido contra el **mínimo del día** (convención v1, no deslizamiento real), ≈2,2 pp por trade (auditoría, rec. 2). Solo documentación. | Entrada corregida. | Sonnet bajo |
| **C3** | **Persistir los componentes del score** (solo registro). No hay campo hoy. | Campo en `signals.jsonl`; sin cambio de score. | Sonnet bajo |
| **C4** | **Pendientes de #49:** (a) laterales históricos de S2 resueltos con `>=` antes de ver la rueda del vencimiento; (b) detectores `price_jump`/`ratio_change` no cubren ruedas entre el disparo de S2 y la salida de S3; (c) `outcomes_v2_suppressed.jsonl` (3 filas) sin S3. | Cada punto verificado y cerrado o documentado como sin efecto. | Sonnet medio |
| **C5** | **Universo y calendarios:** override de `market` para VRSN (hoy no existe; solo figura en `universe_snapshot.json`); confirmar calendario B3 2027 (en `market_calendar.py` figura **provisional**) cuando B3 lo publique. | Override agregado; calendario confirmado o fecha de re-chequeo anotada. | Sonnet bajo |
| **C6** | **README:** el reporte mensual promete PnL en ARS/USD/% y alpha vs Merval (`README.md:163`), pero #28 eliminó los campos monetarios. | Se verifica y se corrige README o reporte. | Sonnet bajo |
| **C7** | **Persistir el texto de los WARN del news check** (solo registro). Hoy `signals.jsonl` guarda `news_categories` y los contadores `news_discarded_*`, pero no las líneas WARN, ni las que sobreviven ni las descartadas por la guarda de 30 días / fecha futura (`NEWS_RECORD_KEYS`, `news_check.py`). Por eso no se puede medir cuántas señales anteriores al 2026-12-16 quedaron en `verified_warning` por una fecha numérica que la guarda no reconocía (#60). Evaluar el tamaño del registro antes de agregarlo. | Campo aditivo en `signals.jsonl` con el texto de cada WARN y si sobrevivió o con qué guarda se descartó (`stale` / `future`); `empty_news_record()` y `to_record()` lo incluyen; sin cambio de `news_status` ni de qué se publica; test de esquema en `tests/test_news_evidence.py`; entrada en DECISIONS si el esquema cambia de versión. | Sonnet bajo · `main` (aditivo) |

### Prioridad baja

- Filtrar barras fantasma en `data/prices.py`; causa de las barras fantasma del 2026-07-06.
- Recalcular la referencia de ruido de #40.
- Pasar de ERROR a WARNING las barras stale por feriado de EE.UU.
- Rótulo "SUMA" en corridas repetidas con el mismo `data_date`.
- `ex_div_date_raw` de la fila UGP 11-25 (la fecha efectiva ya coincide con la UTC, #52).
- Cola provisional del CCL (rellenar con el nivel implícito).
- Nombre engañoso del contador `not_tradeable` en suprimidas.
- Tarjeta de Fase C: "no entrar si abre bajo el stop" + regla de salida S3.
- Alertas intradía (Telegram): opcionales, S3 no quedó mucho peor que S2.
- Reglas de commit en `CLAUDE.md` (el idioma ya figura en la sección Handoff).

---

## 4. Bloqueado por muestra — no tocar

| Qué | Condición para desbloquear |
|---|---|
| **Asignar capital / sizing por riesgo** (ex 2.1 de cooldown) | Punto de decisión #49: ≥ 36 fechas, expectativa neta S3 > 0 |
| **Banda del punto de decisión** (p. ej. media − 1 EE > 0; una media positiva con EE ~0,23R a 36 fechas no prueba ventaja) | Definirla en la **auditoría de fin de diciembre** |
| **Calibración de gates** (RSI, catalizador, tendencia semanal, volumen, soporte) | Cerrar A1 (near-misses confiables) y n ≥ 40 por gate. En la auditoría del 11-27 `rsi_out_of_range` y `no_catalyst` ya pasaban n=40 sin discriminar, pero sobre una base de near-misses que #50 declara no confiable |
| **Reponderar catalizadores** (#23) | ≥ 20 resolvibles por catalizador, deduplicados, en regímenes variados (hoy solo septiembre y noviembre) |
| **Valor de `analyst_revision` y del news check** | ≥ 20 por grupo |
| **Fase B de confiabilidad** (qué fuente predice, régimen vs EV) | Muestra del corpus limpio |
| **Fase C de diseño** (gate de régimen, umbrales, score) | Evidencia de B. Si la expectativa sigue ≤ 0 y la comparación del mismo día en cero, la pregunta deja de ser de calibración y pasa a ser si la estrategia misma tiene ventaja (rebote en MA200/soporte, ARS, targets 5 %/8 % a 20 días) |
| **Machine learning** | ≥ 100 resolvibles |

**Para la auditoría de diciembre** (candidatos, no decisiones): stops por ruido probables (HIMS 11-30 a 0,23 ATR, PETR3 11-30 a 0,30 ATR; PETR3 11-30 dio `stop_hit` en S2 con S3 todavía pendiente, y el 12-02 quedó en cuarentena por el stop del 12-01) y la banda del punto de decisión.

---

## 5. Estado de los roadmaps anteriores

- **`ROADMAP_CONFIABILITY.md`:** Fase A (A1 R-múltiplo, A2 FX, A3 régimen) **hecha** (#31, #33); su tabla de estado la muestra como pendiente. Fases B y C siguen bloqueadas (sección 4).
- **`ROADMAP_COOLDOWN_POSICIONES.md`:** Fases 0 y 1 (outcome_tracker fiable, brecha documentada, reconciliador, near-miss outcomes, cooldown + supresión) **cubiertas** por las decisiones de septiembre y #26. Pendiente de esa fase: actualizar la brecha del stop (C2). 2.1 y 3.x siguen bloqueadas.
- Sugerencia: agregar una línea al inicio de ambos apuntando a este archivo.

---

## 6. Calendario y rutina

- **Diario:** corrida pre-apertura → revisión con `cedear-post-run-review`.
- **Antes de cada commit** que toque `data/`, `analysis/`, `output/` o `scripts/`: `cedear-pipeline-check`. **Antes de integrar** algo nuevo: `cedear-feature-validation`.
- **Viernes:** `cedear-weekly-review`.
- **Fin de diciembre:** auditoría mensual (`cedear-system-audit`). Argentina: 07-12 día no laborable con fines turísticos y 08-12 feriado. B3 cierra el 24, 25 y 31 de diciembre.
- **Fechas duras:** PETR3 ex-dividendo 12-08 o 12-22 (B1); gate de volumen migrado antes del **2027-01-18** (A2).

---

## 7. Cómo mantener este archivo

- Al cerrar un ítem: moverlo a la sección 2 con su número de DECISIONS y borrarlo de la 3.
- Un ítem nuevo entra con su cierre binario o no entra.
- Cambios de criterio van a `docs/DECISIONS.md`, no acá.
