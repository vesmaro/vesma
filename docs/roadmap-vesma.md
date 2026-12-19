# Roadmap — vesma (живой файл, CR-067)

Одна живая дорожная карта проекта. Обновляется каждую волну; закрытие задачи без plan_ref
не принимается (CR-065). Формат: план-ID, даты, риск-ветки, not-doing, append-only delta log.

## Активные волны

### R5 — Методичка трёхуровневой координации (P1, план-ID `VESMA-R5`) — RATIFIED, Phase 1 в работе
- **Модель RATIFIED** (слово владельца «Ратифицирую — работаем», стор 728f422b):
  **L1 центральная сессия-координатор («GCW: Session Coordinator») → L2 сессия-носитель
  (координатор-ТехЛид + субагенты) → L3 субсессии**; клейм-механика мандатов обязательна;
  канон двухслойный; per-project; переходный пункт — L1 несёт центральная сессия проекта
  до переноса в точке касания (Phase 2 контракта). Артефакты: методичка v1.2
  (`~/.gcw/methodology/two-level-session-coordination.md`), протокол + контракт
  `~/.gcw/architectural-committee/2026-12-18-session-coordination-model[-contract].md`,
  стор: 820bee99 (вердикт) + c8d9a109 (контракт) + 728f422b (ратификация).
- **В работе (Phase 1 контракта)**: сессия [gcw/canonization] `sess_4d76d66c` (project:gcw,
  кросс-проект по ратификации) — тело агента `gcw-session-coordinator` (плагин
  gcw-session), always-on инструкция, canon/registry запись, строка-индекс role-contracts,
  TL-амендмент (+3 обязательства L2), ADR (Tech Writer) — поток CR-045: ветка → PR →
  гейты репо → CI → merge → публикация.
- **Риск-ветка**: cost-audit тира strong (CR-034) после первой волны под моделью;
  charter-инстансы и перенос мандата L1 — Phase 2 контракта, отдельная точка касания.
- **Приёмка Phase 1**: файлы в каноне по CR-045 (гейт TL, публикация GWS), CR-070 wiring
  цитированием, индекс AGENTS.md перегенерирован.

## Завершено (волна 18.12, приёмка L1 пройдена)

- **R1 — Релиз-поезд 6.23.4** (`VESMA-R1`): ЗАКРЫТ полностью, 4 канала синхронно.
  Релиз-коммит 72097bb → CI 5/5 → тег v6.23.4 (171b1411) → релиз-объект 488232234
  (PATCH: digest + якоря ADR-0001 hub 99ce3021 + CR-080-строки) → PyPI оба 6.23.4
  (17/17 PASS) → ghcr 6.23.4==latest → npm 6.23.4 → хаб PR #30 (validate rc=0) →
  plugin-sync INSTALLED + audit clean. CR-076: 2 независимых прогона, TAG 4/4 /
  PUBLICATION 5/5 / BYTES 6/6. Догонка npm 6.23.3 (RELEASE INCOMPLETE поезда 6.23.3)
  закрыта dist-tag'ом `catchup-6.23.3`, latest не регрессировал. Носитель: [rel-6234].
- **R2 — HIM ре-вендоринг** (`VESMA-R2`): ЗАКРЫТ. PR #543 merged (91f518e): вендор-копия
  = обогащённая хаб-матрица (schema v2, 7 харнесов, 80 поверхностей, sha256 a6eafe40…
  = пин), пин-тест без правок, doctor 14 атрибуций none-stale. Гейт порядка соблюдён
  (merge до релиз-коммита R1). Носитель: [him-revendor] — 🪦 архив (3e41cc56).
- **R3 — Phase 2 «самолечение», vesma-нога** (`VESMA-R3`): ЗАКРЫТ. PR #545 merged
  (4e1d93a) + док-фикс PR #546 (11587ac): healer-движок (mv→timestamp-бэкап, двойное
  доказательство владения, mcp-guard, TOCTOU re-read, композитный верификатор 4 ноги,
  авто-откат, TTL 14д A4, fs hardening), явная `vesma doctor heal` (dry-run дефолт,
  ноль связки с `doctor fix`), ретайр copilot skills-key (A2), F2 freshness (b236d930
  закрыт), SEAM-контракт plugin-sync heal (для R4). Ревью-каскад 2 цикла + security
  spot-check ×2. Независимый прогон L1: 384/384 byte-for-byte. Кандидат 6.23.5.
  Носитель: [him-phase2].
