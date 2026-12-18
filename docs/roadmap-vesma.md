# Roadmap — vesma (живой файл, CR-067)

Одна живая дорожная карта проекта. Обновляется каждую волну; закрытие задачи без plan_ref
не принимается (CR-065). Формат: план-ID, даты, риск-ветки, not-doing, append-only delta log.

## Активные волны (открыты 2026-12-18)

### R1 — Релиз-поезд 6.23.4 (P0, план-ID `VESMA-R1`)
- **Что**: M-срез Phase 1 уже на main (df48d7f, PR #540/#541). Поезд: CHANGELOG `[6.23.4]`
  из `[Unreleased]`, бамп всех поверхностей (VERSION, README EN/RU, mcp-front.yaml,
  getting-started, npm package.json, pyproject, uv.lock), релиз-коммит, CI green на нём
  (гейт `pypi-publish.sh` fail-closed), тег v6.23.4, релиз-объект, PyPI оба пакета,
  CR-076 пробы 3/3, хаб parity (8 файлов версий + `manifests/vesma/6.23.4.sha256`),
  PATCH тела якорями ADR-0001 (hub-sha + verifier pin 0d672aea), plugin-sync install
  vesma 6.23.4 `--allow-live`, audit.
- **Носитель**: GWS-carrier сессия (project:vesma), прецедент 6.23.3
  (скрипты `/tmp/gws-carrier-6233/` живы на 18.12).
- **Гейт порядка**: релиз-коммит режется ТОЛЬКО после лендинга R2 — 6.23.4 везёт
  обогащённую HIM-матрицу согласованно.
- **Риск-ветка**: CI red на релиз-коммите → fix-forward на main; отказ PyPI-гейта
  (fail-closed) → resolve CI → повтор; тег не двигать (CR-078) — только patch.
- **Приёмка**: CR-076 3/3 + хаб parity + plugin-sync audit clean + ADR-0001 якоря в теле.

### R2 — HIM ре-вендоринг (P1, план-ID `VESMA-R2`)
- **Что**: вендоренная пин-копия `integrations/him.json` обновляется с базовой ревизии
  fc06b7464bb3 (22 поверхности) до обогащённой хаб-версии (хаб main 7127772: 80
  поверхностей / 7 харнесов, schema v2). Артефакты: обновлённый `him-pin.yaml`
  (hub_merge_sha / snapshot_date / sha256), пин-тест `tests/test_him_vendor.py` проходит
  без правок теста, живая проба doctor HIM-секции на установленной машине.
- **Носитель**: him-цепь сессия (project:vesma).
- **Гейт порядка**: merge ДО релиз-коммита R1.
- **Риск-ветка**: хаб-main ушёл вперёд 7127772 → пин на фактический обогащённый коммит
  с верифицированным sha256; `schema_version ≠ 2` → стоп, координация обеих ног
  (him.schema v2 не поднимать без координации — бриф §5).
- **Приёмка**: пин-тест зелёный, doctor читает обогащённую матрицу, PR merged.

### R3 — Phase 2 «самолечение», vesma-нога (P1, план-ID `VESMA-R3`)
- **Что** (контракт v1.1 §4 Phase 2 + §8 A2/A4,
  `/var/home/abyss/.gcw/architectural-committee/2026-12-18-integration-matrix-selfheal-contract.md`):
  healer `vesma doctor --fix` — перенос наших штампованных дублей (managed_by +
  inline-штамп/sidecar) в timestamp-бэкап `~/.local/share/vesma/backups/`; ТОЛЬКО
  artifact_surface; mcp.json хилеру запрещён; TOCTOU-метка «после рестарта»; dry-run
  дефолт; авто-откат при провале verify (композитный верификатор из контракта);
  append-only журнал. TTL 14д на бэкапы (A4). Ретайр copilot-таргета (~/.copilot/skills,
  тройная поверхность — A2). F2-doctor residual (FRESHNESS mixed-face). P3-хвосты ревью
  (карточка 0c678b3e) по мере ёмкости.
- **Носитель**: him-цепь сессия (project:vesma), wt/him-phase2.
- **Гейт порядка**: merge ПОСЛЕ закрытия поезда 6.23.4 (rebase на свежий main,
  кандидат 6.23.5).
- **Seam (документировать, не имплементить)**: hub-нога `plugin-sync heal` — foreign
  zone (agent-plugins), отдельная волна R4 (по слову владельца на кросс-проектный спавн).
- **Риск-ветка**: lifecycle/availability-код → security spot-check обязателен до merge;
  конфликт с контрактом → архком-касание.
- **Приёмка**: review-циклы сошлись, полный гейт TL (числа verify byte-for-byte),
  security spot-check PASS.

### R5 — Методичка трёхуровневой координации (P1, ВАЖНО — слово владельца 18.12, план-ID `VESMA-R5`)
- **Что**: центральное ядро межсессионной/межпроектной работы — модель **L1 центральная
  сессия-координатор → L2 сессия-носитель (координатор-ТехЛид + субагенты) → L3 субсессии**.
  **ВЕРДИКТ АРХКОМА 18.12 (conditional, ждёт ратификации владельца)**: носитель L1 — агент
  «GCW: Session Coordinator» (плагин gcw-session); клейм-механика мандатов обязательна;
  канон двухслойный; per-project; миграция без перезапуска; переходный пункт — L1 несёт
  центральная сессия проекта. Артефакты: методичка v1.2
  (`~/.gcw/methodology/two-level-session-coordination.md`), протокол + контракт
  `~/.gcw/architectural-committee/2026-12-18-session-coordination-model[-contract].md`,
  стор: 820bee99 (решение) + c8d9a109 (контракт).
- **Остаток (Phase 1 контракта)**: ратификация владельца → канонизация CR-045 (тело
  агента + always-on инструкция + registry + строка-индекс role-contracts + TL-амендмент
  + ADR, автор Agent Architect, гейт TL, публикация GWS) — кросс-проектная работа (GCW),
  по слову владельца. Борд-карта: `task:methodology-two-level-coordination` (project:gcw).

## Not-doing (осознанно не берём)
- a2a-orchestrator 1.2.0 и Ф2 (маркер рестарта) — слова владельца не прозвучали
  (переносились цепью cleanup-4).
- Ренейм vesmaro-agent→vesma-agent (решение 3ba2deb7) — зарегистрировано, не
  спланировано в волны.
- GCW-рудименты curator/processor/coordinator — project:gcw, owner gcw-tech-lead (2c5575b4).
- npm-токен ротация — владелец.

## Backlog (кандидаты след. волн)
- **R4** — hub-нога Phase 2: `plugin-sync heal` (cross-project спавн в agent-plugins,
  слово владельца).
- Резидуальные строки матрицы: agentSkillsLocations / skills-from-MCP / .claude-agents,
  hermes precedence — следующий HIM-проход.
- Деферы из тела PR #541 (мемоизация, вторая sighting, tail-match name-поле) —
  с волной R3.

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
