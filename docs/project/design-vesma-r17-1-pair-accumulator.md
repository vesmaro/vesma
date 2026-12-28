# VESMA-R17.1 — Накопитель пар трафика: пассивный recorder на существующей точке usage_report

**Карточка:** 92f2e922 · **План-ID:** `VESMA-R17.1` (roadmap-vesma, линия R17)
**Контракт:** `~/.gcw/architectural-committee/2026-12-27-vector-graph-operator-contract.md` §3, §4
(ратифицирован 2026-12-28); VESMA/P15 (docs/proposals-vesma.md) — общий первый шаг P4/P7/P10/P11
и корпус для P0.
**Ветка:** `feat/r17-1-pair-accumulator` (base origin/main 8656279).

## 1. Что такое «пара» и что уже есть

Определение из пропозиции и карточки: тройка **запрос-термины → assembled-блоки →
block_ids_touched + retention**, накапливаемая пассивно из usage-loop (G0a assemble + G0b
usage_report). Положительная пара = (запрос, тронутый блок); hard negative = (запрос,
асемблированный-но-не-тронутый блок той же сборки) — материал P10 (реранкер) / P11 (embedder)
и replay-корпус P0.

Существующая подложка (metrics.sqlite sidecar, ADR-0026, «born-final», ноль миграций D-0002):

| Столб тройки | Где живёт сегодня |
|---|---|
| assembled-блоки | `injection_blocks` (metrics_id FK, `block_id="<m>:<i>"`, memory_id, source, score, tokens) |
| block_ids_touched | `usage_reports.block_ids_touched_json` (opaque ordinal, hostile-input валидация в sink) |
| время/сессия/проект/агент | `assemble_metrics` (ts, session, project, agent, mode, file_stem, query_source) |
| retention | `RETENTION_DAYS["assemble_metrics"]=90`; дети каскадно удаляются с родителем (`run_retention`) |
| **запрос-термины** | **отсутствует** — privacy by structure: «the recall query is never persisted» |

Единственный структурный пробел накопителя — идентификатор запроса. Сырой текст в сайдкар
положить нельзя (инвариант схемы §privacy). Ключенный HMAC с существующего per-install ключа
плоскости (`MetricsStore.fingerprint`, ключ вне сайдкара, CWE-759-постула) — тот же приём, что
`assemble_metrics.fingerprint` (текст сборки) и sector-chain дigest-ы R14.7.

## 2. Решение (минимальный диф)

### 2.1 Запись: keyed query-identity в `stage_stats_json` (существующий write-путь)

`MetricsStore.record_assemble` (единственный писатель ряда assemble) дополняет
allowlisted-проекцию `stage_stats_json` тремя SERVER-MINTED ключами, вычисляемыми из
`stats["recall"]["query"]` (текст уже течёт в result.stats; сайдкар его никогда не видел):

* `recall.query_fingerprint` — 16 lowercase hex (HMAC-SHA256 от точного effective-query,
  pre-truncated производителем), идентификатор «идентичного запроса» для repeat-эвристики
  контракта §3. Формат-гейт `^[0-9a-f]{16}$` на проекции — тот же прецедент, что
  `sectors.chain_s*` (SecEng gate 2026-12-27): drifted значение отвергается на гейте, не в тесте.
* `recall.query_term_fingerprints` — список ≤16 digest-ов (тот же 16-hex формат) по
  distinct-терминам запроса (`\w+`, lowercase-fold, порядок первого вхождения; cap `_LIST_VALUE_LIMIT`);
  по-терминовая связность для реранкера/P15.
* `recall.query_terms` — int: число distinct-терминов ДО капа (истинный размер, список — витрина).

Трайкейты: ключ деградирован (`hmac_key` пуст) или запрос пуст → ключи отсутствуют целиком
(не `null`, не пустая строка — сырой текст не должен «просочиться» и через shape).

Это НЕ новая write-поверхность: тот же INSERT, та же колонка, та же C5 allowlist-машинерия
(`_STAGE_STATS_ALLOWLIST` + `_ENUM_STR_PATHS` + формат-гейт). Клиент не может повлиять ни на
один из трёх ключей: `record_assemble(result)` принимает только SERVER-генерированный result
(MCP-хендлер / hook-граница / REST-зеркало); произвольный `stats` в API не входит
(для hooks: `context_hint` — единственный client-visible query, и он попадает в сайдкар
исключительно как keyed digest).

### 2.2 Чтение: `vesma/metrics/pairs.py` — внутренний corpus reader (ноль поверхностей)

`pair_rows(store, *, project=None, session=None, limit=2000) -> dict` — read-only JOIN
`assemble_metrics ⋈ injection_blocks ⋈ usage_reports` в ряды-тройки:

```
{metrics_id, assemble_ts, session, project, agent, mode,
 query_fingerprint, query_term_fingerprints, query_terms,
 block_id, memory_id, block_source, score, tokens,
 has_report, reports, touched,            # touched = ∩ с реально инжектированными ordinal
 phantom_touched,                          # claimed-но-не-блока (гигиена данных, счётчик)
 pair_class: "touched" | "assembled-not-touched" | "unclosed",
 retention_days, expires_at}              # retention КАК ДАННЫЕ (row-уровень)
```

Семантика честных трёх классов: «assembled-not-touched» только при закрытом лупе
(has_report) — незакрытый луп не является негативом (NO-DATA ≠ zero, §1 usage.py).
`pair_class` — производный факт completeness, НЕ вердикт оператора (score-леджер — P1, отдельная
нога; контракт §3 «vesma никогда не вычисляет предикаты сама» соблюдён).