- **Инфра волны**: roadmap PR #542 (f35bcabff) + док-правда PR #544 (ec4a873e: ORPHAN-
  формулировка по коду, граница pre-6.23.1 tag-verified, пин-счётчики 15/10, докстринги).

## Not-doing (осознанно не берём)
- a2a-orchestrator 1.2.0 и Ф2 (маркер рестарта) — слова владельца не прозвучали
  (переносились цепью cleanup-4).
- Ренейм vesmaro-agent→vesma-agent (решение 3ba2deb7) — зарегистрировано, не
  спланировано в волны.
- GCW-рудименты curator/processor/coordinator — project:gcw, owner gcw-tech-lead (2c5575b4).
- npm-токен ротация — владелец.
- Branch protection governance (1-approve неисполним solo-мейнтейнеру → admin-путь)
  — вопрос владельцу, борд 68839e20, не спешим.

## Backlog (кандидаты след. волн)
- **R4** — hub-нога Phase 2: `plugin-sync heal` (cross-project спавн в agent-plugins,
  слово владельца; SEAM-контракт готов — docs/project/him-seam-plugin-sync-heal.md;
  смежное: plugin-sync --help KeyError, тикет поезда).
- Резидуальные строки матрицы: agentSkillsLocations / skills-from-MCP / .claude-agents,
  hermes precedence — следующий HIM-проход.
- Phase 2 хвосты (борд cb3534e7): matrix_root fallthrough, shutil.move не-атомарный,
  rich nit, file-symlink residual; sweep-mv семантика (3d7f08bd).
- Инструментальные хвосты: npm-нога в пайплайн поезда (604c438f, P2), пробы CR-076
  харденинг (a1b07b34), zcode-адаптер gcw-<роль> (a0fc8a89), симлинк scripts/local-ci
  (3978a1fc), хаб-зеркала validate.py (0679b33b) — project:agent-plugins/gcw по слову
  владельца.
- Деферы из тела PR #541 (мемоизация, вторая sighting, tail-match name-поле).

## Delta log (append-only)
- 2026-12-18: файл создан координатором (центральная сессия, project:vesma); открыты
  волны R1–R3, носители назначены; гейт порядка: релиз-коммит R1 — после merge R2.
- 2026-12-18 (волна 2): слово владельца — двухуровневая модель (сессионные TL + их
  субагенты); открыта волна R5 (методичка: draft готов, канонизация в GCW —
  `task:methodology-two-level-coordination`); supplementary-директивы доставлены всем
  носителям.
- 2026-12-18 (волна 3): правка владельца — модель ТРЁХуровневая (L1 координатор /
  L2 сессия-TL / L3 субсессии), титул L1 — на архком; методичка v1.1, архком созыв
  18.12 (TL-председатель + PA + Agent Architect + SSE); вердикт → контракт + канонизация.
- 2026-12-18 (волна 4): архком вердикт — модель ПРИНЯТА (conditional, ратификация
  владельца): носитель L1 «GCW: Session Coordinator», клейм-механика, двухслойный канон,
  per-project, переходный пункт; методичка v1.2; протокол+контракт в
  ~/.gcw/architectural-committee/; канонизация = Phase 1 контракта (ждёт слова владельца).
- 2026-12-18/19 (волна 5, закрытие): RATIFIED — Phase 1 канонизации в работе
  ([gcw/canonization] sess_4d76d66c). R1 ЗАКРЫТ (6.23.4 — 4 канала + npm-догонка
  6.23.3 catchup-6.23.3), R2 ЗАКРЫТ (#543 91f518e, 🪦 носитель), R3 ЗАКРЫТ
  (#545 4e1d93a + #546 11587ac, независимый прогон L1 384/384, кандидат 6.23.5).
  Инфра: #542 roadmap, #544 док-правда. Хвосты — в Backlog.
