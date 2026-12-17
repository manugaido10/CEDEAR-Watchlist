# Preregistro de hipótesis — scanner de reversiones (DECISIONS #66)

**Fecha de registro:** 2026-12-17. **Inicio de la muestra:** `scan_date ≥ 2026-12-18`, la primera corrida posterior al commit de este documento.
**Versión de criterios al inicio:** `rev-4` (#65).

Este documento queda **congelado**. Cambiar una definición, una regla o un umbral después del inicio invalida la hipótesis afectada. Si se quiere otra variante, se registra como hipótesis nueva (H1b, …), con su propia fecha de inicio y sin heredar filas.

## 1. Por qué existe

El corpus limpio deduplicado al 2026-12-17 (43 filas, 21 fechas) da S3 neto −0.647 R/fecha ± 0.298. Los cortes que sugieren dónde falla salieron de explorar unos 15 cortes sobre esas mismas 43 filas. Con eso se generan hipótesis, pero no se confirma ninguna. Este documento fija **antes de ver los datos nuevos** qué se mide, cómo se mide y qué resultado cambia un criterio.

## 2. Población y métrica (común a todas)

- **Filas:** registros de `outcomes_v2.jsonl` con `scan_date ≥ fecha de inicio` de la hipótesis y `status_s3` medido (`stop_hit`, `target_5pct`, `target_8pct`, `lateral`, `no_entry_gap`). Se excluyen las suprimidas, `pending`, `unresolved_data_error` y `not_instrumented`.
- **Deduplicación:** `outcome_tracker._is_exposure_duplicate`, el mismo criterio que el punto de decisión de #49 (addendum de #64).
- **Variable de resultado:** R S3 neto de comisión por fila (`r_s3_net`). Una fila `no_entry_gap` cuenta 0R.
- **Atributos de la señal:** se leen de `signals.jsonl` por (`scan_date`, `symbol`), con los valores registrados al momento del scan. Nunca se recalculan después.
- **Estimador:** Δ = media(bucket A) − media(bucket B), calculada como la pendiente de la regresión de R sobre el indicador del bucket A.
- **Error estándar:** robusto agrupado por `scan_date` (CR1), porque las filas de una misma fecha no son independientes y una fecha puede tener filas en los dos buckets.
- **Estadístico:** z = Δ / EE, con el signo de la dirección predicha (z > 0 = lo predicho).

## 3. Hipótesis primarias (confirmables)

| ID | Variable (campo registrado) | Bucket A | Bucket B | Fuera de la comparación | Dirección predicha | Mecanismo |
|---|---|---|---|---|---|---|
| **H1** | `fx_context.pct_change_usd_implied_5d` | ≤ −0.05 | > −0.05 | sin `fx_context` o valor nulo | A > B | una caída real del subyacente en USD es capitulación; una "caída" en ARS con el CCL subiendo no lo es (#64) |
| **H2** | `support_type` | `MA200` | `swing_low` | `MA50` y nulos | A > B | la MA200 es un nivel que mira todo el mercado; un mínimo de 40 ruedas es un nivel local y débil |

Exploratorio al 2026-12-17, solo para referencia (no forma parte de la evaluación): H1 bruto +0.20 contra −0.94 (n 19/20); H2 bruto +0.33 contra −0.77 (n 19/21). **Hay que esperar que los efectos reales sean más chicos** que estos (maldición del ganador: se eligieron por ser los más grandes).

H1 y H2 están correlacionadas: con selloff, 12 de 19 tienen soporte MA200; sin selloff, 6 de 20. Se evalúan por separado, y la interacción H1×H2 se reporta solo de forma descriptiva.

## 4. Regla de lectura (fija)

- **Multiplicidad:** 2 hipótesis primarias, α familiar 0.05 unilateral → α = 0.025 por hipótesis (Bonferroni).
- **Dos miradas, umbral Pocock z\* = 2.178** en las dos (para α = 0.025 unilateral, correlación √½ entre miradas).
  - **Mirada 1:** en la primera corrida en que **los dos** buckets tienen **n ≥ 40** filas.
  - **Mirada 2:** con **n ≥ 80** por bucket, solo si la mirada 1 no resolvió.
- **En cada mirada:**
  - z ≥ 2.178 → **CONFIRMADA**.
  - Mirada 1 con z ≤ 0 (signo contrario al predicho) → **REFUTADA**, y se cierra.
  - Mirada 1 con 0 < z < 2.178 → sigue a la mirada 2.
  - Mirada 2 con z < 2.178 → **NO CONFIRMADA**, y se cierra.
- **Entre miradas no se decide nada.** El reporte muestra el conteo n/40 de cada bucket y no muestra Δ ni z hasta la mirada. No se miran los resultados por bucket "para ver cómo va".
- **Siempre se informa** Δ, EE, z, IC 90 % y n por bucket. Si hay más de una versión de criterios dentro de la muestra, también se informa por versión.

**Potencia** (simulada: SD por fila 1.76R, inflación por agrupamiento ~15 %, corte por signo contrario en la mirada 1): 0.84 si Δ real = 1.0R, 0.65 si 0.8R, 0.30 si 0.5R. Error tipo I simulado: 0.025. **El diseño solo detecta efectos grandes.** Un efecto de 0.5R tendría valor económico (la comisión cuesta ~0.36R), pero con este ritmo de señales no se puede detectar en un plazo razonable. Se acepta conscientemente: el objetivo es no adoptar filtros falsos.

**Plazo estimado:** cuando el scanner corre se acumulan ~13 filas dedup por mes, y cada bucket recibe ~50 % → mirada 1 hacia **junio de 2027** y mirada 2 hacia **diciembre de 2027**. Las pausas, como la de octubre de 2026, lo corren.

## 5. Hipótesis secundarias (solo descriptivas, no confirmables)

| ID | Variable | Corte | Por qué no es primaria |
|---|---|---|---|
| H3 | `vol_ratio_clean` | < 0.8 contra ≥ 0.8 | Bucket B ≈ 12 % de las señales (3 de 25): no llega a n = 40 en años. El "8/8 stops" de la exploración se confunde con diciembre (9/9 stops). |
| H4 | `news_status` | `verified_warning` contra el resto | Depende de #62 (hoy `[VERIFIED]` no exige citas). El resto es minoritario (`verified_clear` 3 de 28). Entra como descriptiva desde la primera corrida posterior a la implementación de #62. |
| H1×H2 | ambas | 4 celdas | n por celda demasiado chico. |

Una secundaria se puede **promover** a primaria solo con un preregistro nuevo, con fecha de inicio propia y re-ajuste de la multiplicidad. Las filas acumuladas antes no cuentan.

## 6. Qué pasa si se confirma

1. **Una hipótesis confirmada se propone como filtro**, con una entrada en DECISIONS y una versión de criterios nueva (#65).
2. **Se implementa como supresión, no como gate del scan.** La señal se registra igual, con `tradeable=False` y su `suppression_reason`, y conserva su outcome contrafactual (#45), como el ex-dividendo (#41) y el veto del dossier (#56). Así el corpus sigue creciendo para las otras hipótesis y se puede seguir midiendo lo que el filtro descarta.
3. **De a un filtro por vez.** Si se confirman las dos en la misma mirada, se adopta la de mayor z, y la otra se re-evalúa condicionada a la primera con un preregistro nuevo, porque están correlacionadas.
4. **Punto de decisión de #49 con un filtro adoptado:** cuentan las filas de la versión nueva **y** las filas del período del preregistro que el filtro nuevo habría dejado pasar. Es válido porque el filtro solo restringe, y sus atributos se registraron al momento del scan con la regla congelada de antemano. Las filas anteriores al inicio del preregistro no cuentan.

## 7. Qué no se hace

- No se cambian criterios por los cortes exploratorios del corpus actual.
- No se adelanta una mirada ni se cambia el umbral después de ver datos.
- No se usan near-misses para confirmar. `near_miss_outcomes` (v1, stop por mínima) sirve solo para priorizar (F4).
- No se cambian definiciones de campos que usan las hipótesis (`fx_context`, `support_type`, `news_status`) sin evaluar si eso invalida la hipótesis. Una corrección de medición de esos campos se documenta en DECISIONS con su efecto sobre este preregistro.

## 8. Revisión de factibilidad

**2027-03-31:** se revisa solo el **ritmo de acumulación** (n por bucket), sin mirar R por bucket. Si a ese ritmo la mirada 1 queda más allá de 2027-12-31, se registra en DECISIONS y se decide si seguir, sin cambiar reglas.