Reader — библиотечная функция пакета `vesma.metrics`: никакого MCP-тула, никакого REST-роута,
никакого CLI-verb (потребление — офлайн: P0-исполнитель/виталис зовут её из своего кода).
Non-fatal по образцу `UsageAnalyzer`: любая ошибка чтения → `status="NO-DATA"` + `reasons`,
никогда не исключение в вызывающего.

### 2.3 Отклонённые альтернативы

| Альтернатива | Почему нет |
|---|---|
| Новая таблица `pair_events` | Рамки: «ноль новых SQL-таблиц» (и доктрина born-final D-0002) |
| ALTER-колонка в `usage_reports` (ts/counts) | Рожден-final без ts умышленно (якорь — родитель); ALTER — скрытая миграционная поезда, против D-0002 |
| UPDATE родителя при report | Нарушает append-only дисцилину сайдкара; новые write-пути в assemble_metrics |
| Материализация в `codemode_events` / `awareness_events` | Чужие трейд-модель-плоскости (sandbox-спека §4.3 / ADR-0035 W2a); кросс-плоскостной шум |
| Mirror в verb `meta_json` | Verb-ряды retention 30 дней (корпус короче пары), hook-сборки без verb-ряда |
| CLI/тул-поверхность для корпуса | Рамки: «никакого agent-facing тула/поверхности» |

## 3. Ретро-совместимость и инварианты

* Legacy-ряды (без query-ключей) читаются: `query_fingerprint=None`, пары строятся; P0-разметка
  их переживает. Форма JSON/ключей `stage_stats_json` для существующих путей не меняется
  (additive-ключи при наличии ключа+запроса); knob-off байт-идентичности не затронуто —
  проекция всегда писалась на этой колонке.
* `usage_reports` / `injection_blocks` schema и write-путь — без изменений (валидация hostile-input
  record_usage untouched). Тесты самой точки (test_usage_phase_c / test_vitals_phase_c /
  test_usage_mcp) остаются регрессионными пинами и расширяются end-to-end пинами накопителя.
* Кеш-дисциплина assemble неприкосновенна: запись — на границе после существования result
  (прецедент ADR-0026 §3), pipeline не пишет; 1 сборка/сессия, tail-only, retrieval_iso — untouched.
* Весь существующий filter+scan fail-closed untouched — в диффе нет ни одного текста в сторе;
  keyed digests обратимо не читаемы, сайдкар не федерится никогда (структурно).
* PG7-attribution: на точке usage_report её НЕТ (C3-постула плоскости: ни principals, ни
  attribution-аудита — глобальные ряды), значит «там, где она уже есть» в этой ноге ничего не
  добавляет. Corpus reader — internal read, не surface.
* Объём/латентность: +≤~700 B на ряд assemble (типично ~200–300); 2–20 HMAC по коротким
  строкам на recording-пути (не serving); читатель capped (limit, default 2000 пар).

## 4. Тесты (tests/test_vitals_pair_accumulator.py)

1. record_assemble с запросом → три ключа на месте; fp == `store.fingerprint(q)[:16]`;
   сырого текста/термина нет в JSON (privacy-пин).
2. Деградированный ключ (hmac_key=b"") → ключей нет; shape прочих ключей не тронут.
3. Gate-drift пин: `_project_stage_stats` с junk на `recall.query_fingerprint` /
   не-16-hex в списке → отброшено (SecEng-прецедент chain-гейта).
4. Термины: distinct lowercase, cap 16, `recall.query_terms` = distinct-число.
5. pair_rows: positive/negative/unclosed классы; phantom_touched для claimed-не-блока;
   legacy-ряд без fp читается; filter по project/session; limit; NO-DATA при пустоте и при
   недоступном сайдкаре (не исключение).
6. Retention: проредённый родитель → каскад детей → корпус пуст; `expires_at` = ts+90d.
7. End-to-end через MCP-точку (как test_usage_mcp): assemble_context → metrics_id →
   vesma_usage_report → pair_rows даёт закрытые пары; response shapes не изменились.

## 5. Открытые вопросы к L1-приёмке

1. **Hook-сборки не выдают metrics_id харнесу** (hooks.py:253 бросает возврат) → G0b-петля для
   хук-трафика закрыться не может; это зона `VESMA-R8` («хук-сборка оставляет metrics_id»).
   Здесь не трогаем (нет пересечения зон). Накопитель готов: ряды хуков уже в корпусе (unclosed).
2. **REST `/context/assemble` не пишет vitals** — тот же R8-зазор, не моя нога.
3. **Vitals-master sync**: sink/schema-аддитивы в вендоренной паре (provenance-шапка) — по канону
   изменения сначала в mnemos-vitals master, потом порт в том же волне; drift-guard тесты с обеих
   сторон. Для этой ноги: vesma-side-first, порт в мастер — отдельная нога (как с sectors R14.7).
4. **P0-потребление корпуса**: формат выгрузки (JSONL из `pair_rows`) — определить исполнителю
   P0; в коде зафиксирован row-shape, не выгрузчик.

## 6. Изменённые файлы

* `docs/project/design-vesma-r17-1-pair-accumulator.md` — эта нота
* `src/vesma/metrics/sink.py` — query-identity в проекцию (allowlist + формат-гейт + мерж в record_assemble)
* `src/vesma/metrics/pairs.py` — новый модуль (read-only corpus reader)
* `tests/test_vitals_pair_accumulator.py` — пины 1–7
* `CHANGELOG.md` — [Unreleased] Added
