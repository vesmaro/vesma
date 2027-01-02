# Справочник CLI

**🌐 Language / Язык:** [English](../../en/user/cli-reference.md) · Русский

> Полная справка по командной строке `vesma`.

CLI — тонкая обёртка на Typer вокруг [`MemoryManager`](../architecture/overview.md#memorymanager). Использует Rich для вывода таблиц с цветами и является наиболее удобным способом работы с Vesma из оболочки.

Полный набор субкоманд определён в `src/vesma/cli/main.py`. Эта страница отражает то, что реально экспортирует источник — каждый пример здесь можно выполнить на чистой установке.

Пошаговое первое использование — в [getting-started.md](getting-started.md). Для программного доступа — [mcp-tools.md](mcp-tools.md) и [http-api.md](http-api.md).

---

## Синопсис

```text
vesma [GLOBAL-OPTIONS] SUBCOMMAND [SUBCOMMAND-OPTIONS] [ARGS]
# опции идут ПОСЛЕ слова субкоманды (до него они игнорируются)
```

| Субкоманда | Назначение |
|------------|------------ |
| [`add`](#add) | Создать новую запись в памяти |
| [`ingest`](#ingest) | Ингест внешнего контента: `ingest url URL` / `ingest file PATH` |
| [`search`](#search) | Гибридный поиск FTS5 + вектор |
| [`recall`](#recall) | Список последних записей; `recall agent` сужает до одного агента |
| [`tags validate`](#tags-validate) | Проверить контракт тегов по живому стору; код 1 при нарушениях |
| [`tags audit`](#tags-audit) | Найти нарушения контракта тегов; `--apply` лечит (только добавление) |
| [`workflow`](#workflow) | Жизненный цикл записи: `get` / `set` / `history` |
| [`delete`](#delete) | Мягкое удаление записи (tombstone; undelete в Stage 1 нет) |
| [`reown`](#reown) | ОПЕРАТОРСКАЯ переприсвоение владения записью (`--agent` + обязательный `--reason`, аудит-лог) |
| [`stats`](#stats) | Показать счётчики состояния |
| [`fts`](#fts) | Управление FTS5-индексом (`rebuild`) |
| [`processor`](#processor) | Управление фоновым конвейером: `status` / `run` / `start` / `stop` |
| [`reindex`](#reindex) | Переиндексация всех published-записей в векторном хранилище |
| [`filter`](#filter) | Запуск контекстного фильтра для записи |
| [`serve`](#serve) | Запустить HTTP API-сервер (FastAPI / Uvicorn) |
| [`mcp-server`](#mcp-server) | Запустить MCP stdio-сервер для VS Code Copilot |
| [`mcp-bridge`](#mcp-bridge) | Запустить stdio↔HTTP-мост MCP (фронт коннектора плагина) |
| [`migrate from-ai-brain`](#migrate-from-ai-brain) | Однократный импорт из устаревшей установки `ai-brain` |
| [`auth`](#auth) | Bearer-токены (`auth token`) и TOTP 2FA (`auth totp`) |
| [`integration`](#integration) | Развёртывание / проверка слоя интеграции (полный гайд: [integration-guide.md](integration-guide.md)) |
| [`completion`](#completion) | Установка shell-автодополнения (bash / zsh / fish) |
| [`doctor`](#doctor) | Диагностика установки (субкоманды `fix` / `paths` / `service` / `heal`; проверки: конфиг, база, vault, …) |
| [`service`](#service) | Служба Vesma (ПОЛЬЗОВАТЕЛЬСКИЙ профиль): `install` / `uninstall` + управление супервизором (`status` / `health` / `start` / `stop` / `restart` / `logs` / `run`); глаголы жизненного цикла принимают NAME или `--all` в топологическом порядке |
| [`service components`](#команды-компонентов) | Реестр компонентов: `install` / `update` / `configs` / `status` — канонический домен бывших топ-левел компонентных глаголов |
| [`system`](#system) | СИСТЕМНЫЙ профиль (FHS, root): `install` / `update` / `uninstall` — плюс `doctor` и `config` (`set --file` — единственная запись в conffile) |
| [`config`](#config) | Просмотр / валидация конфига ПОЛЬЗОВАТЕЛЬСКОГО профиля — только чтение (`show` / `validate` / `paths`) |
| [`self-update`](#self-update) | Семейство само-обновления приложения (`check` / `apply` / `timer` / `components`) — каноническое имя бывшего топ-левел `update` |
| [`export`](#export) | Экспорт записей в JSON / SQLite-бэкап (подробности: [export-import.md](export-import.md)) |
| [`import`](#import) | Импорт записей из файла экспорта (подробности: [export-import.md](export-import.md)) |
| [`logs`](#logs) | Просмотр трассировок пайплайна (`--task`, `--project`, `--follow`); `logs NAME` отвечает на старую компонентную привычку редиректом на `service logs` |
| [`sync`](#sync) | Пакетная federation-синхронизация: export / import (подробности: [sync.md](sync.md)) |
| [`meta-poll`](#meta-poll) | Опрос метаданных федерации: один проход поллера вручную (S2 фаза 2) |
| [`fetch`](#fetch) | Дозагрузка полных записей с пира федерации (S2 lazy fetch) |
| [`scanner`](#scanner) | Фоновый сканер секретов: `run` / `status` |
| [`graph`](#graph) | Жизненный цикл регистрации граф-проекта: `register` / `repoint` / `delete` |
| [`agent-token`](#agent-token) | Токены W3 AgentGateway: `issue` / `rotate` / `revoke` / `list` |
| [`backfill-embedding-ids`](#backfill-embedding-ids) | Проставить `memories.embedding_id` из векторного стора (search v2) |
| [`edge-stats`](#edge-stats) | Обслуживание таблицы feedback-фидбека edge_stats: `stats` / `purge` |
| [`integration memory`](#integration-memory) | Статус подключения памяти по харнесам — канонический домен бывшего `memory status` (ADR-0034) |
| [`awareness`](#awareness) | Нативный awareness-heartbeat: `get` / `set` (переключение режима) / `stats` (метрики гейта) |
| [`metrics`](#metrics) | Денежные метрики по turn-usage-плоскости: `baseline` / `session-type` |
| [`ledger`](#ledger) | Операторская поверхность Session Context Ledger: `status` / `verify` / `purge` / `close` / `disable` / `enable` |

> Группа `tags` также предоставляет `tags normalize` и `tags rename` (массовое переименование префиксов с dry-run); `migrate tags` — устаревший алиас для `vesma tags rename --from gcw: --to vesma: --no-dry-run`. Переименования проектных неймспейсов префикс подтипов не затрагивают. `vesma:` — канонический префикс хранения (переключение 6.0); старое написание `mnemos:` принимается как входной алиас везде (см. [tag-contract.md](tag-contract.md)).

### Скрытые устаревшие алиасы (CLI topology v2)

Дотопологические написания продолжают работать — то же поведение плюс однострочная подсказка `[deprecated]` в stderr, скрыты из `--help`; удаление не раньше 9.0. Канонический домен каждого описан в своём разделе ниже:

| Скрытое устаревшее написание | Канон |
|------------------------------|-------|
| `vesma install [NAME\|--all]` | `vesma service components install` |
| `vesma update [NAME\|--all]` | `vesma service components update` (флаговые формы само-обновления приложения живут на `vesma self-update`) |
| `vesma status [NAME]` | `vesma service components status` |
| `vesma configs [NAME]` | `vesma service components configs` |
| `vesma start\|stop\|restart NAME\|--all` | `vesma service start\|stop\|restart` |
| `vesma task-logs` | `vesma logs` |
| `vesma memory status` | `vesma integration memory` |
| `vesma service install\|uninstall\|update --system` | `vesma system install\|uninstall\|update` |

`vesma logs NAME` (старая привычка «логи компонента») — не ошибка и не тихая подмена: вьювер трасс по-прежнему печатается, плюс громкий редирект в stderr с именем `vesma service logs NAME` — канонического дома логов компонента.

---

## Глобальные опции

Большинство субкоманд принимают флаг `--config / -c` с путём к YAML-файлу. Порядок поиска:

1. Аргумент `--config` (если указан)
2. Переменная окружения `$VESMA_CONFIG` (канон с 5.3; написания 5.0–5.2 `VESMA_CONFIG` и 4.x `VESMA_CONFIG` с 6.0.0 больше не читаются)
3. `./config.yaml` в текущей рабочей директории
4. `~/.vesma/config.yaml`

```bash
vesma --help
vesma add --help
```

Остальные глобальные флаги — только `--version / -V` (показать версию) и `--verbose / -v` (DEBUG-логирование для `vesma serve` и `vesma mcp-server`). Чтобы изменить уровень логирования на постоянной основе, задайте `logging.level` в конфиге или переменную окружения:

```bash
VESMA_LOGGING__LEVEL=DEBUG vesma serve      # единственное читаемое написание (6.0.0 вывела из обращения VESMARO_* эпохи 5.0–5.2 и VESMA_* эпохи 4.x)
```

---

## Переменные окружения

Все настройки переопределяются через переменные окружения с префиксом `VESMA_` (канон с 5.3). Вложенные ключи разделяются `__`.

| Переменная (канон) | По умолчанию | Назначение |
|------------|-------------|------------ |
| `VESMA_CONFIG` | — | Путь к `config.yaml` |
| `VESMA_VESMA__DATA_DIR` | `~/.vesma/data` | БД SQLite + векторный индекс (каноническая форма) |
| `VESMA_VESMA__VAULT_PATH` | `~/.vesma/vault` | Директория зеркала Obsidian (каноническая форма) |
| `VESMA_VESMA__STRICT_TAG_CONTRACT` | `true` | Соблюдение схемы тегов M2 |
| `VESMA_API__HOST` | `127.0.0.1` | Адрес по умолчанию для `vesma serve` |
| `VESMA_API__PORT` | `8787` | Порт по умолчанию для `vesma serve` |
| `VESMA_SEARCH__HYBRID_ALPHA` | `0.5` | Вес вектора в RRF-слиянии |
| `VESMA_EMBEDDING__PROVIDER` | `nano` | `nano` (vesma-embed-v1, встроенная) / `onnx` / `ollama` / `sentence-transformers` |
| `VESMA_LLM__PROVIDER` | `ollama` | LLM для синтеза и контекстного фильтра |
| `VESMA_LLM__MODEL` | `qwen2.5:3b` | Имя LLM-модели |
| `VESMA_AUTO_COLLECT` | `0` | Установите `1` для включения режима auto-collect MCP |
| `VESMA_LOGGING__LEVEL` | `INFO` | Уровень логирования Python |

> **Выведенные из обращения написания: `VESMARO_*` (5.0–5.2) и `VESMA_*` (4.x).** Таблица выше перечисляет канонические имена `VESMA_*` — с 6.0.0 читается только они (двойной период ADR-0031 завершён; экспорт только устаревшего написания даёт значение по умолчанию). Короткие формы `VESMA_DATA_DIR` / `VESMA_VAULT__VAULT_PATH` — совместимые алиасы #139 для вложенных канонических имён; при конфликте вложенный канон побеждает.

> **Устаревшие алиасы.** Короткие формы появились до вложенного именования и сохранены для совместимости (#139). Работают обе формы. При конфликте каноническое имя переменной — как и явное значение в конфиг-файле — имеет приоритет над алиасом; алиас лишь заполняет пробел, который иначе достался бы значению по умолчанию.

---

## `add`

Создать новую запись в памяти (quick-capture). Ингест файлов и URL вынесен в сабкоманды — см. [`ingest`](#ingest) (реструктуризация CLI, волна W3: сабкоманда называет функцию, флаг только конфигурирует).

```text
vesma add [CONTENT] [OPTIONS]
```

| Опция | По умолчанию | Описание |
|-------|-------------|---------- |
| `CONTENT` (позиционный) | — | Текст для сохранения. Если не указан, читается из stdin. |
| `--title / -t` | авто | Краткий заголовок. Автогенерируется из контента, если не указан. |
| `--tags / -T` | `""` | Теги через запятую (напр. `project:test,agent:me,vesma:learning`). |
| `--file / -f` | — | Импортировать содержимое файла. Взаимоисключающее с `CONTENT` и `--url`. |
| `--url / -u` | — | Получить и сохранить URL. Требует тегов. |
| `--source / -s` | `cli` | Источник записи: `manual`, `web`, `file`, `mcp`, `obsidian`, `cli`, `rule`, `synthesized`. |
| `--type` | `note` | Тип записи: `note`, `fact`, `snippet`, `bookmark`, `conversation`, `session_context`. |
| `--dry-run` | `false` | Проверить теги и показать статистику контекстного фильтра без сохранения. С `--file` (устаревшим) — превью текста файла. |
| `--config / -c` | — | Путь к `config.yaml`. |

> **Устаревшие формы флагов: `--file / -f`, `--url / -u`.** Старые формы продолжают работать как скрытые депрекейтед-алиасы — поведение идентичное, плюс однострочный `[deprecated]`-хинт в stderr. Используйте `vesma ingest file PATH` / `vesma ingest url URL`; флаги не удаляются до 6.0.

> **Контракт тегов.** Каждая запись должна иметь `project:<slug>`, `agent:<slug>` и хотя бы один `vesma:<subtype>`. CLI соблюдает это в strict-режиме (по умолчанию). Полная схема — в [tag-contract.md](tag-contract.md).

### Примеры

```bash
# Встроенный контент
vesma add "Use uv, not pip" --tags "project:vesma,agent:tech-writer,vesma:learning"

# С заголовком
vesma add "Always validate SQL with parameterized queries" \
  --title "SQL safety rule" \
  --tags "project:vesma,agent:security,vesma:rule,severity:high"

# Из файла
vesma add --file ~/notes/architecture.md --tags "project:vesma,agent:tech-lead,vesma:decision"

# Из URL (загружает, извлекает, сохраняет)
vesma add --url https://example.com/article --tags "project:research,agent:user,vesma:learning"

# Из stdin
echo "Pinned CVE-2026-45829 in chromadb 1.5.9" \
  | vesma add --tags "project:vesma,agent:sre,vesma:bug-pattern,severity:medium"
```

---

## `ingest`

Ингест внешнего контента в хранилище памяти: веб-страница или текст локального файла. Сабкоманды несут поведение бывших `add --url` / `add --file` (реструктуризация CLI, волна W3).

### `ingest url`

Загрузить веб-страницу, извлечь основной текст и сохранить как запись памяти.

```text
vesma ingest url URL [OPTIONS]
```

| Аргумент / Опция | По умолчанию | Описание |
|------------------|-------------|---------- |
| `URL` (позиционный) | — | URL для загрузки, извлечения и сохранения. |
| `--tags / -T` | `""` | Теги через запятую. Обязательны (контракт тегов). |
| `--config / -c` | — | Путь к `config.yaml`. |

### `ingest file`

Сохранить текст локального файла как запись памяти.

```text
vesma ingest file PATH [OPTIONS]
```

| Аргумент / Опция | По умолчанию | Описание |
|------------------|-------------|---------- |
| `PATH` (позиционный) | — | Файл, чей текст сохраняется. |
| `--title / -t` | авто | Краткий заголовок. Автогенерируется из контента, если не указан. |
| `--tags / -T` | `""` | Теги через запятую. |
| `--source / -s` | `cli` | Источник записи (те же значения, что у `add`). |
| `--dry-run` | `false` | Проверить теги и показать статистику контекстного фильтра без сохранения. |
| `--config / -c` | — | Путь к `config.yaml`. |

### Примеры

```bash
# Из URL (загружает, извлекает, сохраняет)
vesma ingest url https://example.com/article --tags "project:research,agent:user,vesma:learning"

# Из файла
vesma ingest file ~/notes/architecture.md --tags "project:vesma,agent:tech-lead,vesma:decision"

# Превью статистики фильтра для файла без сохранения
vesma ingest file ~/notes/architecture.md --dry-run --tags "project:vesma,agent:tech-lead,vesma:decision"
```

---

## `search`

Гибридный поиск: FTS5 + вектор + Reciprocal Rank Fusion.

```text
vesma search QUERY [OPTIONS]
```

| Опция | По умолчанию | Описание |
|-------|-------------|---------- |
| `QUERY` (позиционный) | — | Строка поиска на естественном языке. |
| `--limit / -l` | `10` | Максимум результатов. |
| `--project / -p` | — | Ограничить одним проектом. |
| `--tags / -T` | — | Теги для фильтрации, через запятую. |
| `--include-raw / --published-only` | `--include-raw` | Включать записи `raw`/`processing` (по умолчанию) или ограничиться `published`. |
| `--status` | — | Фильтр по статусу (`raw`/`processing`/`processed`/`published`/`archived`); имеет приоритет над `--include-raw`. |
| `--threshold` | конфиг / встроенный порог | Минимальная семантическая релевантность (косинус векторной ноги) для результата без лексического совпадения. `0` отключает гейт для этого вызова. |
| `--config / -c` | — | Путь к `config.yaml`. |

Score — это слитый RRF-скор: 0.0 = нет совпадений, 1.0 = первое место. По умолчанию ищутся и сырые записи — только что добавленная запись остаётся `raw`, пока конвейер знаний её не опубликует; используйте `--published-only`, чтобы ограничить выдачу областью векторного индекса.

**Гейт релевантности.** CLI отбрасывает результаты без лексического (FTS) совпадения, чья сырая семантическая близость ниже порога, — мусорный запрос отвечает «нет релевантных результатов», а не возвращает весь стор. Порог берётся из вызова (`--threshold`), затем из `search.min_relevance` в конфиге (чистый порог; `0` = не задан), затем встроенный `0.70`, откалиброванный по bundled-модели nano. Полное отключение машинно — явный ключ `search.cli_relevance_gate: false` в конфиге; когда гейт скрыл часть, но не все результаты, CLI пишет, сколько скрыто.

### Примеры

```bash
# Простой поиск
vesma search "embedding model"

# С фильтром по проекту
vesma search "CVE" --project vesma --limit 20

# Широкий поиск
vesma search "decision" --limit 50
```

Для более широких возможностей запросов используйте HTTP API `POST /search` (см. [http-api.md#search](http-api.md#post-search--гибридный-поиск)).

---

## `recall`

Список последних записей, опционально ограниченный проектом. Per-agent recall — сабкоманда `recall agent` (реструктуризация CLI W2: сабкоманда называет функцию, флаг только конфигурирует).

```text
vesma recall [OPTIONS]
```

| Опция | По умолчанию | Описание |
|-------|-------------|---------- |
| `--project / -p` | — | Slug проекта для фильтрации. |
| `--limit / -l` | `10` | Максимум результатов. |
| `--config / -c` | — | Путь к `config.yaml`. |

Когда `--agent` передан **без** запроса, результат — N последних записей этого агента, упорядоченных по `created_at desc`. Это те же данные, которые возвращает MCP-инструмент [`vesma_agent_recall`](mcp-tools.md#vesma_agent_recall).

### Примеры

```bash
# 10 последних записей для любого агента
vesma recall

# Per-agent recall (M3)
vesma recall agent tech-writer

# Per-agent recall с запросом
vesma recall agent sre "deploy checklist"

# Комбинированный
vesma recall agent sre --project vesma --limit 25
```

---

## `tags validate`

Проверить контракт тегов по живому стору (SQLite-хранилище из `--config`). Каждая запись должна нести хотя бы один тег `project:*`, один `agent:*` и один тег-подтип (`vesma:*`; legacy `mnemos:*` тоже считается) — тот же контракт, что проверяют doctor в проверке «Tag contract» и `vesma tags audit`. Каждая нарушающая запись выводится с id, текущими тегами и списком недостающих префиксов.

```text
vesma tags validate [VAULT_PATH] [--config PATH]
```

| Аргумент / Опция | Описание |
|----------|---------- |
| `VAULT_PATH` (позиционный) | Устарел — принимается для обратной совместимости, не используется; скан всегда идёт по живому стору. |
| `--config / -c` | Путь к `config.yaml`. |

Код выхода — `1`, если есть нарушения, `0` на чистом сторе (удобно для CI). Массовое исправление — парная команда `vesma tags audit --apply`.

### Пример

```bash
# CI-гейт: ненулевой код выхода на сторе с нарушениями
vesma tags validate
```

---

## `tags audit`

Ищет в SQLite-хранилище записи, нарушающие контракт тегов, и лечит их по запросу. Каждая запись должна нести хотя бы один тег `project:*`, один `agent:*` и один `vesma:*` (тот же контракт, что проверяет doctor в проверке «Tag contract»); записи с нечитаемым tags-JSON тоже помечаются.

```text
vesma tags audit [--apply] [--limit N] [--json]
```

| Опция | По умолчанию | Описание |
|-------|-------------|---------- |
| `--apply` | `false` | Лечение: дописать недостающие префиксы контракта каждой неконформной записи. Только добавление — существующие теги никогда не удаляются. По умолчанию — отчёт без записи (dry-run). |
| `--limit / -l` | `0` | Ограничить число ПОКАЗЫВАЕМЫХ строк (`0` — показать все). Скан всегда покрывает всё хранилище. |
| `--json` | `false` | Вывести отчёт в JSON (для скриптов / CI). |

Политика лечения (идемпотентна по построению — второй запуск `--apply` ничего не лечит): нет `vesma:*` → `vesma:legacy`; нет `agent:*` → `agent:user`; нет `project:*` → значение колонки `project` этой записи, нормализованное в слаг (нижний регистр, пробелы → дефисы), или `project:unsorted`, если колонка пуста.

### Пример

```bash
# Только отчёт (по умолчанию)
vesma tags audit

# Вылечить хранилище
vesma tags audit --apply
```

---

## `workflow`

Управление жизненным циклом записи через автомат состояний, контролируемый на стороне сервера (`open`, `in-progress`, `blocked`, `resolved`, `done`, `withdrawn`). Автомат и его guardrail живут в `MemoryManager`; CLI лишь превращает нарушения в красную строку ошибки и код выхода 1.

### `workflow get`

Показать текущий статус workflow и владельца блокировки для записи.

```text
vesma workflow get MEMORY_ID
```

### `workflow set`

Перевести запись в новый статус workflow.

```text
vesma workflow set MEMORY_ID --to STATUS --actor ACTOR [OPTIONS]
```

| Опция | По умолчанию | Описание |
|-------|-------------|---------- |
| `MEMORY_ID` (позиционный) | — | Id целевой записи. |
| `--to` | — (обязательная) | Целевой статус: `open`, `in-progress`, `blocked`, `resolved`, `done`, `withdrawn`. |
| `--actor` | — (обязательная) | Свободный идентификатор актора (Phase 1 weak identity). |
| `--reason` | `""` | Человекочитаемая причина. Обязательна вместе с `--force`. |
| `--force` | `false` | Перекрыть блокировку другого актора (требует `--reason`). |
| `--config / -c` | — | Путь к `config.yaml`. |

### `workflow history`

Показать журнал переходов workflow для записи (новые сверху).

```text
vesma workflow history MEMORY_ID [OPTIONS]
```

| Опция | По умолчанию | Описание |
|-------|-------------|---------- |
| `MEMORY_ID` (позиционный) | — | Id целевой записи. |
| `--limit` | `50` | Максимум строк (новые сверху). |
| `--config / -c` | — | Путь к `config.yaml`. |

### Пример

```bash
ID=550e8400-e29b-41d4-a716-446655440000

vesma workflow set "$ID" --to in-progress --actor tech-writer
vesma workflow get "$ID"
vesma workflow history "$ID" --limit 20
```

### Связанные ресурсы

- MCP-инструмент: [`vesma_workflow`](mcp-tools.md#vesma_workflow)

---

## `delete`

Мягкое удаление записи: строка становится tombstone и исчезает со всех читающих поверхностей (search, list, recall, mesh export). Её эмбеддинг удаляется, потомки `derived_from` переводятся в карантин как lineage-broken. Одна запись с хеш-цепочкой попадает в журнал удалений — защищённый от подделки, проверяется `vesma doctor`. **Undelete в Stage 1 нет** — жёсткая очистка относится к следующей стадии.

```text
vesma delete MEMORY_ID [OPTIONS]
```

| Опция | По умолчанию | Описание |
|-------|-------------|---------- |
| `MEMORY_ID` (позиционный) | — | Целевая запись. Обязателен. |
| `--actor` | `owner-cli` | Операторская идентичность для записи в журнале. |
| `--reason` | `""` | Причина удаления (журнал). |
| `--yes` | `false` | Пропустить печатное подтверждение (скрипты). |
| `--config / -c` | — | Путь к `config.yaml`. |

Интерактивно CLI печатает превью (заголовок/контент, workflow-статус, проект/агент) и просит **ввести id записи** для подтверждения. Неинтерактивный stdin без `--yes` — громкий отказ. Уже tombstoned-запись — идемпотентный no-op, а не ошибка.

Коды выхода: `0` удалено (включая идемпотентный no-op) · `1` неизвестный id, несовпадение подтверждения/прерывание или отказ менеджера.

### Пример

```bash
vesma delete 550e8400-e29b-41d4-a716-446655440000 --reason "превосходено записью 814af2b0"
vesma delete "$ID" --yes   # скриптовое удаление
```

---

## `reown`

ОПЕРАТОРСКАЯ команда (вне MCP-плоскости): переприсвоить владение записью другому агенту. Мотивация — карточки борда, созданные до 6.10.0 под легаси-identity (`agent:tech-lead`): живой токен такие записи мутировать не может (`vesma_workflow set` отказывает даже с `force` — ownership ≠ lock), оператор переприсваивает запись вместо подмены identity.

```text
vesma reown MEMORY_ID --agent SLUG --reason TEXT
```

| Опция | По умолчанию | Описание |
|-------|-------------|---------- |
| `MEMORY_ID` | — | Целевая запись. |
| `--agent` | — | Новый владелец — слаг из неймспейса `agent:` (обязателен). |
| `--reason` | — | Причина переприсвоения (обязательна) — попадает в аудит-лог, не в саму запись. |

Правила:

- перезаписывается ТОЛЬКО тег `agent:` (старый удаляется, новый ставится); `project:` / `vesma:` / `specialist:` / `task:` и свободные теги не трогаются;
- tombstoned-записи и неизвестные id — громкий отказ (код 1);
- команда вне MCP-плоскости (off-plane, `identity=None`): неймспейс-гейты W3 здесь не срабатывают по дизайну — одобренная административная лазейка для легаси-строк, а не обход плоскостных гейтов;
- после reown `vesma_workflow set` работает под новым владельцем.

### Пример

```bash
vesma reown 550e8400-e29b-41d4-a716-446655440000 --agent harness-new --reason "legacy board hygiene, hand over to live team"
```

---

## `stats`

Показать счётчики состояния Vesma и ключевые пути.

```text
vesma stats [OPTIONS]
```

| Опция | По умолчанию | Описание |
|-------|-------------|---------- |
| `--config / -c` | — | Путь к `config.yaml`. |

### Ключи вывода

| Ключ | Значение |
|------|--------- |
| `status` | Всегда `ok` (сигнал живости) |
| `version` | Версия Vesma запущенного сервера (например `6.1.0`) |
| `update_available` | Сводка проверки обновлений: `installed`, `latest`, `dist`, `update_available`, `checked_at` (кэш 24 ч) |
| `data_dir` | Разрешённая директория данных |
| `vault_path` | Разрешённая директория vault |
| `total` | Общее количество записей (любой статус) |
| `by_status` | Словарь `raw` / `processing` / `processed` / `published` / `archived` |
| `vectors` | Количество векторов в локальном векторном индексе (`vectors.db`) |
| `projects` | Словарь «slug проекта → число записей» |
| `filter` | Состояние контекстного фильтра: `auto_filter`, счётчики `filtered`/`unfiltered`, средний процент сокращения, разбивка по профилям |
| `embedding_status` | Провайдер эмбеддингов, число векторов, флаг деградации |
| `processor` | Состояние конвейера знаний: глубины очередей, `pipeline_states`, время последней обработки |
| `doc_chunk_cache_version` | Consumer-facing счётчик инвалидации doc-chunk-кэша CCR (ADR-0027) |
| `search_health` | Доступность FTS и вектора, режим поиска, флаг осиротевших векторов |

### Пример

```bash
vesma stats
# status: ok
# version: 6.0.0
# update_available: {'installed': '6.0.0', 'latest': '6.0.0', 'dist': 'vesma-memory-server',
#   'update_available': False, 'checked_at': '2026-10-06T10:04:51+00:00', 'stale': False}
# data_dir: /home/you/.vesma/data
# vault_path: /home/you/.vesma/vault
# total: 142
# by_status: {'archived': 2, 'processed': 23, 'published': 117}
# vectors: 117
# projects: {'vesma': 97, 'gcw': 32, ...}
# filter: {'auto_filter': True, 'filtered_count': 140, 'unfiltered_count': 2,
#   'avg_reduction_pct': 0.83, 'by_profile': {'docs': 95, 'default': 44, 'code': 1}}
# embedding_status: {'provider': 'nano', 'vectors_indexed': 117, 'degraded': False}
# processor: {'queue_depth': 0, 'legacy_queue_depth': 0, 'refine_queue_depth': 0,
#   'pipeline_states': {'legacy': 37, 'refined': 105}, 'last_processed_at': '...'}
# doc_chunk_cache_version: 0
# search_health: {'fts_available': True, 'vector_available': True, 'mode': 'hybrid',
#   'orphaned_vectors': False}
```

---

## `fts`

Обслуживание FTS5-индекса — группа подкоманд с одним глаголом: `rebuild`.

```text
vesma fts rebuild
```

Прежняя позиционная форма (`vesma fts ACTION`) не изменилась — написание `rebuild` то же. Голая форма `vesma fts` показывает справку по подкомандам; неизвестный глагол — ошибка использования (exit 2).

### Пример

```bash
vesma fts rebuild
# ✓ FTS5 index rebuilt: 142 rows indexed
```

---

## `processor`

Управление фоновым процессором (конвейером знаний) — группа подкоманд: просмотр очереди, ручной проход, запуск и остановка фонового цикла.

```text
vesma processor status|run|start|stop
```

| Подкоманда | Описание |
|------------|---------- |
| `status` | Глубина очереди, время последней обработки, флаг запуска. |
| `run` | Один синхронный проход конвейера (cluster → synthesize → quality gate → publish). |
| `start` | Запустить фоновый процессор. |
| `stop` | Остановить. |

Сводка `run` сообщает счётчики `clusters`, `synthesized`, `published` и `failed_quality_gate`.

Прежняя позиционная форма (`vesma processor ACTION`) не изменилась — написания глаголов те же. Голая форма `vesma processor` показывает справку по подкомандам; неизвестный глагол — ошибка использования (exit 2).

### Пример

```bash
vesma processor run
#   clusters: 3
#   synthesized: 3
#   published: 2
#   failed_quality_gate: 1
```

### Связанные ресурсы

- HTTP-эквивалент: [`POST /process`](http-api.md#post-process--запустить-end-to-end-пайплайн)

---

## `reindex`

Пересобрать векторный индекс для всех published-записей — каждая запись `published` заново векторизуется и обновляется в `vectors.db`. Используйте после включения эмбеддингов или смены модели.

```text
vesma reindex [OPTIONS]
```

| Опция | По умолчанию | Описание |
|-------|-------------|---------- |
| `--batch-size / -b` | `100` | Размер батча эмбеддингов. |
| `--config / -c` | — | Путь к `config.yaml`. |

### Пример

```bash
vesma reindex --batch-size 50
#   total: 120
#   indexed: 120
#   failed: 0
```

---

## `filter`

Запустить контекстный фильтр (M10) для записи и показать очищенный контент со статистикой сокращения. С `--all` фильтр перезапускается для всех записей с агрегированной сводкой.

```text
vesma filter [MEMORY_ID] [OPTIONS]
```

| Опция | По умолчанию | Описание |
|-------|-------------|---------- |
| `MEMORY_ID` (позиционный) | — | Запись для фильтрации. Опустите при использовании `--all`. |
| `--profile / -p` | автоопределение | `log`, `terminal`, `code`, `docs`, `web` или `default`. |
| `--budget / -b` | — | Токенный бюджет для обрезки. |
| `--all` | `false` | Перезапустить фильтр для ВСЕХ записей; существующий `clean_content` перезаписывается свежим выводом фильтра. |
| `--config / -c` | — | Путь к `config.yaml`. |

> Повторная фильтрация с другим профилем даёт другой `clean_content`. Фильтр идемпотентен только при том же профиле.

### Пример

```bash
vesma filter 550e8400-e29b-41d4-a716-446655440000 --profile terminal
# ✓ Filtered: 550e8400-e29b-41d4-a716-446655440000
#   profile: terminal
#   clean_content:
#   ...
```

### Связанные ресурсы

- [context-filter.md](context-filter.md) — профили, этапы конвейера, автофильтр
- MCP-инструмент: [`vesma_filter`](mcp-tools.md#vesma_filter)

---

## `backfill-embedding-ids`

Проставить `memories.embedding_id` из векторного стора (search v2, issue #313). Дописи до v2 колонку не заполняли (в живой БД NULL в каждой строке) — векторная нога при этом находила записи по id памяти и работала, так что колонка диагностическая. Операция идемпотентна; все новые записи штампуются автоматически начиная с search v2.

По умолчанию dry run: сначала прогон без `--apply`, смотрим счётчики, потом повтор с `--apply`.

```text
vesma backfill-embedding-ids [--apply]
```

| Опция | По умолчанию | Описание |
|-------|-------------|---------- |
| `--apply` | `false` | Записать штампы. Без него команда только сообщает счётчики. |
| `--config / -c` | — | Путь к `config.yaml`. |

Вывод: `vectors in store` / `missing embedding_id` / `stamped` / `already set (skipped)`. Код выхода `0` в обоих режимах (dry run — превью, а не сбой).

### Пример

```bash
vesma backfill-embedding-ids             # dry run — только счётчики
vesma backfill-embedding-ids --apply     # проставить
```

---

## `edge-stats`

Обслуживание таблицы feedback-фидбека `edge_stats` (захват used/rejected, ADR-0030 A0). Бывшая «голая» форма (`vesma edge-stats`, выполнявшая `stats`) теперь показывает эту справку — субкоманду нужно писать явно.

### `edge-stats stats`

Отчёт только для чтения: строки по типам против глобального капа, включён ли захват фидбека, штамп последней очистки. Дополняйте `purge`, когда таблица приближается к капу. Код выхода `0`.

### `edge-stats purge`

Удалить САМЫЕ СТАРЫЕ строки сверх явно указанного удержания `--keep-last` — единственный операторский путь уменьшения append-only таблицы. Выполняется одной обслуживающей транзакцией, очистка штампуется в meta-аудит. Автоматического выселения НЕТ: по достижении глобального капа захват просто перестаёт принимать события, пока оператор не выполнит purge.

```text
vesma edge-stats purge --keep-last N [--apply]
```

| Опция | По умолчанию | Описание |
|-------|-------------|---------- |
| `--keep-last / -k` | — | Обязательна. Выживает N САМЫХ НОВЫХ строк, всё старое удаляется. Значения по умолчанию нет by design — оператор называет удержание явно. |
| `--apply` | `false` | Выполнить очистку. По умолчанию dry run: отчёт, что было бы удалено. |
| `--config / -c` | — | Путь к `config.yaml`. |

Коды выхода: `0` stats / dry run / очистка · `1` нет `--keep-last` или отрицательное значение.

### Пример

```bash
vesma edge-stats stats
vesma edge-stats purge --keep-last 100000          # dry run
vesma edge-stats purge --keep-last 100000 --apply  # выполняет
```

---

## `serve`

Запустить HTTP API-сервер Vesma (FastAPI / Uvicorn).

```text
vesma serve [OPTIONS]
```

| Опция | По умолчанию | Описание |
|-------|-------------|---------- |
| `--host` | `settings.api.host` (127.0.0.1) | Адрес привязки. |
| `--port` | `settings.api.port` (8787) | Порт привязки. |
| `--log-file` | — | Переопределить путь к лог-файлу из конфига; передача флага включает файловое логирование. |
| `--config / -c` | — | Путь к `config.yaml`. |

Сервер использует `uvicorn[standard]` (HTTP/1.1 + WebSockets). Количество воркеров берётся из `settings.runtime.uvicorn_workers`.

> **Безопасность.** Привязка по умолчанию — `127.0.0.1`. Не открывайте этот порт в публичную сеть без обратного прокси с аутентификацией. См. [security.md](../admin/security.md).

### Mesh-сервер (нативный wiring)

При `mesh.enabled: true` в конфиге `vesma serve` дополнительно поднимает gRPC-сервер `MnemosCore` на настроенном Unix-сокете **в том же процессе**, рядом с HTTP API — бинарий `mnemos-mesh` диалит этот сокет. На старте пишется одна строка: `mesh server listening on <path>`. По `SIGINT`/`SIGTERM` uvicorn сначала дрейнит HTTP, затем gRPC-сервер дрейнит (grace 2 с) и удаляет файл сокета.

```yaml
mesh:
  enabled: true
  socket_path: /run/vesma/core.sock
  # Групповой доступ для shared-volume деплоев (Kubernetes fsGroup,
  # compose `user: <uid>:<gid>`): сокет 0660 / каталог 0770 вместо
  # owner-only 0600 / 0700 — mesh-бинарий может диалить сокет под другим
  # uid в той же gid.
  socket_group_access: true
```

При `mesh.enabled: false` (по умолчанию) команда ведёт себя ровно как раньше — только uvicorn.

#### TCP-нога mesh (опционально, W2.5 dual-mode)

При `mesh.tcp.enabled: true` (требует `mesh.enabled: true`) **тот же** gRPC-сервер дополнительно слушает TCP с mesh-CA mTLS (ADR-0019): каждый вызывающий обязан предъявить клиентский сертификат, цепляющийся к mesh CA (`RequireAndVerifyClientCert`) — анонимный TLS отбивается на handshake. На старте пишется одна строка: `mesh tcp leg listening on <bind>:<port>`. Неудавшийся bind роняет процесс (fail-fast, ADR-0019 поправка 3c — k8s-probe на 8790 намеренно нет). По умолчанию `bind: 127.0.0.1` — Phase 1 (сайдкар); Phase 2 (standalone mesh) открывает `0.0.0.0` + ingress-правило NetworkPolicy как явное действие оператора.

```yaml
mesh:
  enabled: true
  tcp:
    enabled: true          # по умолчанию false — TCP-порта нет вовсе
    port: 8790             # 0 = эфемерный (только тесты/диагностика)
    bind: 127.0.0.1
    tls:
      # Ключ для чарта (ADR-0019 поправки 3d/3e): имя k8s Secret с листом
      # идентичности mnemos-core (mnemos-core-grpc-tls, общий mesh CA).
      # Для самого процесса информационное — читаются только файлы ниже.
      existing_secret: mnemos-core-grpc-tls
      # Смонтированные PEM-пути (из этого Secret) — контракт деплоя:
      cert_file: /etc/vesma/mesh-tls/tls.crt   # лист идентичности mnemos-core
      key_file: /etc/vesma/mesh-tls/tls.key
      ca_file: /etc/vesma/mesh-tls/ca.crt      # mesh CA — trust root клиентских серт
```

Опционально пинится fingerprint клиентского серта mesh-ноды на пира (`federation.peers.<id>.mtls_cert_fingerprint`, формат `sha256:<hex>` от DER-листа) — симметрично peer-ноге mesh; валидный mesh-CA серт от другой ноды тогда отклоняется с `PERMISSION_DENIED`.

### Примеры

```bash
# Привязка по умолчанию
vesma serve

# Привязка к локальной сети (dev-машина в домашней сети)
vesma serve --host 0.0.0.0 --port 8000

# С кастомным конфигом
vesma serve --host 127.0.0.1 --port 9000 --config /etc/vesma/config.yaml

# Включить файловое логирование без правки конфига
vesma serve --log-file ~/.vesma/logs/serve.log
```

Полная поверхность HTTP API документирована в [http-api.md](http-api.md). Swagger UI доступен по адресу `http://HOST:PORT/docs`.

---

## `meta-poll`

Один проход опроса метаданных федерации (S2 фаза 2, poll-first). Это тот же путь, который фоновый цикл выполняет на каждом тике — но один раз, в foreground, со сводкой по пирам: для ручных запусков и диагностики.

```text
vesma meta-poll [OPTIONS]
```

| Опция | По умолчанию | Описание |
|-------|--------------|----------|
| `--peer` | все цели опроса | Опросить только этот пир (должен быть целью `meta_poll`). |
| `--config / -c` | — | Путь к `config.yaml`. |

По каждому пиру команда вызывает mesh-CLI (`mnemos-mesh sync-meta --config <mesh.yaml> --peer <id> --json [--since <rev>]`), парсит JSON-страницу и импортирует записи in-process через гейтовый upsert (`upsert_index_entries` с `sender_peer_id`): действуют no-federate-тег, title-блоклист, origin-guard и LWW-разрешение конфликтов. **Только метаданные**: путь опроса трогает `federation_index` и таблицу watermark'ов поллера, но никогда `memories` и пайплайн. Успешный проход печатает строку вида:

```text
✓ peer=vesma-B fetched=12 accepted=10 rejected_by_gate=1 stale=1 pages=1 latest_rev=47
```

Код выхода `1`, если хотя бы один опрошенный пир упал (ненулевой exit CLI, битый JSON, таймаут) — ошибка фиксируется в `federation_poll_state.last_error` и повторяется на следующем проходе; watermark (`since_rev`) двигается только при успехе.

### Фоновый цикл (`federation.meta_poll`)

Фоновый поллер работает внутри `vesma serve` как asyncio-задача и **выключен по умолчанию** — конфиг без ключа `meta_poll` парсится без изменений, поведение процесса бит-в-бит как раньше (S1 / S2 фаза 1).

```yaml
federation:
  meta_poll:
    enabled: true                      # по умолчанию false — явный opt-in
    interval_seconds: 300              # по умолчанию 300; клэмпится в [60, 86400]
    peers: all                         # "all" (все ключи federation.peers) или явный список
    mesh_config_path: /etc/vesma/mesh.yaml  # ОБЯЗАТЕЛЕН при enabled (передаётся CLI как --config)
    mesh_bin: mnemos-mesh              # имя бинарника (PATH) или абсолютный путь
```

Примечания:

- `enabled: true` без `mesh_config_path` — ошибка конфига (fail-fast на старте). Явный список `peers` с неизвестным id — тоже ошибка конфига: опечатка не должна превращаться в молча пропущенный пир.
- Watermark по пиру персистится после каждой успешно импортированной страницы, поэтому рестарт (или падение) посреди пира возобновляется ровно после последней потреблённой строки; следующий запрос несёт `--since <watermark>`. Страницы с `has_more: true` chained-атся сразу (до 10 страниц на пира за тик).
- Ошибка одного пира никогда не останавливает цикл: она логируется на INFO, пишется в `federation_poll_state.last_error`, и пир повторяется на следующем тике (интервал и есть backoff).
- При `runtime.uvicorn_workers > 1` каждый worker-процесс держит свой поллер — импорты идемпотентны (LWW), так что это лишние запросы, но не порча данных; `serve` печатает предупреждение.

---

## `fetch`

S2 lazy fetch, явная команда: дозагрузка полных записей с пира-источника. Зеркало индекса несёт только метаданные; команда разрешает каждый `--id` в пир-источник (federation index), показывает план, запрашивает интерактивное подтверждение `y/N` (или `--yes`), тянет компактные записи через mesh-CLI и импортирует их в-процессе тем же путём, что и WriteMemory (ACL, гейт дублей, модерация, сканер секретов). Требует `federation.fetch.mesh_config_path` в конфиге.

```text
vesma fetch --id fed:<agent>:<uuid> [--id ...] [--yes]
```

| Опция | По умолчанию | Описание |
|-------|-------------|---------- |
| `--id` | — | Id federation-записи (`fed:<agent>:<uuid>`); повторяйте для нескольких записей. |
| `--yes` | `false` | Пропустить интерактивное подтверждение. Обязательна, когда stdin не TTY. |
| `--config / -c` | — | Путь к `config.yaml`. |

Итоговая строка сообщает `fetched / imported / duplicates / gated / not_found / skipped / errors`. Отказы политикой импорт-гейта (`gated`) — предупреждения, а не сбои: сам fetch прошёл. Случай «каждый id разрешился в локальный skip» печатает явный вердикт «nothing to fetch» (код 0) — скрипт никогда не примет skip за молчаливый успех.

Коды выхода: `0` загружено/импортировано, все в гейте или полный skip-no-op · `1` нет `--id`, `federation.fetch.mesh_config_path` не задан, mesh-федерация недоступна в этой установке (нет gRPC-стабов), отклонённое/невозможное подтверждение, ошибка разрешения или хотя бы одна запись не загрузилась/не импортировалась.

### Пример

```bash
vesma fetch --id fed:codey:1e2d3a4b-0000-4000-8000-000000000001 --yes
```

---

## `sync`

Пакетная federation-синхронизация Phase 0 — перенос общих проектов между двумя экземплярами vesma файловыми батчами. Операторский, офлайн-путь: сам vesma сетевых вызовов не делает (перенос — вне полосы: rsync / scp / общий том). Полный гайд: [sync.md](sync.md).

### `sync export`

Записать общие проекты (из конфига `federation.shared_projects` или явным списком `--shared-projects`) в `--output` одним компактным payload `vesmaro.federation.v1` — с фильтрацией модерацией, редактированием секретов и анонимизацией PII.

```text
vesma sync export [OPTIONS]
```

| Опция | По умолчанию | Описание |
|-------|-------------|---------- |
| `--output / -o` | `vesma-sync.json` | Путь к файлу (абсолютный рекомендуется). |
| `--encrypt` | `false` | AES-256-GCM. Парольная фраза читается из переменной окружения `VESMA_EXPORT_PASSPHRASE`. |
| `--shared-projects` | значение из конфига | Слаги проектов через пробел или запятую (перекрывает конфиг). |
| `--dry-run` | `false` | Собрать payload и напечатать сводку; файл НЕ писать. |
| `--config / -c` | — | Путь к `config.yaml`. |

### `sync import`

Слить компактный payload на ПРИНИМАЮЩЕМ экземпляре — идемпотентно по id записи: повторный импорт того же файла — no-op, повторные попытки после частичного прогона безопасны.

```text
vesma sync import SOURCE [OPTIONS]
```

| Опция | По умолчанию | Описание |
|-------|-------------|---------- |
| `SOURCE` (позиционный) | — | Файл компактного payload. Обязателен. |
| `--passphrase-env` | `VESMA_EXPORT_PASSPHRASE` | Имя переменной окружения с парольной фразой расшифровки. |
| `--dry-run` | `false` | Проверить без записи. |
| `--config / -c` | — | Путь к `config.yaml`. |

Коды выхода: `0` export/import чисто (dry run тоже `0`) · `1` отказ export (например, не заданы общие проекты) или ошибки по записям импорта.

### Пример

```bash
vesma sync export --shared-projects project-a project-b --encrypt
# scp vesma-sync.json peer:
vesma sync import ./vesma-sync.json
```

---

## `mcp-server`

Запустить MCP-сервер Vesma через **stdio** для VS Code Copilot (или любого MCP-совместимого клиента).

```text
vesma mcp-server [OPTIONS]
```

| Опция | По умолчанию | Описание |
|-------|-------------|---------- |
| `--config / -c` | — | Путь к `config.yaml`. |

Сервер говорит на JSON-RPC 2.0 через stdin/stdout. TCP-порт отсутствует. Процесс блокируется до EOF или `Ctrl+C`.

### Примеры

```bash
# Прямой вызов (для отладки)
vesma mcp-server

# С режимом auto-collect
VESMA_AUTO_COLLECT=1 vesma mcp-server

# Из VS Code (сниппет mcp.json)
```

```jsonc
{
  "servers": {
    "vesma": {
      "type": "stdio",
      "command": "vesma",
      "args": ["mcp-server"]
    }
  }
}
```

Полный список инструментов — в [mcp-tools.md](mcp-tools.md), развертывание в харнес — в [integration-guide.md](integration-guide.md).

---

## `mcp-bridge`

Запустить stdio↔HTTP-мост MCP — транспортный фронт command-коннектора плагина хаба (волна «один организм»). Каждый MCP-запрос харнеса по stdio пересылается на каноническую loopback-плоскость инжектора, ответ возвращается без изменений: носитель идентичности — нет собственной авторизации, нет мутации тел, цель только loopback.

```text
vesma mcp-bridge [OPTIONS]
```

| Опция | По умолчанию | Описание |
|-------|-------------|---------- |
| `--config / -c` | — | Путь к `config.yaml`. |

Апстрим берётся из `VESMA_URL` (по умолчанию `http://127.0.0.1:8789/mcp/`); любой не-loopback адрес отвергается на старте — мост отдаёт токен харнеса своей цели, и внешняя цель стала бы эксфильтрацией. Токен харнеса идёт через env `VESMA_TOKEN` или `VESMA_TOKEN_FILE` (строка `VESMA_TOKEN=...`; по умолчанию `~/.secrets/vesma-zcode.env`) — никогда не argv и не файл, который пишет эта команда. Пересылка только инструментов: `tools/list` и `tools/call` релеятся 1:1.

### Примеры

```bash
# То, что исполняет vesma-connector.sh плагина хаба после ensure + сверки версий
VESMA_URL=http://127.0.0.1:8789/mcp/ vesma mcp-bridge
```

Список инструментов — в [mcp-tools.md](mcp-tools.md). Канонический sync-on-connect шим живёт upstream в `integrations/mcp/vesma-connector.sh` и поставляется поканально в хабе [vesmaro/agent-plugins](https://github.com/vesmaro/agent-plugins) (`plugins/vesma/<flavor>/mcp/vesma-connector.sh`).

---

## `migrate from-ai-brain`

Однократная миграция с устаревшей установки `ai-brain` (M13).

```text
vesma migrate from-ai-brain [OPTIONS]
```

| Опция | По умолчанию | Описание |
|-------|-------------|---------- |
| `--source` | `~/.ai-brain` | Директория данных устаревшего ai-brain (должна содержать `ai_brain.db`). |
| `--vault` | `~/brain-vault` | Vault устаревшего ai-brain (зеркало Obsidian). |
| `--dry-run` | `false` | Показать что будет мигрировано, без записи. |
| `--config / -c` | — | Путь к `config.yaml`. |

Мигратор:

- Преобразует устаревшие значения `source` (напр. `telegram` → `mcp`).
- **Патчит контракт тегов** — каждая устаревшая запись получает `project:legacy`, `agent:unknown`, `vesma:legacy`, если они отсутствуют.
- Сохраняет исходный `status` (`raw` / `processing` / `processed` / `published` / `archived`).
- Мигрирует столбцы `content_ru` / `content_en` в `metadata` (без потери данных).
- Мигрирует `parent_ids` в `metadata.parent_ids`.

### Примеры

```bash
# Сначала dry run (рекомендуется)
vesma migrate from-ai-brain --dry-run

# Реальный запуск с путями по умолчанию
vesma migrate from-ai-brain

# Из восстановления архива
vesma migrate from-ai-brain --source /tmp/restore/.ai-brain --vault /tmp/restore/brain-vault
```

Вывод — однострочная сводка:

```text
✓ Memories migrated: 1 247
✓ Vault files migrated: 1 247
```

При наличии `Errors: N` список `summary.errors` (выводится в stderr на уровне DEBUG) укажет, какие строки упали. Как правило, это строки с повреждённой схемой — их можно игнорировать или исправить вручную в SQLite.
---

## `migrate-store`

Переносит хранилище 5.x в макет 6.0: `vesma.db`, канонические теги `vesma:*`, слаг `project:vesma`, секция конфига `vesma:`, дом `~/.vesma/` (ADR-0044). **Только явно**: `--from` и `--to` обязательны — discovery никогда не выбирает хранилище за вас. **По умолчанию dry-run**: без `--apply` команда печатает план (пути и счётчики) и ничего не пишет. Гейты безопасности на `--apply`: сначала снимается и проверяется снапшот через SQLite backup-API; живой сокет или удерживаемая блокировка БД — громкий отказ; trust-маркер `mnemos:no-federate` остаётся байт-стабильным (никогда не переписывается); отчёт печатает только пути и числа, никогда содержимое записей. Повторный запуск на уже мигрировавшем хранилище — ГРОМКИЙ ОТКАЗ (код выхода 7, `AlreadyMigratedError`, запинен тестами store-migration), никакой тихой повторной мутации. Каждый `--apply` безусловно перепминтит идентичность назначения (ADR-0058 §4 — новый дом хранилища = новый инстанс; флаг opt-out отклонён архкомом): отчёт печатает перепминт `old → new`, а цена объявляется в stdout — агентные токены с `aud=<old>` инвалидируются до запуска ротатора токенов.

### Опции

| Опция | Описание |
|---|---|
| `--from PATH` | **Обязательна.** Явный исходный дом хранилища (например, `~/.mnemos` или дом эпохи 6.0 `~/.local/share/vesma/core`). |
| `--to PATH` | **Обязательна.** Явный целевой дом хранилища (макет 6.0, например `~/.vesma`). Не должен существовать вовсе — любой уже существующий таргет (даже пустой каталог) отказывается на этапе плана. |
| `--apply` | Выполнить миграцию. Без неё: read-only план. |
| `--json` | Машиночитаемый отчёт (только пути и числа). |

### Пример

```
$ vesma migrate-store --from ~/.mnemos --to ~/.vesma          # только план
$ vesma migrate-store --from ~/.mnemos --to ~/.vesma --apply  # выполнение (повторный запуск откажет с кодом 7)
```

### См. также

- [ADR о миграции хранилища](../../project/adr/0044-store-migration.md)
- [Ранбук миграции](../admin/runbooks/migrate.md)

---

## `export`

Записать переносимый бэкап стора: JSON (метаданные; совместим с federation-payload) или полный снимок SQLite — опционально со сжатием (`gzip` / `zstd`) и шифрованием (AES-256-GCM). Tombstoned-строки ВКЛЮЧАЮТСЯ (CLI — операторская поверхность: сквозная достоверность, Stage 1 delete). Полный гайд: [export-import.md](export-import.md).

```text
vesma export [OPTIONS]
```

| Опция | По умолчанию | Описание |
|-------|-------------|---------- |
| `--output / -o` | `vesma-export.json` | Путь к файлу. |
| `--format / -f` | `json` | `json` или `sqlite`. |
| `--compress` | `none` | `none` / `gzip` / `zstd`. |
| `--encrypt` | `false` | AES-256-GCM. Без `--passphrase-file` парольная фраза запрашивается интерактивно (скрыто, с повтором). |
| `--passphrase-file` | — | Читать парольную фразу из этого файла. |
| `--project` / `--agent` | — | Фильтр по слагу проекта / агента. |
| `--status` | — | Фильтр по статусу: `raw` / `processing` / `processed` / `published` / `archived`. |
| `--tags` | — | Теги через запятую. `mnemos:` принимается как входной алиас канонического префикса `vesma:`. |
| `--since` / `--until` | — | Только записи, созданные/обновлённые после/до этой ISO-даты. |
| `--dry-run` | `false` | Проверить входные данные и фильтры без записи. |
| `--config / -c` | — | Путь к `config.yaml`. |

Коды выхода: `0` экспортировано или dry run · `2` неверная дата `--since` / `--until` (ошибка параметра).

### Пример

```bash
vesma export -o backup.json --project vesma --status published
vesma export -o snapshot.sqlite -f sqlite --compress zstd --encrypt --passphrase-file ~/vesma-export-pass
```

---

## `import`

Импорт записей из файла экспорта. **Безопасный режим по умолчанию — merge**: идемпотентно по id записи, `--overwrite` обновляет уже существующие строки. **Restore СНАЧАЛА УДАЛЯЕТ ВСЁ** — без `--confirm` команда отказывает, а `--backup-dir` снимает страховочный снапшот текущей БД перед перезаписью. Опции можно ставить до или после позиционного файла (плоская команда — опции и аргумент свободно перемешиваются).

```text
vesma import SOURCE [OPTIONS]
```

| Опция | По умолчанию | Описание |
|-------|-------------|---------- |
| `SOURCE` (позиционный) | — | Файл экспорта для импорта. Обязателен. |
| `--mode / -m` | `merge` | `merge` (идемпотентно) или `restore` (разрушительно). |
| `--overwrite` | `false` | Обновлять существующие записи в режиме merge. |
| `--confirm` | `false` | Подтверждение разрушительного restore (обязательна для этого режима). |
| `--dry-run` | `false` | Проверить файл без записи. |
| `--passphrase-file` | — | Читать парольную фразу расшифровки из этого файла. |
| `--backup-dir` | — | Бэкап текущей БД сюда перед restore. |
| `--trusted-restore` | `false` | Оператор утверждает, что экспорт — доверенный собственный бэкап: server-minted ключи канон-линии (checkpoint-штампы, canon-конверты, canon-предупреждения) сохраняются дословно. По умолчанию ввод считается НЕДОТРУСТОВАННЫМ — эти ключи вырезаются из каждой строки, чтобы подделанный checkpoint dedup-ключ или canon-конверт никогда не попал в стор «как будто от сервера». |
| `--config / -c` | — | Путь к `config.yaml`. |

Коды выхода: `0` импортировано / dry run · `1` restore без `--confirm` или ошибки по записям импорта (печатаются первые десять).

### Пример

```bash
vesma import ./backup.json --dry-run
vesma import ./backup.json                    # merge (идемпотентно)
vesma import ./backup.json -m restore --confirm --backup-dir ~/vesma-pre-restore
```

---

## `auth`

Управление API-токенами и TOTP 2FA (ADR-0014). Две подгруппы: `auth token` (bearer-токены) и `auth totp` (второй фактор). Секреты токенов хранятся хешированными в SQLite рядом с записями памяти.

### `auth token create`

Выпустить новый bearer-токен и показать его **один раз**.

| Опция | По умолчанию | Описание |
|-------|-------------|---------- |
| `--name / -n` | — | Человекочитаемая метка. |
| `--expires / -e` | — | Срок в ISO-8601, напр. `2027-01-01`. Даты без часового пояса нормализуются к UTC. |
| `--no-totp` | `false` | Создать токен, пригодный к использованию напрямую как bearer без flow login/verify/session (устанавливает `totp_required=false`). По умолчанию токены требуют TOTP. |
| `--config / -c` | — | Путь к `config.yaml`. |

### `auth token list`

Список всех токенов — только id и метаданные, никогда секреты.

### `auth token revoke TOKEN_ID`

Безвозвратно отозвать токен (позиционный аргумент `TOKEN_ID`).

### `auth totp`

| Субкоманда | Обязательные опции | Назначение |
|------------|--------------------|----------- |
| `enroll` | `--token-id` | Сгенерировать TOTP-секрет и вывести provisioning URI + ASCII QR (если доступен). Требует `VESMA_API__TOTP_MASTER_KEY` для шифрования секрета. |
| `disable` | `--token-id` | Удалить TOTP-секрет у токена (отключает 2FA для него). |
| `test` | `--token-id`, `--code` | Проверить 6-значный код против сохранённого секрета (smoke-тест для оператора). |

### Пример

```bash
vesma auth token create --name "laptop" --expires 2027-01-01
# ✓ Token created:
#   token_id : 7c9e6679-7425-40de-944b-e07fc1f90ae7
#   bearer   : <открытый токен — сохраните сейчас, повторно он не показывается>
```

---

## `agent-token`

Управление токенами W3 AgentGateway (ADR-0018-T §5): короткоживущие Ed25519-подписанные токены, которыми агенты аутентифицируются на пирах федерации. `issue` выпускает токен (открытый текст показывается один раз), `rotate` заменяет живой токен с льготным окном, `revoke` мгновенно вносит в denylist, `list` показывает только метаданные — значений токенов здесь нет и быть не может. Ключ подписи создаётся при первом использовании в каталоге данных (переопределение: `federation.agent_token_key_path`).

### `agent-token issue`

```text
vesma agent-token issue --agent ID --node ID [OPTIONS]
```

| Опция | По умолчанию | Описание |
|-------|-------------|---------- |
| `--agent` | — | Id агента (харнеса) — sub токена. Обязательна. |
| `--node` | — | Id узла шлюза — aud токена (привязка к узлу). Обязательна. |
| `--scope` | `read` | Гранты через запятую: `read`, `rw`, `project:<slug>` (сужает токен). |
| `--ttl-hours` | `8` | TTL токена в часах; максимум 24 (TM §3). |
| `--config / -c` | — | Путь к `config.yaml`. |

Печатается только подписанный открытый текст — стор хранит лишь метаданные выпуска. Скопируйте сейчас (файл 0600, никогда не в переменных окружения и аргументах CLI); повторно он показан не будет. Строка `token` выводится с soft_wrap: она остаётся одной логической строкой — важно для скриптового извлечения.

### `agent-token rotate`

```text
vesma agent-token rotate --agent ID [--grace-minutes N]
```

Выпускает свежий токен для `--agent` (новый jti) и оставляет СТАРЫЙ рабочим `--grace-minutes` (по умолчанию 5, TM §5), чтобы завершились идущие задачи, — по истечении окна старый jti попадает в denylist. Новый открытый текст печатается один раз. Стандартная гигиеническая операция — выполняйте регулярно для каждого агента.

### `agent-token revoke`

```text
vesma agent-token revoke (--jti ID | --agent ID)
```

Мгновенная запись в denylist (TM §5) — аварийный рубильник: отозванный jti отвергается сразу, без льготного окна. Ровно одна из `--jti <id>` (один токен) или `--agent <id>` (все живые токены агента): передача обеих громко отказывается, а не молча выбирает одну.

### `agent-token list`

```text
vesma agent-token list [--json]
```

Аудит-вью: jti, агент, node/aud, scope, iat, exp, статус (`live` / `grace` / `grace-expired` / `expired` / `revoked`). Таблица обрезает длинные jti под терминал; `--json` печатает по одному полному JSON-объекту на строку (JSONL, удобно для скриптов) — чтобы скормить точный `--jti` в `revoke`.

Коды выхода: `0` успех · `1` ошибки — проблема с ключом подписи, ошибка выпуска/ротации, неизвестный или уже отозванный jti, отсутствие или конфликт селекторов revoke.

### Пример

```bash
vesma agent-token issue --agent codey --node gw-1 --scope read,project:vesma
vesma agent-token list --json
vesma agent-token rotate --agent codey --grace-minutes 10
vesma agent-token revoke --agent codey   # ответ на компрометацию: все живые токены
```

---

## `integration`

Развёртывание и проверка интеграционного пака Vesma (инструкции, скиллы, промпты, MCP-регистрация) в обнаруженных на машине харнесах агентов (ADR-0035). `detect` печатает найденные харнессы и их пути; `--dry-run` поддерживают `setup`, `update` и `uninstall`, а `--home` для кросс-окружений принимает каждый глагол. Полный гайд с примерами — в [integration-guide.md](integration-guide.md).

```text
vesma integration detect [--home PATH]
vesma integration setup [OPTIONS]
vesma integration update [--target NAME] [--dry-run] [--home PATH]
vesma integration verify [--target NAME] [--home PATH]
vesma integration uninstall [--target NAME] [--dry-run] [--home PATH]
```

| Сабкоманда | Назначение |
|------------|------------|
| `detect` | Показать обнаруженные харнессы и пути развёртывания. Только чтение — префлайт перед `setup` / `update`; так же проверяется, что видит `--home`. |
| `setup` | Полное развёртывание хоста в ОДИН непромптовый проход: файлы пака во ВСЕ обнаруженные харнессы + MCP-регистрация + подключение MCP-инструментов к агентам. Идемпотентно — повторный запуск обновляет устаревшие файлы, не дублируя. Сбой на одной цели сообщается громко и никогда не блокирует остальные (#448). Код выхода `3` — сработал A1-гейт носителя (см. ниже). |
| `update` | Обновить уже развёрнутые файлы до текущей версии пака; по штампу версии трогаются только файлы с устаревшим штампом. Код выхода `3` — сработал A1-гейт носителя (см. ниже). |
| `verify` | Сравнить развёрнутые файлы с поставляемым паком: `installed` (версия) / `stale` / `missing`. Exit 0 — всё актуально, 1 — есть stale или missing. Health-гейт для пака наравне с `doctor`. |
| `uninstall` | Удалить ТОЛЬКО файлы со штампом версии пака (обеих поколений); созданные пользователем файлы никогда не удаляются. Также снимает зарегистрированную паком запись MCP-сервера (чужие записи не трогаются). |

Опции `setup`:

| Опция | По умолчанию | Описание |
|-------|--------------|----------|
| `--target / -t <имя>` | все обнаруженные | Развёртывание только в указанные харнессы; повторяемо (`all` принимается). |
| `--dry-run` | `false` | Показать, что будет развёрнуто, без записи. |
| `--no-mcp` | `false` | Пропустить MCP-регистрацию. |
| `--no-wire-agents` | `false` | Пропустить подключение MCP-инструментов к агентам. |
| `--select a,b` | — | Сузить подключение агентов до перечисленных имён. |
| `--precise` | `false` | Использовать индивидуальные `vesma/vesma_*` имена инструментов вместо wildcard `vesma/*`. |
| `--home <каталог>` | `~` | Развёртывание в альтернативный домашний каталог (кросс-окружения). |

У `update`, `verify`, `uninstall` общий набор `-t/--target`, `--dry-run` (кроме `verify`), `--home` — семантика та же.

**A1-гейт носителя (код 3, `setup` и `update`).** Когда живой плагинный носитель владеет поверхностью, CLI никогда не пишет рядом с ним. Носитель СТАРШЕ этого релиза — или тот, чью свежесть невозможно ДОКАЗАТЬ (нечитаемый манифест или cross-scheme строка версии; отчёт говорит «freshness unknown» и никогда «старше релиза»), — отказывает прогону с redirect-отчётом, называющим поверхность, носитель (версия, дом) и точную команду владеющего канала; команда завершается кодом `3`. Ничто не исполняется за вас: кэш харнесса zcode обновляет `plugin-sync install`; синхронизируемые store плагинов vscode/copilot обновляются релизным поездом хаба agent-plugins (локальной vesma-команды для них нет). Проба носителя за гейтом машинная: обслуживаемый дом, его distrobox-сиблинги (`~/.distrobox/*/home`) и дополнительные дома из `VESMA_INTEGRATION_EXTRA_HOMES` — только чтение.

```bash
# Префлайт: что найдено и куда развёлся бы пак
vesma integration detect

# Полное развёртывание хоста (файлы + MCP + агенты), без вопросов
vesma integration setup

# Показать развёртывание без записи
vesma integration setup --dry-run

# Только конкретные харнессы
vesma integration setup --target copilot --target zcode

# Проверить после обновления пакета
vesma integration verify

# Обновить устаревшие файлы пака
vesma integration update --dry-run

# Снять пак (только штампованные файлы)
vesma integration uninstall --dry-run
```

---

## `completion`

Установить shell-автодополнение для CLI `vesma`. Vesma использует собственный движок дополнения (скрытая команда `vesma __complete`): установщик пишет per-shell скрипты, которые опрашивают живое дерево команд, поэтому команды, вложенные подкоманды (любая глубина), имена опций и значения опций/enum дополняются **вместе с описаниями**. Описания показывают zsh и fish; readline в bash не умеет отображать описания вовсе — bash дополняет только значения.

Без аргументов оболочка определяется автоматически из `$SHELL`, скрипт дополнения записывается в `~/.vesma/completion/vesma.<shell>`, а в rc-файл добавляется одна защищённая строка `source` (`~/.bashrc` / `~/.zshrc` — размещайте её после `compinit`; fish автоматически подхватывает свою директорию дополнений). Скрипты привязываются к имени вызванного бинарника (`vesma`) плюс легаси-псевдонимы, реально присутствующие на PATH (`vesma`, и `vesma`, если установлен), — Tab работает для любого способа вызова. Идемпотентно — каждый запуск перезаписывает скрипты и оставляет ровно одну каноническую строку source, мигрируя ВСЕ легаси-формы: старые строки `eval "$(… --show-completion …)"`, однострочники и `if [ -f … ]; then source …; fi` блоки до ребрендинга (`vesma.bash`/`vesma.bash`), устаревшие комментарии-маркеры.

Гарантии целостности: правки rc выполняются с учётом блоков и с валидацией. Миграция легаси-форм работает с целыми shell-конструкциями — найденная строка `if …; then` удаляет весь блок if/then(/else)/fi целиком, а осиротевшие управляющие строки (`fi`, `then`, `else`, `done`), оставшиеся от старых частичных правок, тоже вычищаются, поэтому наполовину удалённый легаси-блок больше не может сломать разбор остатка rc (rc с ошибкой разбора молча отключает всё, что ниже повреждения, — включая автодополнение). После каждой записи rc результат проверяется через `bash -n` (или `zsh -n`, если установлен zsh; fish проверки не требует), и при отказе разбора исходное содержимое восстанавливается байт-в-байт, а установщик завершается с ненулевым кодом. `vesma doctor` сообщает о том же повреждении как предупреждение Completion с точным номером и текстом сбойной строки.

```text
vesma completion [SHELL] [OPTIONS]
```

| Аргумент / опция | По умолчанию | Описание |
|------------------|--------------|---------- |
| `SHELL` (позиционный) | авто из `$SHELL` | `bash`, `zsh` или `fish`. |
| `--show-instructions` | `false` | Показать шаги ручной установки для всех поддерживаемых оболочек; файлы не изменяются. |

### Пример

```bash
vesma completion bash
# ✓ Installed bash completion → /home/you/.vesma/completion/vesma.bash
#   Source line added to /home/you/.bashrc
#   Restart your shell or run: source /home/you/.bashrc
```

После перезапуска оболочки (показан zsh — описания видны в меню):

```zsh
vesma tags <TAB>
# validate  -- Validate tag contract across an existing vault.
# normalize -- Normalize project:/agent: tag case to lowercase across all memories.
# rename    -- Bulk rename tags matching `--from <prefix>` → `--to <prefix>`.
# audit     -- Scan for tag-contract non-conformance; optionally heal.
```

> Проверить установку можно в любой момент через `vesma doctor` — проверка «Completion» проходит, когда файл скрипта существует, rc-файл содержит каноническую строку source и скрипт привязывает основное имя программы; иначе выдаётся предупреждение с точной командой исправления.

---

## `doctor`

Проверки состояния Vesma: конфигурация, директория данных, vault, БД SQLite, векторное хранилище, MCP-сервер, слой интеграции, shell-автодополнение, подключение агентов, контракт тегов.

```text
vesma doctor [OPTIONS]
vesma doctor fix [--dry-run] [--json]
vesma doctor paths [--json]
vesma doctor service [--json]
vesma doctor heal [--apply] [--json] [--home PATH]
```

| Опция | По умолчанию | Описание |
|-------|-------------|---------- |
| `--json` | `false` | Вывести результаты в JSON (для скриптов / CI) вместо таблицы. |

Коды выхода: `0` — все проверки пройдены (проверки со статусом `skip` — неприменимы к этой машине — считаются пройденными), `1` — одна или несколько провалены, `2` — только предупреждения.

> **Системный близнец и root-строка.** ТОТ ЖЕ проход дополнительно зарегистрирован как [`vesma system doctor`](#system) (видимый; один модуль — две двери, без развилки логики); первичная запись — L1 `vesma doctor`. Doctor никогда не эскалируется и не переключает цель сам: в root-шелле (euid 0) он по-прежнему диагностирует пути ПОЛЬЗОВАТЕЛЬСКОГО профиля так, как их видит root, поэтому отчёт открывается строкой дезамбигуации G2 — с найденными конфигом и data-каталогом и указанием, что СИСТЕМНЫЙ профиль (`/etc/vesma` + `/var/lib/vesma`) — отдельная установка, которой владеют `vesma system install/uninstall/update`. Строка никогда не попадает в `--json` (payload остаётся чистым для скриптов).

> У `doctor` нет опции `--config`; конфиг читается из `$VESMA_CONFIG` (написания `VESMA_CONFIG` эпохи 5.0–5.2 и `VESMA_CONFIG` эпохи 4.x с 6.0.0 больше не читаются) или стандартного пути поиска (`./config.yaml`, `~/.vesma/config.yaml`).

### `doctor paths`

Показывает все пути, которые использует Vesma, разрешённые из конфига и окружения:

```bash
vesma doctor paths
# ── Paths ─────────────────────────────────────
#   Root          ~/.vesma
#   Config        ~/.vesma/config.yaml
#   Data dir      ~/.vesma/data
#   DB            ~/.vesma/data/vesma.db
#   Vault         ~/.vesma/vault
#   Logs          ~/.vesma/logs/vesma.log
#   Cache         ~/.vesma/cache
#   Completion    ~/.vesma/completion
#   MCP config    ~/.config/Code/User/mcp.json
```

Используйте для проверки консолидированной структуры `~/.vesma/` после обновления или миграции. С `--json` объект путей выводится для скриптов.

### `doctor service`

Проверка установки службы (layout v1 §3.10, DR-01…DR-30): манифесты компонентов, venv, юнит, окружение. **Read-only по контракту**: находка несёт серьёзность OK / WARN / FAIL и готовую команду исправления, но doctor сам ничего не исполняет. Коды выхода: `0` — всё OK, `1` — есть FAIL, `2` — только предупреждения. `--json` отдаёт находки для скриптов / CI. Харденинг ADR-0058 добавляет три проверки: DR-28 — дисциплина происхождения юнитов (юнит `vesma*` без штампа `vesma:generator=` — рождён мимо инсталлера), DR-29 — ручная политика рестартов (`Restart=always` + `StartLimitIntervalSec=0` на юнитах core-класса; паттерн инжектора освобождён намеренно, SEC-04) и DR-30 — дубль идентичности (один instance-id заявлен несколькими домами хранилища — WARN класса blocker, исправление — `vesma migrate-store`).

```bash
vesma doctor service
vesma doctor service --json
```

### `doctor fix`

Исправляет проверки уровня WARN на месте (устаревшая интеграция → `integration update`, неподключённые агенты → `vesma integration setup`, отсутствие MCP-регистрации → MCP setup); затем затронутые проверки запускаются повторно, и сообщается новый статус. `--dry-run` показывает предполагаемые исправления без их выполнения. `--json` добавляет списки `fixed` / `fix_skipped` в JSON-вывод.

```bash
# Только предпросмотр
vesma doctor fix --dry-run

# Применить исправления
vesma doctor fix

# CI: машиночитаемый вердикт, без исправлений
vesma doctor --json
```

> **Устаревшие формы флагов.** `vesma doctor --fix` и `vesma doctor --paths` продолжают работать (скрипты могут на них опираться), но стали скрытыми алиасами субкоманд `fix` / `paths` и печатают однострочное предупреждение об устаревании в stderr. Переходите на субкоманды.

### `doctor heal`

Самолечение (Phase 2): переносит НАШИ штампованные дубли-артефакты (префикс `vesma-*` + штамп `vesma-integration`) со skills-поверхностей (`~/.agents/skills`, `~/.copilot/skills`, `~/.zcode/skills`) в timestamp-бэкап (`~/.local/share/vesma/backups/skills-prune-<UTC>`), когда слоем владеет живой плагинный носитель. По умолчанию — dry-run-превью: `--apply` исполняет план; `--json` отдаёт машиночитаемые plan/outcome; `--home` направляет команду самолечения в альтернативный home (кросс-окружения; на двухдомовых машинах — HOST-дом плюс distrobox-боксы — проба видит соседние distrobox-дома, а поверхности дома вне охвата лечатся отдельным прогоном на каждый дом с наведённым на него `--home`). Жёсткие границы: `mcp.json`, любые MCP/конфиг-файлы и все vendor-state поверхности — только чтение по конструкции; отказ там — это отказ, а не правка. Каждый отчёт несёт пометку «verify after restart» для поверхностей, которые живые харнесы могли закэшировать. Коды выхода: `0` — healed / чисто / нечего лечить без пропусков; `1` — отказы (mcp/config-guard, fail-closed матрица, provenance-гейт мутации) либо дефект проверки с автоматическим откатом; `2` — только предупреждения: out-of-scope штампованные записи либо честные skip-строки под `--apply` (re-read штампа по TOCTOU / отказ rename); `3` — полый владеющий носитель — носитель владеющей грани, обнаруженный БЕЗ skills-payload, — отказывает свои поверхности на этапе ПЛАНА, они не получают ни одного переноса; почините его командой владеющего канала из отчёта (например, `plugin-sync install` для кэша zcode) и запустите снова; приоритет над `1`/`2`.

```bash
# Превью плана — ноль мутаций
vesma doctor heal

# Исполнить план
vesma doctor heal --apply

# CI: машиночитаемые plan/outcome
vesma doctor heal --json

# Альтернативный home (кросс-окружения)
vesma doctor heal --home /path/to/alt-home
```

---

## `health`

Функциональные проверки работоспособности поверхностей Vesma — работает ли функциональность продукта прямо сейчас: roundtrip записи/поиска в памяти, compress/retrieve в CCR, цикл assemble/usage, статус графов кода, свежесть recall, транспорт сервиса, проводка хуков. Контраст, который стоит держать в голове: [`doctor`](#doctor) отвечает на вопрос «цела ли УСТАНОВКА», `vesma health check` — «работает ли функциональность продукта».

```text
vesma health [OPTIONS]          # тот же проход, что `vesma health check`
vesma health check [OPTIONS]
vesma health trends [OPTIONS]
```

| Опция (`check`) | По умолчанию | Описание |
|--------|---------|-------------|
| `--json` | `false` | Вывести закреплённый JSON-объект `vesma.health.v1` вместо текстовой таблицы (чистый payload на stdout; notices — на stderr). |
| `--probe ID` | все | Запустить только эти пробы реестра (повторяемая; порядок реестра сохраняется). Неизвестный id — ошибка использования (exit 2), а не молчаливый пропуск пробы. |
| `--deep` | `false` | Включить тяжёлые необязательные варианты проб (крупнее синтетические payload-ы, шире окна поиска). |
| `--store/--no-store` | `--store` | Записать этот запуск в стор истории метрик (тот же metrics sidecar; мастер-выключатель: `health_check.store_history`); `--no-store` пропускает запись только для этого запуска. |
| `--snapshot` | `false` | Записать ОДНУ ограниченную карточку в память с сводкой этого запуска (конфиг-умолчание: `health_check.snapshot_to_memory`). |
| `-c, --config PATH` | — | Путь к config.yaml. |

| Опция (`trends`) | По умолчанию | Описание |
|--------|---------|-------------|
| `--out PATH` | stdout | Записать автономный офлайн HTML-отчёт трендов (инлайн CSS/SVG-спарклайны, статус-полоса, таблица данных; рендерится без сети) в PATH вместо текстовой таблицы. |
| `--last N` | `100` | Отрисовать N самых свежих строк проб (новые сверху; ограничено окном стора 1..1000). |
| `-c, --config PATH` | — | Путь к config.yaml. |

Коды выхода (`check`): `0` — нет FAIL (WARN/SKIP допустимы), `1` — одна или несколько проб провалились, `2` — ошибка конфигурации/использования (выключенная поверхность, неизвестный `--probe` id, невалидный конфиг). Коды выхода (`trends`): `0` — история отрисована или честно пуста, `2` — ошибка конфигурации/использования.

Пробы: `store_roundtrip` (память: записать пробную строку с nonce-тегом, найти поиском, удалить), `compress_retrieve` (CCR: сжать синтетический текст, получить оригинал обратно вместе с его marker-метаданными, проверить строгие негативы — bogus-хеш, wrong-issuer-валидация, hash-only отказ под strict), `assemble_usage` (выдаётся `metrics_id` и принимается `usage_report` с пустым touched-списком), `graph_status` (read-only статус зарегистрированных графов — никогда не реиндексирует), `recall_recency` (записывает возраст верхнего результата; WARN при инверсии свежести; никогда не FAIL), `transport` (достижимость локального сервиса; SKIP без запущенного супервизора), `hooks_wiring` (информационная). Не сконфигурированная в этой установке поверхность — SKIP; FAIL означает «сконфигурирована, но сломана».

> Запуски с включённой историей пишут по одной строке на пробу в тот же metrics sidecar, что использует vitals-плоскость; `vesma health trends --out health.html` отрисовывает накопленную картину. `trends` только читает — никогда не запускает пробы и не гейтится `health_check.enabled`.

### Примеры

```bash
vesma health check                                # полный проход, текстовый отчёт
vesma health check --json                         # скриптовый проход, закреплённая схема
vesma health check --probe compress_retrieve --probe graph_status
vesma health check --snapshot                     # + одна карточка-сводка в память
vesma health trends --out health.html --last 200  # офлайн HTML по истории
```

Конфиг-ручки (`config.yaml`):

```yaml
health_check:
  enabled: true            # false = вся поверхность отказывает с exit 2
  store_history: true      # записи запусков в metrics sidecar
  snapshot_to_memory: false
  snapshot_project: vesma
  timeout_s: 10.0
  probes:
    transport: false       # пер-пробный тоггл; неизвестные id громко валят загрузку конфига
```

---

## `metrics`

Денежные метрики по turn-usage-плоскости (nhi-15) — только чтение над каждым стором, который читает. (HTTP-эндпоинты дашборда — другая поверхность: [metrics.md](metrics.md).)

### `metrics baseline`

Денежный базлайн за последние `--days`: медианы/p90 токенов на ход и на сессию, USD/день по версионируемой тарифной таблице, разбивка по типам сессий и доля кэшированного ввода. Источник: собственная `turn_usage`-плоскость sidecar или явный ledger харнеса через `--from-harness` (СТРОГО только чтение — базлайн никогда не мутирует стор, который читает). Пустая плоскость — громкое NO-DATA (`n/a`), никогда ноль; неизвестные модели ПОМЕЧАЮТСЯ в таблице, но не оцениваются. Каждый прогон пишет JSON-снапшот в `<data_dir>/baselines/`; `--by-harness` добавляет разрез по харнесам (в JSON-снапшоте он есть всегда).

```text
vesma metrics baseline [OPTIONS]
```

| Опция | По умолчанию | Описание |
|-------|-------------|---------- |
| `--days / -d` | `7` | Длина окна в днях (1–400), конец — сейчас (UTC). |
| `--from-harness` | — | Читать ходы из ledger харнеса (например, ZCode `db.sqlite`) — строго только чтение. |
| `--no-snapshot` | `false` | Не писать JSON-снапшот. |
| `--by-harness` | `false` | Напечатать разрез по `harness_id`: USD/день + медианы на ход. |
| `--config / -c` | — | Путь к `config.yaml`. |

Коды выхода: `0` отчёт напечатан · `1` источник базлайна недоступен · `2` `--days` вне 1–400 (ошибка параметра).

### `metrics session-type`

Операторская ось ручной классификации: пометить сессию `task` / `chat` / `background` или снять метку значением `unclassified`. Пишет в born-final таблицу `session_labels` metrics sidecar; `--list` печатает текущие метки. Базлайн группирует непомеченные сессии под `unclassified`.

```text
vesma metrics session-type SESSION task|chat|background
vesma metrics session-type --list
```

Коды выхода: `0` помечено / снято / напечатано · `1` нет metrics sidecar (сначала хотя бы раз запустите сервер) или сбой записи в него · `2` нет аргументов или неизвестный тип сессии.

### Пример

```bash
vesma metrics baseline --days 30 --by-harness
vesma metrics session-type sess_abc123 task
vesma metrics session-type --list
```

---

## `ledger`

Операторская поверхность Session Context Ledger (VESMA-R14.1): статус по сессиям, побайтовая верификация, каскадная очистка, закрытие жизненного цикла и пер-проектный opt-out. Ни одна команда никогда не показывает содержимое строк — только счётчики и id. Все субкоманды принимают `--config` (короткой формы `-c` у этой группы нет).

### `ledger status`

Глобальные счётчики ledger (строки / байты / redactions, `max_total_bytes`, `ttl_days`) плюс панели serving и TTL, затем сводка по сессиям (строки, байты, диапазон seq). `--project` / `--session` сужают сводку.

```text
vesma ledger status [--project SLUG] [--session ID]
```

### `ledger verify SESSION --project PROJECT`

Побайтовая верификация строк сессии: перерасчёт SHA-256 каждой строки по байтам на диске и сверка с выпущенным `content_hash` — проверка нулевых потерь, на которую опирается компакт-поток. `--project` обязательна.

```text
vesma ledger verify SESSION --project PROJECT
```

### `ledger purge SESSION --project PROJECT [--force]`

Каскадная очистка одной сессии: строки памяти, их чанковые векторы, FTS-записи и счётчики — журнальная строка без содержимого. Разрушительна по природе: печатное подтверждение id сессии обязательно, кроме случая `--force`.

```text
vesma ledger purge SESSION --project PROJECT [--force]
```

### `ledger close SESSION --project PROJECT --agent AGENT [--note TEXT]`

Закрытие жизненного цикла (R14.4): сброс роли `close` и ротация закрытия — цепочка запечатывается (`closed_at` в каждой строке сессии), serving-курсор уходит в отставку, активные указатели ротируются. Закрытая сессия перестаёт быть живой serving-целью, но её данные сохраняются: purge и TTL-очистка — отдельные поверхности, close ничего не удаляет. Привязка к идентичности: `--agent` должен совпасть с привязкой сессии — первый «закрыватель» непривязанной сессии становится её байндером, а чужой агент на привязанной сессии получает отказ без единого изменения. `--note` по умолчанию `"Session closed."`.

```text
vesma ledger close SESSION --project PROJECT --agent AGENT [--note TEXT]
```

### `ledger disable --project PROJECT` / `ledger enable --project PROJECT`

Пер-проектный opt-out: `disable` — flush-ы отказывают, session-канал для проекта молчит; `enable` снимает отказ. Глобальный выключатель `vesma.session_ledger.enabled` остаётся авторитетным в обе стороны.

```text
vesma ledger disable --project PROJECT
vesma ledger enable --project PROJECT
```

Коды выхода: `0` успех · `1` нет `--project` / `--agent`, несовпадение подтверждения, несовпадение хеша в verify или запрещённое закрытие.

### Пример

```bash
vesma ledger status
vesma ledger verify sess_abc123 --project vesma
vesma ledger close sess_abc123 --project vesma --agent codey --note "волна закрыта"
```

---

## `integration memory`

Отчёт о статусе memory-switch (ADR-0034, MS-0) в каноническом доме с CLI
topology v2 — слой харнесов принадлежит домену `integration`. Отчёт только
для чтения о подключении памяти по каждому харнесу: ничего не пишет, в сеть
не ходит; MCP-конфиги читаются только для перечисления КЛЮЧЕЙ серверов
(никогда — env-значений или командных строк), маркеры хранилища показываются
как существование + время изменения. Диагностика «на каком движке памяти
на самом деле работает мой агент?».

```text
vesma integration memory [OPTIONS]
```

| Опция | Умолчание | Описание |
|-------|-----------|----------|
| `--target / -t <имя>` | все обнаруженные | Сузить до конкретных харнесов; можно повторять. |
| `--home <каталог>` | `~` | Осмотреть альтернативный домашний каталог. |

По каждому харнесу в таблице: состояние пака (штампы: attached / stale /
missing), MCP-регистрация (есть ли запись сервера `vesma`, плюс внешние
движки памяти из конфига харнесса), маркеры локального хранилища
(`data`, `vault`, `data/vesma.db` — существование + mtime) и активный
режим приоритета (`overlay+mirror`; `replace`/`off` появятся с MS-1).

Прежнее топ-левел написание `vesma memory status` остаётся скрытым
устаревшим алиасом — то же поведение плюс однострочная подсказка
`[deprecated]` в stderr (см. [Скрытые устаревшие алиасы](#скрытые-устаревшие-алиасы-cli-topology-v2)).

### Пример

```bash
vesma integration memory
# ┌─────────┬──────────────┬─────────┬──────────────────┬─────────────┬───────────────┐
# │ Харнес  │ Пак          │ MCP     │ Внешние движки   │ Хранилище   │ Приоритет     │
# │ zcode   │ attached (25)│ vesma ✓ │ obsidian-mcp     │ db ✓ 10:01  │ overlay+mirror│
```

Коды выхода: `0`, когда отчёт построен (это статусная поверхность, а не
гейт здоровья — здоровьем заведуют `doctor` и `integration verify`).

---

## Команды компонентов

Компонентная поверхность ПОЛЬЗОВАТЕЛЬСКОГО профиля — глаголы реестра на `vesma service components`, управление жизненным циклом на самом [`vesma service`](#service). Одна единая поверхность для любого компонента: встроенного бандла (`board`, `metrics`) и operator-authored внешних. Компонент — это любой валидный манифест в `~/.config/vesma/components.d/`. Релизный бандл владеет `board.yaml` / `metrics.yaml`; **всё остальное в этом каталоге — operator-authored, и движок никогда его не перезаписывает** — `vesma service components update` для такого файла отказывает («managed by operator, edit the file»).

Дотопологические топ-левел написания (`vesma install` / `status` / `start` / `stop` / `restart` / `update` / `configs`) остаются скрытыми устаревшими алиасами глаголов ниже — то же поведение плюс однострочная подсказка `[deprecated]` в stderr; удаление не раньше 9.0 (см. [Скрытые устаревшие алиасы](#скрытые-устаревшие-алиасы-cli-topology-v2)).

Семантика, общая для всего семейства:

| Правило | Поведение |
|---------|-----------|
| `NAME` xor `--all` | Укажите что-то одно — оба вместе это отказ (exit 1) |
| Голые вызовы никогда не делают массовых мутаций | `start` / `stop` / `restart` / `update` без цели громко отказывают со списком компонентов и подсказкой `--all`; голый `components install` показывает устанавливаемое и ничего не меняет (exit 0); голый `service logs` читает консолидированные источники (ADR-0054 — read-only, exit 0; неизвестный `--source` — ошибка использования, exit 2) |
| Коды выхода | `0` успех (включая информационные списки) · `1` отказ (неизвестный компонент, нет цели, супервизор недоступен) · `2` ошибка использования |
| Оффлайн-реестр | `components status` / `components configs` читают состояние с диска и отвечают даже при выключенном супервизоре; live-колонка честно пишет «unknown» вместо падения всей команды |

### `service components install`

```text
vesma service components install NAME
vesma service components install --all
vesma service components install            # информационно: что устанавливаемо, ничего не меняет (exit 0)
```

| Аргумент / Опция | Описание |
|------------------|-----------|
| `NAME` | Установка одного компонента по его манифесту. Бандл-компонент (пере)записывается из бандла этого релиза (расходящийся установленный манифест сохраняется как одноразовый бэкап `.pre-regen.bak`); operator-authored манифест валидируется fail-closed и остаётся нетронутым. Создаются data-каталоги и конфиг-схемы. Идемпотентно. |
| `--all` | Полная установка: манифесты, per-component venv и юнит systemd user — идентично [`vesma service install`](#service). |

### `service components status`

```text
vesma service components status [NAME] [--json] [--socket PATH]
```

Таблица реестра: Component · Origin (`bundled` / `operator`) · Version · State. Половина реестра — состояние диска и работает при выключенном супервизоре; live-состояние (`running` / `stopped` / `failed` + pid) приходит от супервизора по control-сокету и читается `unknown`, когда он не отвечает (с явной пометкой).

`--json` выдаёт те же данные машиночитаемо — достижимость супервизора едет ВНУТРИ payload (`supervisor.reachable`, с `reason` при false), так что пайпы никогда не парсят прозу.

### Жизненный цикл: `service start` / `stop` / `restart`

```text
vesma service start NAME | --all
vesma service stop NAME | --all [--force]
vesma service restart NAME | --all
```

Тот же control-plane диспатч, что используют [`vesma service start` / `stop` / `restart`](#service) (детали — в разделе `service`): `start` и `stop` идемпотентны (уже запущенный / уже остановленный компонент сообщается как есть); `restart` — реальный цикл stop-then-start и НЕ идемпотентен: повтор после потерянного ответа выполнит второй рестарт. `--all` обходит все установленные компоненты в топологическом порядке (`stop --all` — в обратном); голый вызов отказывает — массовой мутацией он никогда не бывает.

### `service components update`

```text
vesma service components update NAME
vesma service components update --all
```

Перегенерирует манифест компонента из бандла этого релиза. С NAME: манифест **бандл**-компонента перезаписывается, когда его байты расходятся с поставляемым бандлом (прошлые байты сохраняются как одноразовый бэкап `.pre-regen.bak`) — после перегенерации перезапустите `vesma.service`; **operator-authored** манифест — ОТКАЗ («managed by operator»). С `--all`: сразу все устаревшие бандл-манифесты. Голый вызов отказывает — массовой мутацией он никогда не бывает.

Две детали контракта, которые стоит знать:

- Цели резолвятся **по стему файла**, а не через fail-closed реестр — устаревший (схемно-невалидный) бандл-манифест — ровно то, что `update` лечит.
- Семейство само-обновления приложения живёт в [`vesma self-update`](#self-update) (топ-левел написание `update` дополнительно несёт legacy-ФЛАГОВЫЕ формы само-обновления как скрытые алиасы, чтобы установленные юниты и скрипты продолжали работать). Legacy-флаг ВМЕСТЕ с именем компонента — громкий отказ: флаг принадлежит семейству self-update и никогда не должен молча проглотить NAME.

### `service components configs`

```text
vesma service components configs [NAME] [--json]
```

Голый вызов: поманфестная таблица Manifest · Env file · Data dir. С NAME: эффективный конфиг-путь, который получает компонент, плюс его ключевые конфиг-поля — origin, манифест, config path, env file, data dir, runtime dir, venv bin, config schema. `--json` выдаёт то же машиночитаемо. Запись конфигов вне скоупа — правьте манифест или конфиг-файл напрямую.

---

## `self-update`

> **Каноническое имя с появления компонентного UX (6.2.0).** Семейство само-обновления приложения живёт под `vesma self-update` — глагол перегенерации манифестов компонентов живёт под [`vesma service components update`](#команды-компонентов) (бывшее топ-левел написание `update` — его скрытый устаревший алиас). Legacy-ФЛАГОВЫЕ формы (`vesma update --yes`, `--check`, …) работают как скрытые алиасы на обеих поверхностях — скрипты и поставляемый systemd-юнит (`vesma update --yes --scope=user`) не ломаются; legacy-САБКОМАНДНЫЕ написания ушли — `vesma update check` теперь прочитает `check` как имя компонента и откажет.

**`vesma self-update` — единственная дверь для обновления установки.** Один
запуск инвентаризирует всё, что находит на машине — пользовательский CLI
(pip-копию, из которой работает этот vesma), пак интеграций, обёртки хуков
zcode, системный профиль (`vesma system update`) и юнит `vesma.service` —
спрашивает у PyPI последний релиз, **печатает план до того, как что-либо
изменится**, спрашивает подтверждение, применяет, проверяет здоровье сервиса
и **откатывается сам**, если проверка ухудшилась.

```text
vesma self-update [--yes] [--dry-run] [--scope user|all] [--verbose]
vesma self-update rollback [--yes] [--dry-run] [--verbose]
vesma self-update check
vesma self-update apply [OPTIONS]
vesma self-update timer install|uninstall|status
vesma self-update components [--json]
```

### Одна команда

| Флаг | Значение |
|------|----------|
| (без флагов) | В терминале: план, затем вопрос `Apply the plan? [y/N]`. Без терминала (пайпы, CI): только план, код выхода 0, ничего не меняется. |
| `--yes`, `-y` | Применить без вопроса — так работают скрипты, CI и поставляемый таймер. |
| `--dry-run` | Напечатать план и остановиться: ни вопроса, ни снимка, ни pip, ни sudo, ни перезапуска сервиса. Два dry-run на одной машине печатают одни и те же байты. |
| `--scope user` | Только то, чем владеет ваш пользователь: пользовательский CLI, пак интеграций, обёртки хуков. **Никогда не повышает права** — даже `sudo -n true`. |
| `--scope all` | Значение по умолчанию. Дополнительно обновляет системный профиль и перезапускает `vesma.service` через `sudo -n`. |
| `--verbose` | Полный вывод pip вместо однострочной сводки (при отказе последние строки pip показываются в любом случае). |

План — простой текст с фиксированными колонками: он не зависит от ширины
терминала и не содержит меток времени. В нём видны текущая версия, целевая
версия и действие для каждой части, здоровье сервиса до обновления, точные
команды с повышением прав, выдержка из CHANGELOG между двумя версиями и шаги
в том порядке, в котором они выполняются. Когда обновлять нечего, план
занимает три строки.

Шаги идут в таком порядке: пользовательский CLI, пак интеграций, обёртки
хуков, системный профиль, перезапуск сервиса, затем проверки. Как только
версия пользовательского CLI на диске перестаёт совпадать с версией
запущенного процесса, остальные шаги продолжает **дочерний процесс нового
бинарника** — процесс никогда не работает со смесью старого и нового кода.

Коды выхода:

| Код | Значение |
|------|----------|
| `0` | Всё актуально, либо план применён и все обязательные проверки зелёные. Также: напечатан только план (без `--yes` и без терминала; `--dry-run`). |
| `1` | Отказ **до какого-либо изменения** — ничего не тронуто. Примеры: нет повышенных прав для системной части (в сообщении назван `--scope user`), чужое окружение, нет ответа от PyPI, повреждённый снимок, pip не смог обновить пользовательский CLI. |
| `2` | Применено, затем **откатлено автоматически** — шаг не удался после первого изменения либо проверка здоровья, зелёная до обновления, стала красной после него. Установка вернулась на предыдущую версию; отчёт называет причину. |
| `3` | **ROLLBACK INCOMPLETE** — смешанное состояние, требующее внимания. Отчёт печатает таблицу «часть: где стоит» и точные команды для ручного выполнения. |

Неверно составленная командная строка (неизвестный флаг, значение `--scope`
вне `user|all`) — это ошибка использования, и она даёт код `2`, как и во всём
CLI: в stderr виден `Usage:`, ничего не выполнялось. Это не откат.

### Проверки здоровья и автоматический откат

После последнего шага запуск проверяет, что пользовательский CLI сообщает
новую версию, пак интеграций актуален (0 устаревших, 0 отсутствующих),
обёртки хуков побайтно совпадают с упакованными скриптами, системный профиль
сообщает новую версию, `vesma.service` активен и `GET
http://127.0.0.1:8787/health` трижды подряд отвечает 200. Проверка, которая
**была красной ещё до обновления**, откат не запускает — в плане и в отчёте
она помечена как `PRE-EXISTING`.

Если проверка ухудшилась, запуск откатывается сам: пользовательский CLI
закрепляется на прежней версии, пак интеграций и обёртки возвращаются к
предыдущей версии, системный профиль пересобирается старым бинарником,
сервис перезапускается, и проверки обязаны стать зелёными на предыдущих
версиях. Код выхода `2`. Если какую-то часть вернуть не удалось, запуск
останавливается с кодом `3` и печатает команды для выполнения вручную.

### Снимок и `rollback`

Непосредственно перед первым изменением запуск пишет один файл —
`~/.local/share/vesma/self-update/snapshot.json` (каталог `0700`, файл
`0600`): версия каждой части до и после обновления, шаги и причина сбоя.
Секретов в нём нет; после успешного обновления он хранится до подтверждения
следующего плана. Повреждённый снимок или снимок другой установки
отклоняется без каких-либо изменений.

`vesma self-update rollback` возвращает установку в состояние до последнего
обновления по этому снимку. Команда печатает план отката (текущее и прежнее
состояние каждой части), спрашивает подтверждение (`--yes` пропускает вопрос,
`--dry-run` печатает только план), выполняет шаги в порядке обновления и
проверяет обязательные проверки на предыдущих версиях. Код выхода `0` —
откатлено; `1` — отказ (снимка нет, обновление уже откатлено либо часть
стоит на версии, которая не является ни старой, ни новой: сначала перенесите
её вручную); `3` — откат не завершён. Прерванное обновление или откат
продолжается при следующем `vesma self-update` или `vesma self-update
rollback` без повторного вопроса.

**Честное ограничение.** Системный профиль не хранит копию своей предыдущей
ревизии — `vesma system update` всегда создаёт заново версию того бинарника,
который его запускает. Поэтому откат системного профиля **пересобирает его
из PyPI: откат обновления, затронувшего профиль, требует сети.** Если до
обновления профиль стоял на собственной ревизии, он возвращается к предыдущей
версии пользовательского CLI, а не к той ревизии — план отката об этом
говорит прямо.

Второй запуск, начатый пока идёт первый, отклоняется блокировкой и ничего
не меняет.

### Что исполняет системная нога

Ноги системного профиля и сервиса выполняют `sudo -n <console-script>
vesma system update` — а этот console-скрипт лежит в **вашем пользовательском
venv**: root исполняет код из дерева, доступного пользователю на запись. Граница
доверия та же, что у ручного ритуала до появления одной команды (на машине, где
`sudo` работает неинтерактивно, у вас и так есть root; сама материализация
исполняется от root по закреплённым зависимостям), но теперь это записанный
контракт, а не сюрприз. Vesma рассчитан на однопользовательские машины; на
разделяемом хосте вариант ужесточения — root-owned staging-копия целевой версии
(возможное будущее изменение, карточка f2ba397e).

### Сабкоманды

| Сабкоманда | Описание |
|------------|----------|
| (без сабкоманды) | Одна команда: план, подтверждение, применение, проверки, автоматический откат. Флаги — выше. |
| `rollback` | Вернуться к состоянию до последнего обновления — описано выше. |
| `check` | Только отчёт по поверхностям — ничего не применяет и не спрашивает. Безопасен в пайпах и CI. |
| `apply` | **Низкоуровневый примитив**: только пользовательский CLI — pip-копия, которой владеет этот vesma, плюс глобальный npm-пакет, best-effort. Без плана, снимка, проверок и отката. Не спрашивает (сам вызов `apply` и есть подтверждение); `-y/--yes` принимается как no-op. `--to <версия>` закрепляет версию — понижение работает; `--scope` — существует только `user`; `--verbose` печатает полный вывод pip. |
| `timer install` | Установить и включить недельный systemd user-таймер (`Persistent=true`). Внутри distrobox/контейнера по умолчанию ОТКАЗ с exit 1 — юниты там были бы мёртвыми (#468). Запускайте на хосте, либо передайте `--force` для осознанной box-установки (юниты пишутся в HOME ХОСТА, по одной строке ExecStart на бокс). |
| `timer uninstall` | Выключить и удалить таймер; из бокса удаляется только строка ExecStart ЭТОГО бокса из юнитов ХОСТА. |
| `timer status` | Наличие юнита, состояние enabled, последний срабатывания (`--json` для скриптов); в боксе дополнительно сообщает о юнитах ХОСТА и имени бокса. |
| `components` | Инвентаризация компонентов (ниже) — только локальное состояние, без сети. |

Недельный таймер выполняет `vesma self-update --yes --scope=user`: применяет
план без вопроса и никогда не повышает права — системный профиль и сервис
остаются в ведении оператора.

Устаревшие флаги-алиасы сохраняют прежнее поведение и никогда не входят в
поток одной команды (каждый печатает одну строку `[deprecated]` в stderr с
каноническим написанием `vesma self-update …`; stdout остаётся чистым):
`--check` → `check`; `--to`/`--scope` → `apply --to`/`apply --scope`;
`--install-timer`/`--uninstall-timer` → `timer install`/`timer uninstall`.
С `--dry-run` их сочетать нельзя. Опции, поставленные ПЕРЕД словом
сабкоманды, игнорируются с явной пометкой в stderr.

Отчёт `check` кэшируется на 24 часа; если установленная версия новее закэшированного `latest` (сразу после само-обновления), кэш один раз синхронно перепроверяется. Если установленная версия новее всего опубликованного, отчёт пишет `newer than published latest (local build?)`.

### Строка pip-семейства алиасов

`vesma` и `vesma-memory-server` — канонические имена PyPI ОДНОГО и того же кода (`mnemos-memory-server` — устаревшее legacy-зеркало; упомянуто здесь, в таблице его нет). Отчёт `check` схлопывает алиасы в ОДНУ строку `pip: vesma (family)`: Installed — найденный дистрибутив и версия, Latest — максимум по опубликованным версиям всех алиасов (по каждому свой GET, кэш в общем `update-check.json`), Note называет реально установленный алиас — например, `up to date (installed as vesma-memory-server — same codebase, alias package)`. Если ничего не установлено, строка читается `not installed — pip install --user vesma`.

### Инвентаризация компонентов

`vesma self-update components` показывает, что установлено и как обновляется каждая деталь — каждая строка читается из локального состояния (файлы, sqlite, `systemctl --user`, `npm ls`), без сети. Честный `-` там, где компонент отсутствует или его версия недорого читается.

| Компонент | Установлено | Путь обновления |
|-----------|-------------|-----------------|
| pip-дистрибутив | `<дистр> <версия>` (первый найденный из `vesma-memory-server` / `vesma`) | `vesma self-update` (низкоуровнево: `apply`) |
| интеграционный пак | версия пака + суммарно stale/missing по найденным целям | `vesma self-update` (отдельно: `vesma integration update`; `setup`, если файлы отсутствуют) |
| cortex-бандл | имя `vesma-cortex-v1` + ревизия весов из поставляемого манифеста | едет с колесом |
| эмбеддер | id модели + отпечаток (винтаж векторного стора, когда читается; `VINTAGE MISMATCH` при устаревшем индексе) | `vesma reindex` после смены модели |
| npm-пакет `@vesmaro/vesma` | глобальная версия или `-` | `vesma self-update apply` (npm-нога, best-effort — вне одной команды) |
| таймер обновлений | enabled / installed (disabled) / not installed — плюс пометка о боксе | `vesma self-update timer install` |
| prod-venv'ы | имена venv через запятую, ОДНА строка | MANUAL GATE — upgrade-runbook |
| Go-бинарники | имена через запятую, только отчёт | goreleaser-релизы (контрольные суммы) |

### Пример

```bash
# Вся установка: план, подтверждение, применение, проверки здоровья, автоматический откат
vesma self-update

# Посмотреть план, ничего не меняя (каждый раз одни и те же байты)
vesma self-update --dry-run

# Применить без вопроса; только то, чем владеет ваш пользователь — без повышения прав
vesma self-update --yes --scope=user

# Применить без вопроса, включая системный профиль и сервис
vesma self-update --yes

# Вернуться к состоянию до последнего обновления
vesma self-update rollback

# Только отчёт по поверхностям — каноническое написание старого `--check`
vesma self-update check

# Низкоуровневый примитив: только пользовательский CLI, закреплённая версия (понижение работает)
vesma self-update apply --to 5.1.1

# Недельное авто-обновление того, чем владеет ваш пользователь (запускать НА ХОСТЕ — #468)
vesma self-update timer install

# Что установлено и чем обновляется
vesma self-update components
```

После успешного обновления перезапустите работающих клиентов (MCP / `serve`),
чтобы подхватить новую версию; `vesma.service` перезапускает сам запуск,
как только изменился системный профиль.

---

## `config`

Просмотр и валидация конфига **ПОЛЬЗОВАТЕЛЬСКОГО профиля** — только чтение,
глагола записи здесь нет by design (правьте файл напрямую своим редактором;
конффайл СИСТЕМНОГО профиля — другой домен: [`vesma system config`](#system)).
Этот домен никогда не переключает цель по euid/env — два явных глагола,
без автодетекта.

```text
vesma config show [--json]
vesma config validate
vesma config paths [--json]
```

| Сабкоманда | Назначение |
|------------|------------|
| `show` | Найденный путь конфига ПОЛЬЗОВАТЕЛЬСКОГО профиля + эффективные настройки (включая env-переопределения). Отсутствующий конфиг — честная пометка и exit 0 (zero-config базлайн). |
| `validate` | Парсинг + схема-валидация найденного конфига — ТА ЖЕ проверка `load_settings`, которую выполняет [`doctor`](#doctor); однострочный вердикт, exit 0/1. |
| `paths` | Пути ПОЛЬЗОВАТЕЛЬСКОГО профиля — ТА ЖЕ таблица, которую рендерит `doctor paths`. |

Найденный конфиг-файл следует порядку поиска doctor: `$VESMA_CONFIG` → `./config.yaml` → `~/.vesma/config.yaml`. `--json` (show / paths) выдаёт те же данные машиночитаемо.

---

## `system`

Домен СИСТЕМНОГО профиля — модель «apt против systemctl»: `vesma system` устанавливает, обновляет и удаляет системный профиль (FHS-дерево: `/etc/vesma`, `/var/lib/vesma`, `/usr/lib/vesma`); [`vesma service`](#service) управляет рантаймом демона и установкой пользовательского профиля; конфиг пользователя — домен [`vesma config`](#config). Глаголы жизненного цикла требуют root (`sudo`) и вызывают ту же машинерию, что и прежние написания `vesma service <глагол> --system`, оставленные скрытыми устаревшими алиасами (подсказка `[deprecated]` в stderr; удаление не раньше 9.0).

```text
vesma system install
vesma system update
vesma system uninstall [--yes] [--dry-run]
vesma system doctor
vesma system config show|validate|paths|set --file PATH
```

| Глагол | Назначение |
|--------|----------- |
| `install` | Установить СИСТЕМНЫЙ профиль: FHS-дерево, сервисная учётная запись `vesma`, venv-ревизии под root, systemd-юнит системы, install-state. |
| `update` | Обновить СИСТЕМНЫЙ профиль на месте: материализация ревизий текущей сборки рядом с существующими, атомарная подмена симлинков, health-гейт, откат при сбое; расхождение (drift) громко отказывает ДО любых действий; повторные запуски идемпотентны. |
| `uninstall` | Удалить СИСТЕМНЫЙ профиль: точная обратная операция по install-state (только записанные артефакты, в обратном порядке создания; данные `/var/lib/vesma` сохраняются; расхождение state ↔ файловая система громко отказывает, не трогая дерево). |
| `doctor` | ТОТ ЖЕ health-проход, что L1 [`vesma doctor`](#doctor) — дополнительно зарегистрирован здесь; проверяет ОБА профиля; под root называет корни, которые диагностирует (G2). Первичной остаётся запись L1. |
| `config` | Поддомен conffile СИСТЕМНОГО профиля (`/etc/vesma/config.yaml` через FHS-резолвер манифеста — никогда пользовательский путь); см. ниже. |

```bash
# На сервере (root):
sudo vesma system install    # разложить FHS-профиль
sudo vesma system update     # выкатить новую сборку с health-гейтом
sudo vesma system uninstall --dry-run   # предпросмотр валидированного плана удаления
sudo vesma system uninstall --yes       # выполнение (скрипты; иначе интерактивный промпт)
```

Весь профиль — один юнит: пер-компонентных форм и `--all` здесь нет (это пользовательский `vesma service uninstall`). `uninstall` несёт типизированное подтверждение: интерактивный промпт в терминале, `--yes` для скриптов/автоматизации, `--dry-run` — печать валидированного плана строками `dry-run:` без единого действия (ни вызовов systemctl, ни unlinks); неинтерактивный stdin без `--yes` прерывается с exit 1 — неинтерактивный пайп никогда не должен молча удалить системный профиль.

### `system config` — поддомен conffile

Цель — `/etc/vesma/config.yaml`, найденный через FHS-манифест, никогда пользовательский путь. `show` / `validate` / `paths` — только чтение и работают без привилегий, КРОМЕ случаев, когда режим `0640 root:vesma` блокирует чтение: тогда команда громко сообщает об этом с sudo-подсказкой и завершается с exit 1 (сама она никогда не эскалируется и никогда не падает обратно на пользовательские пути — конфиг ПОЛЬЗОВАТЕЛЯ это домен `vesma config`).

| Сабкоманда | Назначение |
|------------|------------|
| `show` (`--json`) | Путь conffile СИСТЕМНОГО профиля + его эффективные настройки (root-дерево). Отсутствующий conffile = zero-config базлайн, честная пометка, exit 0. |
| `validate` | Парсинг + схема-валидация conffile СИСТЕМНОГО профиля (та же `load_settings`-валидация, что у doctor, направленная только на FHS-путь). Отсутствующий conffile валиден; невалидный — exit 1. |
| `paths` (`--json`) | Пути СИСТЕМНОГО профиля — каждая строка из FHS-резолвера манифеста (config root, conffile, components.d, env.d, data root, install state, unit, cache, static). Только математика путей — читается без root: увидеть, где живёт системный профиль, не должно требовать привилегий его изменения. |
| `set --file PATH` | Установить валидированный конфиг как conffile СИСТЕМНОГО профиля — ЕДИНСТВЕННАЯ запись. |

Дисциплина `set --file`:

- **Валидация прежде записи**: кандидат проходит ТУ ЖЕ `load_settings`-валидацию; невалидный кандидат отклоняется с нетронутым деревом (ни бэкапа, ни подмены) — валидируются и ставятся ровно те байты, которые вы написали.
- **Бэкап**: текущий conffile копится рядом (`.bak-<ts>`), атомарно, с владением по манифесту.
- **Атомарная установка**: same-dir tmp + rename, режим/владелец по FHS-манифесту (`0640 root:vesma`).
- **Гейты**: требует root; отказывает, когда системный профиль не установлен (гейт — САМ install-state: рукотворный `/etc/vesma` без системной установки отклоняется).
- **Ни одного редактора из-под root (G3)**: ручной путь — `sudoedit /etc/vesma/config.yaml`.
- Отчёт называет from/to/backup плюс напоминание о рестарте — демон читает конфиг один раз при старте, поэтому после `set` перезапустите службу.

---

## `service`

Установка службы Vesma (ПОЛЬЗОВАТЕЛЬСКИЙ профиль) и управление супервизором (service-lifecycle v1). Инсталляторные глаголы готовят файлы и юнит; клиентские глаголы (`status` / `health` / `start` / `stop` / `restart` / `logs`) общаются с работающим супервизором по его control-сокету (каждый клиентский глагол принимает `--socket` для нестандартного control-сокета — тесты, мультиинстанс-машины). Глаголы реестра компонентов живут на [`vesma service components`](#команды-компонентов). СИСТЕМНЫЙ профиль живёт в домене [`vesma system`](#system); прежние флаги `--system` у `install` / `uninstall` / `update` — скрытые устаревшие алиасы глаголов `vesma system` (то же поведение + подсказка `[deprecated]` в stderr; удаление не раньше 9.0), а `vesma service update` существует только как эта deprecated-алиасная поверхность — без флага отказывает и указывает на `vesma system update` (пользовательский профиль обновляется через `vesma self-update`).

```text
vesma service install
vesma service uninstall [name] [--all]
vesma service status [component] [--socket PATH]
vesma service status --all [--deep]
vesma service health [component] [--socket PATH]
vesma service start {component} | --all [--socket PATH]
vesma service stop {component} | --all [--force] [--socket PATH]
vesma service restart {component} | --all [--socket PATH]
vesma service logs {component} | [--source core|journal|hooks|all] [--since DATE] [--follow] [--tail N] [--socket PATH]
vesma service run [--socket PATH] [--config PATH]
```

| Глагол | Назначение |
|--------|----------- |
| `install` | Установить службу (ПОЛЬЗОВАТЕЛЬСКИЙ профиль): манифесты компонентов, каталоги данных, venv, юнит systemd user. |
| `uninstall [name]` | Удалить один компонент; с `--all` — всю установку. |
| `status [component]` | Live-состояние компонентов (или одного) в JSON. С `--all` — вместо этого машинный обзор инстансов (см. клиентские глаголы ниже). |
| `health [component]` | Глобальное и покомпонентное здоровье — вердикт самого супервизора. |
| `start {component} \| --all` | Запустить компонент (идемпотентно) — или все установленные в порядке зависимостей (топо). |
| `stop {component} \| --all` | Остановить (идемпотентно), `--force` — жёсткое убийство; `--all` — в ОБРАТНОМ порядке зависимостей. |
| `restart {component} \| --all` | Перезапустить (по контракту НЕ идемпотентно) — `--all` в порядке зависимостей. |
| `logs` | Ring-buffer компонента через NAME; без NAME — консолидированные источники `--source core\|journal\|hooks\|all` (дефолт all: merge по ts, теги источников; каждая строка маскируется; пустой результат называет источники). Полный гайд: [logging.md](logging.md). |
| `run` | Запустить службу в foreground: супервизор + control-сокет + in-process core (консоль замолкает при non-TTY stderr — лог ядра живёт в файле). |

### `service install`

Идемпотентно — повторный запуск пересоздаёт каждый артефакт; ручные правки юнита перезаписываются by design (threat model «ручная правка юнита»). Внутри контейнера директивы filesystem hardening громко понижаются: маркер в юните плюс строки отчёта.

### `service uninstall`

Удаляет только файлы, которыми владеет install-флоу (манифест, env-файл, venv). Каталоги данных компонентов — операторские данные и сохраняются. `--all` останавливает и выключает юнит, удаляет его и все компоненты.

### Клиентские глаголы: `status` / `health` / `start` / `stop` / `restart` / `logs`

Все клиентские глаголы требуют работающего супервизора (`vesma service run`); при молчащем control-сокете — exit 1 с подсказкой. `--socket <path>` переопределяет сокет (тесты, мультиинстанс-машины).

- `status` печатает live-состояние (running / stopped / failed плюс PID и uptime, где доступны) в JSON для каждого установленного компонента — или только для указанного аргументом. `--all` переключает на машинный обзор ИНСТАНСОВ (ADR-0058 §6) и супервизора не требует: три слоя discovery — claims реестра инстансов → скан юнитов `vesma*` (области user и system) → hello-проба каждого заявленного эндпоинта — с явными строками расхождений между слоями. `--deep` (только вместе с `--all`) дополнительно проверяет заявленные в конфиге дефолтные порты (api, mesh.tcp, mcp.front) на живых держателей вне реестра; порт-скан за пределами заявленных/конфиг-портов не выполняется никогда. Вывод `--all` без секретов (только id, порты, пути, имена юнитов); сочетание `--all` с именем компонента или `--socket` — отказ использования: разные плоскости discovery.
- `health` — вердикт супервизора (семантика healthz): `OK`, когда процесс компонента отвечает на readiness-пробу; `DEGRADED` / `FAIL` с причиной — иначе. Запускайте после `start` / `restart`, чтобы убедиться, что компонент реально поднялся.
- `start` запускает компонент из его установленного манифеста. Уже запущенный компонент сообщается как есть, а не ошибкой — стартовые скрипты могут вызывать команду безусловно. Голый вызов отказывает (массовой мутацией он никогда не бывает); `--all` запускает в порядке зависимостей (`depends_on` раньше зависимых). Готовность подтверждайте `vesma service health`.
- `stop` сначала останавливает мягко (SIGTERM, короткий grace-период); `--force` пропускает мягкую фазу и SIGKILL-ит после короткой задержки — только для зависшего процесса, так как невыполненная работа теряется. Уже остановленный компонент сообщается как есть. `--all` останавливает в ОБРАТНОМ порядке зависимостей (зависимые раньше того, от чего зависят).
- `restart` — настоящий цикл stop-then-start, а не no-op: в отличие от `start`/`stop` он НЕ идемпотентен — повтор после потерянного ответа выполнит второй рестарт. Используйте для перезагрузки компонента после изменения конфига или манифеста. `--all` перезапускает в порядке зависимостей.
- `logs` печатает последние `--tail` строк (по умолчанию 100, потолок 10000) из источника логов компонента или держит поток новых строк с `--follow` / `-f`, пока компонент не остановится. Строки лога — ОПЕРАТОРСКИЕ ДАННЫЕ, отрисованные через чистый `Text()` — никогда через rich-разметку (дочерний процесс, излучающий разметку, не должен стилизовать доверенный CLI), а ПУСТОЙ результат говорит об этом явно и называет источник: тишина никогда не является ответом. Бывшая топ-левел привычка `vesma logs NAME` отвечает громким stderr-редиректом сюда.

### `service run`

Запуск службы в foreground: супервизор + control-сокет + in-process core. Ядро memory-сервера (то же приложение, что запускает `vesma serve`) встроено В ЭТОТ ПРОЦЕСС как сердце супервизора (service-lifecycle v1 §3.1): смерть ядра = смерть супервизора (fail-fast, exit 1, юнит systemd перезапускает — механизма рестарта ядра нет намеренно). Board и дочерние компоненты едут из их манифестов. Режим single-instance: когда живой супервизор уже отвечает на сокете, команда завершается с exit 0 и сообщением.

| Опция | По умолчанию | Описание |
|-------|-------------|---------- |
| `--socket` | дефолт сокета | Переопределение control-сокета (тесты). |
| `--config / -c` | — | Путь к `config.yaml` (bind/port core API). |

```bash
# Установка (на хосте — юнит systemd user)
vesma service install

# Запуск службы; состоянием заведует супервизор
vesma service run

# Из другой сессии: состояние, здоровье, управление
vesma service status
vesma service health
vesma service start board
vesma service logs board --follow
vesma service stop board
```

Диагностика установки — `vesma doctor service` (read-only, DR-01…DR-30).

---

## `logs`

> **Канонический домен с CLI topology v2.** Топ-левел имя `logs` принадлежит вьюверу ТРАССИРОВОК ПАЙПЛАЙНА (его прежнее написание `task-logs` остаётся скрытым устаревшим алиасом с подсказкой `[deprecated]` в stderr); логи компонента (супервизора) живут на [`vesma service logs NAME`](#service). Старая привычка `vesma logs NAME` — позиционный аргумент, означавший логи компонента, — по-прежнему печатает вьювер трасс плюс громкий stderr-редирект с именем `vesma service logs NAME` (без тихой подмены; не-компонентный позиционный аргумент остаётся ошибкой использования, как и раньше).

Просмотр трассировок пайплайна (M6, слой объяснимости) — компактная таблица поверх append-only таблицы `traces`, которую конвейер знаний пишет на каждую задачу: что выполнялось, на каких записях, с каким исходом.

```text
vesma logs [OPTIONS]
```

| Опция | По умолчанию | Описание |
|-------|-------------|---------- |
| `--task / -t` | — | Фильтр по метке задачи (свободная строка; известные: `cluster`, `synthesize`, `publish`, `recall`, `tags_add`, `tags_remove`, `tags_rename`). |
| `--project / -p` | — | Фильтр по slug проекта. |
| `--limit / -l` | `50` | Максимум показанных трассировок. |
| `--since` | — | Только трассировки после этой ISO-даты (напр. `2026-06-01`). |
| `--follow / -f` | `false` | Опрашивать новые строки раз в 2 с (в стиле `tail -f`). Останов — `Ctrl+C`. |
| `--config / -c` | — | Путь к `config.yaml`. |

### Пример

```bash
vesma logs --task cluster --project vesma --limit 20

# Наблюдать конвейер вживую
vesma logs --follow

# Старая компонентная привычка: трассы печатаются + редирект на service logs
vesma logs board
# [deprecated] component logs moved — use: `vesma service logs board` (stderr)
```

### Связанные ресурсы

- HTTP-эквивалент: [`GET /traces`](http-api.md#get-traces--список-трассировок-пайплайна)

---

## `scanner`

Фоновый сканер секретов — слой 2 эшелонированной защиты federation. Сканер периодически пересканирует корпус на секреты, пропущенные при записи, и автоматически ставит совпадениям тег `mnemos:no-federate`, исключая их из любого внешнего обмена. Эти субкоманды — ручной запуск и просмотр состояния.

### `scanner run`

Синхронно выполнить один проход сканера и вывести сводку.

| Опция | По умолчанию | Описание |
|-------|-------------|---------- |
| `--full` | `false` | Принудительный полный проход по корпусу (игнорировать инкрементальную границу). По умолчанию проход инкрементальный: только записи, изменённые с прошлого успешного прохода. |
| `--config / -c` | — | Путь к `config.yaml`. |

Сводка сообщает `records_scanned`, `records_tagged`, `records_skipped`, `duration_sec`, имена сработавших шаблонов со счётчиками (никогда сами значения) и метку времени.

### `scanner status`

Показать текущее состояние сканера — enabled, running, настроенные интервал и инкрементальный режим, время последнего прохода, суммарное число помеченных записей, следующий плановый запуск.

### Пример

```bash
vesma scanner run --full
# ✓ Scan complete (full)
#   records_scanned: 142
#   records_tagged:   0
#   records_skipped:  2
#   duration_sec:     1.83
#   patterns_matched: (none)
#   timestamp:        2026-09-05T12:00:00+00:00
```

### Связанные ресурсы

- [sync.md](sync.md#исключение-mnemosno-federate) — что исключает `mnemos:no-federate`

---

## `graph`

Жизненный цикл регистрации проект-графа: зарегистрировать корень проекта на диске, чтобы инструменты кодо-графа могли его индексировать и искать, перепривязать «призрачную» регистрацию после переезда чекаута, удалить граф-индекс — плюс файловые гранты сервис-пользователя графа. Все команды — тонкие адаптеры над граф-сервисом: гейты конфайнмента и аудит-трейл живут в нём, а отказ печатает причину и завершается с кодом 1 (громко, без traceback). Полный гайд: [project-graph.md](project-graph.md).

### `graph register PROJECT ROOT`

Зарегистрировать корень проекта (CLI-близнец MCP-инструмента `vesma_register_project`). Корень должен существовать, быть абсолютным путём, нести packaging-манифест или `.git` и не быть `$HOME` / корнем файловой системы. Идемпотентно для уже зарегистрированного того же корня. Регистрация идёт как `source="operator"` — гейт агент-регистрации MCP на этот путь не распространяется.

```text
vesma graph register PROJECT ROOT [--agent ID]
```

| Опция | По умолчанию | Описание |
|-------|-------------|---------- |
| `--agent` | `cli-operator` | Актор для аудита (PG7-атрибуция). |
| `--config / -c` | — | Путь к `config.yaml`. |

### `graph repoint PROJECT NEW_ROOT`

Перепривязать «призрачную» регистрацию (корень уехал с диска) на новое место: переписывает корень и вычищает устаревший индекс — он описывает СТАРОЕ дерево, а это производные, восстановимые данные. Следующий запуск индексации собирает граф заново.

```text
vesma graph repoint PROJECT NEW_ROOT [--agent ID] [--reason TEXT]
```

`--reason` по умолчанию `graph-repoint`.

### `graph delete PROJECT`

ЖИВАЯ регистрация (корень существует) теряет только производный индекс — строка регистрации остаётся. ПРИЗРАК (корень исчез) удаляется ЦЕЛИКОМ — индекс и строка регистрации — за гейтом доказательства: `--force` плюс `--confirm-name PROJECT` (эхо имени).

```text
vesma graph delete PROJECT [--force --confirm-name PROJECT] [--agent ID] [--reason TEXT]
```

`--reason` по умолчанию `graph-delete`; `vesma graph register` при необходимости возвращает удалённую призрачную регистрацию.

### `graph grant ZONES...`

Открыть одну или несколько ЗОН — каталогов верхнего уровня вроде `~/LABs` — сервис-пользователю графа: всё дерево под выданной зоной видно нативно, без пер-проектных грантов. Без sudo. Приватный сам дом (mode 700) остаётся единственной стеной; его traverse-only-запись входит в каждый план — именно она позволяет сервису дотянуться до зоны. Честный размен: сервис-пользователь может читать world-readable-файлы под вашим домом; приватные (0600/0700) остаются закрыты.

```text
vesma graph grant ~/LABs [--service-user USER] [--dry-run]
```

| Опция | По умолчанию | Описание |
|-------|-------------|---------- |
| `--service-user` | `vesma` | Системный пользователь, от которого работает служба vesma. |
| `--dry-run` | `false` | Напечатать план, ничего не трогая. |
| `--config / -c` | — | Путь к `config.yaml`. |

### `graph revoke ZONES...`

Закрыть выданные зоны обратно — безопасно для нескольких зон: запись ACL, нужная другой оставшейся зоне (keystone-traverse дома, общий предок), сохраняется до отзыва ПОСЛЕДНЕЙ использующей её зоны. Решает журнал грантов (`~/.config/vesma/graph-grants.json`). Опции те же, что у `grant`.

### `graph grants list`

Показать все выданные гранты, как они выглядят СЕЙЧАС: журнал помнит, что было выдано, `getfacl` проверяет, что есть — каждая зона отчитывается `granted`, `MISSING` или `drifted` (права менялись в обход), рядом — keystone-traverse дома. `--json` отдаёт состояние для скриптов. Работает нативно на хосте и внутри distrobox (транспорт выбирается по среде).

```text
vesma graph grants list [--service-user USER] [--json]
```

Коды выхода: `0` успех · `1` любой отказ сервиса/гейта (гейты регистрации, гейт призрака, ошибки грантов).

### Пример

```bash
vesma graph register vesma ~/LABs/Projects/Project-Vesma/vesma
vesma graph grants list
vesma graph grant ~/LABs --dry-run
vesma graph delete old-project --force --confirm-name old-project
```

---

## `awareness`

Операторская поверхность нативного awareness-heartbeat (ADR-0035): просмотр и
переключение режима доставки, чтение метрик гейта волны-0 из metrics-sidecar —
без ручной правки YAML и без сырого SQL.

### `awareness get`

Показывает `awareness.native_heartbeat_mode` дважды: «сырое» значение из
найденного конфиг-файла и ЭФФЕКТИВНОЕ значение (настройки, которые загрузит
следующий старт сервера — включая env-переопределения). Если задан
канонический env-оверрайд `VESMA_AWARENESS__NATIVE_HEARTBEAT_MODE`, вывод его
называет (файл > env по приоритету двух источников).

```bash
vesma awareness get
#   config file: /home/you/.vesma/config.yaml
#   awareness.native_heartbeat_mode: shadow
#   effective: shadow
```

### `awareness set`

Переключает режим heartbeat end-to-end:

```bash
vesma awareness set shadow   # off | shadow | canary | on
```

Значение валидируется по рождающе-финальной лестнице режимов — неизвестное
значение отклоняется со списком допустимых, и НИЧЕГО не записывается. Запись
атомарна (tmp + rename) и сохраняет все остальные маппинги файла (отсутствующая
секция `awareness:` создается аддитивно). Поскольку запущенный сервер читает
конфиг один раз при старте, команда всегда печатает напоминание о рестарте;
когда супервизор `vesma service` отвечает на control-сокете, в выводе назван
точный рестарт-глагол.

| Режим | Значение (ADR-0035) |
|-------|--------------------|
| `off` *(по умолчанию)* | Кил-свитч — контур полностью инертен. |
| `shadow` | Волна 0: compose + события в metrics-sidecar, ничего не рендерится. |
| `canary` | Волна 1: конверт рендерится последним `TextContent`. |
| `on` | Волна 2: полная доставка. |

### `awareness stats`

Печатает метрики гейта волны-0 из таблицы `awareness_events` metrics-sidecar
(`<data_dir>/metrics.sqlite`) через собственное подключение sink-а — без
сырого SQL:

| Вывод | Значение |
|-------|--------- |
| `tool_call (denominator)` | Каждый диспетчеризованный MCP-вызов — знаменатель воронки. |
| `peer_write` | Вызовы класса записи (стартовая метка числителя свежести). |
| `delta_available` / `heartbeat_delivery` | Срабатывания щупа и доставленные хвосты, с разрезом calm/delta. |
| `heartbeat_suppressed` | Подавленные доставки, в разрезе причин (`rate_cap`, `probe_error`, …). |
| `tail token cost` | Сумма и средний оценённый объём хвостов за окно (бюджетный вход). |

| Опция | По умолчанию | Описание |
|-------|-------------|---------- |
| `--window-hours / -w` | `24` | Окно в часах (1..2160). |
| `--project / -p` | — | Ограничить воронку одним slug-ом проекта. |
| `--config / -c` | — | Путь к `config.yaml`. |

### Пример

```bash
vesma awareness stats
# awareness heartbeat — wave-0 funnel (window 24h)
#   tool_call (denominator): 812
#   peer_write: 23
#   delta_available: 9
#   heartbeat_delivery: 9
#     — state: calm 2 / delta 7
#   heartbeat_suppressed: 0
#   conflict_hint_emitted: 1
#   tail token cost: sum 640 over 9 deliveries (mean ~71)
#   sidecar: /home/you/.vesma/data/metrics.sqlite
```

Отсутствующий sidecar печатает строку-подсказку и завершается с кодом 0
(сломанная плоскость метрик не делает чтение с консоли фатальным). Вывод —
только агрегаты: identity-slug-и никогда не печатаются (нулевой peer-контент,
поза CWE-359 по ADR-0035).

### Связанные ресурсы

- Семантика лестницы режимов: [mcp-tools.md](mcp-tools.md#native-awareness-heartbeat-adr-0035)
- Запись решения: [ADR-0035](../../project/adr/0035-native-awareness-delivery.md)

---

## Коды выхода

| Код | Значение |
|-----|--------- |
| 0 | Успех — включая честные no-op-пути (уже tombstoned `delete`, «nothing to fetch», dry-run-превью) |
| 1 | Ошибка пользователя / среды: неверные значения аргументов, отказанные операции (неизвестный id, tombstoned-строка, отказ супервизора) и вердикты-неудачи (`tags validate` — нарушения, `ledger verify` — несовпадение, `health check` — FAIL, `doctor` — FAIL) |
| 2 | Ошибка использования — неизвестный флаг или отсутствующий обязательный аргумент (умолчание click/Typer). Осознанные перегрузки: `vesma doctor` — только предупреждения; `vesma doctor heal` — только предупреждения; `vesma health check` — ошибка конфига/использования; `vesma metrics session-type` — нет аргументов или неизвестный тип |
| 3 | Специфичный для команды исход — см. таблицу ниже |

CLI не возвращает ненулевой код при «нет результатов» — `vesma search` завершается с кодом 0 и пустой таблицей. WARN и SKIP никогда не меняют код выхода; его меняет только FAIL.

### Коды выхода отдельных команд

Команды с семантикой шире соглашения выше (сверено с исходным кодом CLI; где есть лестница кодов, она названа в `vesma <команда> --help`):

| Команда | Код | Значение |
|---------|-----|----------|
| `vesma doctor` | 0 / 1 / 2 | все проверки прошли / хотя бы одна FAIL / только предупреждения, ничего не сломано |
| `vesma doctor heal` | 0 / 1 / 2 / 3 | чисто (или нечего лечить) / отказы или дефект верификации / только предупреждения / полый владеющий носитель (приоритет над остальными) |
| `vesma health check` | 0 / 1 / 2 | нет FAIL / хотя бы один FAIL / ошибка конфига или использования (WARN/SKIP код не меняют) |
| `vesma tags validate` | 1 | есть нарушения контракта тегов — CI-гейт |
| `vesma ledger verify` | 1 | несовпадение хеша хотя бы одной строки |
| `vesma fetch` | 1 | отклонённое подтверждение, ошибка разрешения или хотя бы одна запись не загрузилась/не импортировалась; отказы гейта остаются 0 с предупреждением |
| `vesma metrics session-type` | 2 / 1 | нет/неверные аргументы / нет metrics sidecar или сбой записи |
| `vesma integration setup` / `update` | 3 | carrier-shadow-отказ или A1-гейт носителя — ничего не развёрнуто |
| `vesma self-update` | 0 / 1 / 2 / 3 | обновлений нет или применено / отказ до любых изменений / применено, затем авто-откат / ОТКАТ НЕ ЗАВЕРШЁН |
| `vesma migrate-store` | 0, 2–16 | собственная лестница — например 2 ошибка использования, 3 отказ обнаружения (нужен явный `--from`), 7 уже перенесено; каждый класс назван в справке команды |
| `vesma config validate` | 0 / 1 | валиден / невалиден |

> Скриптам стоит проверять контракт конкретной команды, а не просто «ненулевой — значит сломано»: код 3 у `self-update` (откат не завершён) и код 3 у `doctor heal` (полый носитель) требуют разных следующих шагов.

---

## См. также

- [getting-started.md](getting-started.md) — первое использование
- [mcp-tools.md](mcp-tools.md) — те же возможности через MCP
- [http-api.md](http-api.md) — те же возможности через HTTP
- [context-filter.md](context-filter.md) — профили фильтра, используемые `add --dry-run` и `filter`
- [tag-contract.md](tag-contract.md) — схема тегов, соблюдаемая здесь
- [runbooks/migrate.md](../admin/runbooks/migrate.md) — операционное руководство по миграции
- [обзор архитектуры](../architecture/overview.md) — структура системы

---

_Последнее обновление: 2026-10-23_
