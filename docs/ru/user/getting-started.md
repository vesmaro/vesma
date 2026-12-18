# Начало работы

**🌐 Language / Язык:** [English](../../en/user/getting-started.md) · Русский

> Полный жизненный цикл пользователя Vesma: установка → сервис → интеграция →
> doctor → обновления → вычистка легаси. Актуально для релиза 6.6.0. Дом
> стора — `~/.vesma/` (с 6.0.0; переезд с 5.x описан в
> [migration-6-0.md](migration-6-0.md)).

Vesma — standalone-сервер памяти и знаний для AI-агентов. Одна утилита `vesma`
ведёт весь цикл: ставит пакет, разворачивает сервис, подключает агентские
харнесы, проверяет здоровье и обновляет саму себя. Каждая команда этой страницы
выполнима на чистой Linux / macOS / WSL2-машине.

Жизненный цикл:

```mermaid
flowchart LR
    A[Установка<br>pip / uv tool / npm / ghcr] --> B[Сервис<br>vesma service install + run]
    B --> C[Интеграция<br>vesma integration setup]
    C --> D[Проверка<br>vesma doctor]
    D -->|цикл| E[Обновление<br>vesma self-update]
    E --> B
    F[Легаси-установка] -->|вычистка| A
```

Для общего контекста см. [обзор архитектуры](../architecture/overview.md). Справочник
по всем подкомандам CLI — [cli-reference.md](cli-reference.md). По каждому
MCP-инструменту — [mcp-tools.md](mcp-tools.md). По каждому HTTP-эндпоинту —
[http-api.md](http-api.md).

> **Подсказка (с 5.6.2).** `-h` работает на любом уровне — `vesma -h`,
> `vesma service -h`, `vesma service start -h`. Не помните флаги — добавьте
> `-h` к любой команде.

---

## Установка

Vesma опубликован на PyPI пакетом **`vesma`** (голый слот — наш, со времён ребрендинга).
Выберите канал:

| Канал | Команда | Что получите |
|-------|---------|--------------|
| **install.sh** — рекомендуемый дефолт | `curl -fsSL https://raw.githubusercontent.com/vesmaro/vesma/main/scripts/install.sh \| bash` | сервер + CLI в СОБСТВЕННОМ venv vesma (`~/.local/share/vesma/venv`), `vesma` в `PATH`, больше ничего не тронуто |
| **uv tool / pipx** — изолированно | `uv tool install vesma` · `pipx install vesma` | та же изоляция под управлением вашего менеджера (обновление: `uv tool upgrade vesma` / `pipx upgrade vesma`) |
| **pip** — голый, в user-site | `pip install --user vesma` | сервер + CLI `vesma` + REST API + MCP-сервер в user-site |
| **npm** | `npm install -g @vesmaro/vesma` | CLI + MCP-сервер из npm-канала |
| **ghcr-контейнер** | см. блок ниже | сервер одной командой, без установки в систему |
| **`vesma self-update apply`** | для уже установленного Vesma | обновление pip-дистрибутива силами утилиты (см. [Обновление](#обновление)) |

### Почему установка по умолчанию — изолированный venv

Vesma никогда не пишет в чужие окружения — это жёсткое правило (с фикс-волны
update-apply 6.2.0, 18.10.2026). `scripts/install.sh` создаёт venv vesma в
каноническом пути лейаута `~/.local/share/vesma/venv` (с учётом
`XDG_DATA_HOME`), ставит пакет туда и кладёт лаунчер `vesma` в `~/.local/bin` —
как pipx/uv-tools: системный Python, чужие venv и окружения агентских харнесов
остаются нетронутыми. Установщик пишет маркер владения (`.vesma-venv` в корне
venv), по которому `vesma self-update apply` понимает, что venv — vesma's, и
обновляет его **на месте**. Запуск `vesma self-update apply` из ЛЮБОГО другого
окружения — чужой venv, дерево pipx/`uv tool` — громко отказывает, называя
правильный путь обновления, вместо записи в чужое окружение.

> **PEP 668 (externally-managed environments).** Debian 12+, Ubuntu 23.04+
> (включая 24.04) и свежие Fedora помечают системный Python как
> externally-managed: голый `pip install vesma` там падает с ошибкой
> `externally-managed-environment`. Это ОС защищает свой Python — документированный
> ответ — изолированный дефолт выше (install.sh, `uv tool`, `pipx`), а не
> `--break-system-packages`. Для существующей голой user-site-установки
> `vesma self-update apply` сам обнаружит externally-managed интерпретатор
> (маркер `EXTERNALLY-MANAGED` в stdlib) и добавит
> `--break-system-packages`; новым установкам это не нужно.

Плюс внешнее LLM-дообогащение: `pip install "vesma[ollama]"` — также `openai`,
`anthropic`, `gemini`.

> **Один пакет, без экстры.** Начиная с 4.1.0 MCP SDK — основная зависимость (ADR-0023):
> базовая установка обслуживает агентские харнесы из коробки, а легасная экстра `[mcp]`
> осталась пустым no-op-алиасом, чтобы старые команды и сниппеты продолжали работать.
> Модель эмбеддингов `vesma-embed-v1` (~30 МБ) встроена в wheel: поиск работает полностью
> офлайн, на CPU, без загрузок и без API-ключей.

> ⚠️ **Имена.** Продукт и CLI — `vesma` (`pip install vesma`). Доребрендинговый пакет
> `mnemos-memory-server` живёт до deprecation и ставит тот же сервер
> (`pip install "mnemos-memory-server[ollama]"` работает весь двойной период).
> `vesma-memory-server` — наше живое зеркало-алиас того же кода.

### Интерактивные вопросы (install.sh)

Обычный запуск `install.sh` в конце задаёт до трёх вопросов «да/нет» (каждый
читается как `[Y/n]` — Enter принимает значение по умолчанию). Что делает
каждый:

| Вопрос | Если ответить «да»… | На машине без VS Code / Copilot |
|--------|---------------------|---------------------------------|
| `Set up VS Code MCP integration now? [Y/n]` | регистрирует MCP-сервер Vesma в VS Code (Copilot) через `mcp-setup.sh` | отвечайте `n` — ничего не записывается; скрипт можно запустить позже |
| `Deploy agent integration pack (instructions+skills+prompts)? [Y/n]` | разворачивает поведенческий пак во все обнаруженные харнесы (под капотом — `vesma integration setup`) | ответ `y` безопасен и здесь — он таргетирует только реально найденные харнесы; не найдено ни одного — no-op |
| `Wire Vesma MCP to all Copilot agents? [Y/n]` | добавляет MCP-тулы `vesma_*` во frontmatter'ы Copilot-агентов | отвечайте `n` — он трогает только файлы Copilot-агентов |

У каждого вопроса есть тихая форма для скриптов и CI: `--mcp` / `--no-mcp`,
`--instructions` / `--no-instructions`, `--wire-agents` /
`--no-wire-agents`. Пак и обвязку можно развернуть (или переразвернуть) позже
в любой момент командой `vesma integration setup` — она идемпотентна.

### Что вы должны увидеть

Запуск рекомендуемого канала:

```bash
curl -fsSL https://raw.githubusercontent.com/vesmaro/vesma/main/scripts/install.sh | bash
```

Хвост успешного прогона (дословно):

```text
✓  Vesma installed. Next steps:
  • Run 'vesma completion' to enable shell autocompletion
  • Run 'vesma integration setup' to deploy behavioral instructions to your agent harness
  • Run 'vesma doctor' to verify your installation
✓  Try it:
    vesma add 'Hello' --tags project:test,agent:setup,vesma:learning
    vesma search 'Hello'
```

Затем поднимите сервис и проверьте его, как описано в разделе
[Сервис](#сервис-vesma-service):

```bash
vesma service install                        # манифесты, каталоги, venv, юнит
systemctl --user enable --now vesma.service  # автозапуск (Linux, systemd user)
vesma service health                         # ожидаем: OK
```

Ответ `OK` от `vesma service health` — подтверждение, что развёртывание
живое; `vesma doctor` — гейт по всей установке.

### Контейнер одной командой

Образ публикуется в `ghcr.io/vesmaro/vesma`; работает и `docker` — замените `podman` на `docker`:

```bash
export VESMA_API__TOTP_MASTER_KEY=$(python3 -c "import secrets; print(secrets.token_urlsafe(32))")
podman run -d --name vesma \
  -p 8787:8787 \
  -v vesma-data:/data \
  -v vesma-vault:/vault \
  -e VESMA_API__TOTP_MASTER_KEY="${VESMA_API__TOTP_MASTER_KEY}" \
<!-- version:image -->
  ghcr.io/vesmaro/vesma:6.23.4
<!-- /version:image -->

curl -s http://localhost:8787/health | jq
```

<!-- version:tags -->
Теги: :`6.23.4` (фиксированная) · `:latest` (rolling).
<!-- /version:tags -->

Полное руководство: [container-deployment.md](../admin/runbooks/container-deployment.md).

### Фиксация версии

<!-- version:pip -->
```bash
pip install vesma==6.23.4
```
<!-- /version:pip -->

<!-- deprecated-note: линейка 4.x шла wheel'ом vesma_memory_server-*.whl; с 5.0.0 артефакт
релиза — vesma-<версия>-py3-none-any.whl (приложен к GitHub-релизу и опубликован на PyPI —
`pip install vesma` ставит тот же wheel). -->

### Предварительные требования

| Инструмент | Версия | Зачем |
|------------|--------|-------|
| Python | ≥ 3.11 | Минимальная среда выполнения (решается через `pip` — ручной venv не нужен) |
| `uv` или `pipx` | последняя | Опционально, для изолированной tool-установки |

> **Замечание об ОС.** Vesma разрабатывается на Linux (Arch, Fedora, Ubuntu 22.04+)
> и регулярно проходит smoke-тест на macOS. Windows работает через WSL2. Юнит systemd
> в `contrib/systemd/` — только для Linux.

> **Не всякий Linux.** Два класса сбоев установки, о которых стоит знать заранее:
>
> - **musl / Alpine не поддерживается.** Зависимость `onnxruntime` (рантайм
>   эмбеддингов) не публикует musllinux-колёс, поэтому на Alpine
>   `pip install vesma` падает с `No matching distribution found for
>   onnxruntime>=1.20`. Колеса нет — берите
>   [контейнер](../admin/runbooks/container-deployment.md).
> - **Голые образы Debian / Ubuntu / Fedora не содержат `python3`/`pip`**, а там, где
>   дистрибутивный `pip` есть, он принуждает PEP 668: системная установка
>   отклоняется с `error: externally-managed-environment`. Ставьте изолированным
>   инструментом — `uv tool install vesma` или `pipx install vesma` (они держат
>   собственное окружение и обходят запрет) — или берите контейнер.

> **Железо.** Встроенная `vesma-embed-v1` комфортно работает на одном ядре CPU.
> GPU не требуется. VM с 2 vCPU / 2 ГБ ОЗУ достаточно для личного использования.

> **venv — только install-флоу.** Ручное создание venv (python -m venv, руками
> переименованные каталоги вида `venv-5.x`) запрещено: сервисный слой ожидает
> venv, созданный `vesma service install` (`~/.local/share/vesma/venv/` и
> `venvs/<name>/`). Старые ручные venv — признак легаси-установки, см.
> [Вычистка старых установок](#вычистка-старых-установок).

---

## Сервис (`vesma service`)

Сервис — это супервайзер, управляющий компонентами Vesma по control-сокету:
встроенное ядро памяти, борд и дочерние компоненты из манифестов. Он же —
правильный способ держать Vesma запущенным на машине (юнит systemd user).

| Команда | Назначение |
|---------|-----------|
| `vesma service install` | Разворачивает сервис: манифесты компонентов, data-каталоги, venv, юнит systemd user. Идемпотентна — повторный запуск пересоздаёт артефакты (ручные правки юнита затираются by design) |
| `vesma service run` | Запускает супервайзер на переднем плане: control-сокет + встроенное ядро + компоненты. Одноэкземплярная: если живой супервайзер уже отвечает на сокете — выход 0 |
| `vesma service status [component]` | Дерево состояний компонентов (running/stopped/failed + PID, uptime) как JSON |
| `vesma service health [component]` | Вердикт здоровья супервайзера: OK / DEGRADED / FAIL с причиной. Используйте после start/restart, чтобы убедиться, что компонент поднялся |
| `vesma service start {component}` | Запустить компонент (идемпотентно: уже запущенный — не ошибка) |
| `vesma service stop {component}` | Остановить компонент (идемпотентно); `--force` — SIGKILL для зависшего процесса |
| `vesma service restart {component}` | Реальный цикл stop-then-start (не идемпотентен по контракту) — для перечитывания конфига или манифеста |
| `vesma service logs {component}` | Последние строки лога компонента (`--tail N`, по умолчанию 100; `--follow`/`-f` — поток до остановки источника) |
| `vesma service uninstall [name]` | Удалить один компонент или всю установку (`--all`). Убираются только файлы, которыми владеет install-флоу (манифест, env-файл, venv); **данные компонентов сохраняются** |

Типовой цикл:

```bash
vesma service install                 # манифесты, каталоги, venv, юнит
systemctl --user enable --now vesma.service   # автозапуск (юнит ~/.config/systemd/user/vesma.service)
vesma service status                  # дерево состояний — требует живого супервайзера
vesma service health                  # вердикт здоровья после старта
vesma service logs core --follow      # хвост лога компонента
```

Без systemd (контейнер, ручной режим) супервайзер запускается на переднем плане:

```bash
vesma service run
```

Все клиентские глаголы (status/health/start/stop/restart/logs) говорят с
супервайзером через control-сокет `${XDG_RUNTIME_DIR}/vesma/control.sock`;
флаг `--socket` указывает нестандартный сокет (тесты, мульти-инстанс). Когда
сокет не отвечает, команда завершается с подсказкой запустить
`vesma service run`.

Логи при systemd идут в journald (`vesma service logs` — journalctl-фильтр по
идентификатору); без systemd — в `~/.local/state/vesma/logs/<name>/` с ротацией
10 МБ × 5. Никаких «третьих мест» логов контракт не допускает.

---

## Компоненты

Vesma поставляет бандл компонентов — `board` (локальный дашборд) и `metrics` —
и принимает **operator-authored компоненты**: любой валидный манифест,
положенный в `~/.config/vesma/components.d/`. Двумя каноническими
семействами глаголов управляют все (CLI topology v2): глаголы реестра на
`vesma service components` (`install` / `update` / `configs` / `status`) и
рантайм-глаголы на `vesma service` (`start` / `stop` / `restart` / `logs`):

```bash
vesma service components install --all   # манифесты, per-component venv, юнит systemd user
vesma service components status          # реестр: происхождение, версия, live-состояние
vesma service start --all                # или NAME — голые вызовы массовых мутаций не делают
vesma service logs board --follow        # хвост лога одного компонента
```

`vesma service components install --all` — та же полная установка, что
`vesma service install`; далее `vesma service components status` — ответ
одним взглядом: он читает состояние с диска и работает даже при выключенном
супервизоре, честно помечая live-колонку, когда дотянуться до него не
удалось. Голые вызовы жизненного цикла (`vesma service start` без NAME или
`--all`) громко отказывают — массовыми мутациями они никогда не бывают.

**Operator-authored компоненты.** Манифест, который вы сами положили в
`components.d`, — ваш: движок никогда его не перезаписывает —
`vesma service components update NAME` для такого файла отказывает
(«managed by operator, edit the file»). Из бандла релиза перегенерируются
только бандл-манифесты (`board`, `metrics`) (`vesma service components
update NAME` / `--all`; прошлые байты сохраняются как бэкап `.pre-regen.bak`).

Полный справочник глаголов с кодами выхода — в
[cli-reference.md](cli-reference.md#команды-компонентов).

---

## Doctor

`vesma doctor` — одна команда здоровья по всей локальной установке:

```bash
vesma doctor
```

Каждая проверка печатает PASS / WARN / FAIL с конкретной подсказкой.
Код выхода: `0` — здорово, `1` — хотя бы один FAIL, `2` — только предупреждения.
`--json` отдаёт результаты для скриптов и CI.

Четыре подкоманды:

| Команда | Назначение |
|---------|-----------|
| `vesma doctor fix` | Авто-починка WARN-уровня: устаревшие файлы интеграции → `integration update`, неподключённые агенты → `integration setup`, отсутствующая регистрация MCP → регистрация. `--dry-run` показывает, что было бы исправлено, без исполнения. FAIL-уровень автоматически не чинится никогда |
| `vesma doctor service` | Проверка сервис-установки по layout-контракту (DR-01…DR-13): права и владение каталогами, целостность venv, утечка user-site, уникальность venv, дрейф юнита. Только чтение: находки несут готовую команду исправления, но doctor сам ничего не исполняет |
| `vesma doctor paths` | Таблица путей — где лежит каждый артефакт (конфиг, data-каталог, БД, vault, кэш, completion) — без запуска проверок |
| `vesma doctor heal` | Переносит НАШИ штампованные дубли-артефакты (`vesma-*` + штамп `vesma-integration`) со skills-поверхностей (`~/.agents/skills`, `~/.copilot/skills`) в timestamp-бэкап, когда слоем владеет живой плагинный носитель; выполняет композитную проверку с автоматическим откатом. По умолчанию — dry-run-превью; `--apply` исполняет. `mcp.json` и все vendor-state поверхности — только чтение по конструкции |

> **Легаси-написание.** Старый флаг `vesma doctor --fix` ещё принимается, но печатает
> подсказку deprecation — канон с 5.6.2: `vesma doctor fix` (подкоманда).

Полный девелоперский гейт (только для контрибьюторов): клонируйте репозиторий,
`uv sync --extra dev`, затем `make verify` — ruff + mypy `--strict` +
bandit + pip-audit + набор тестов. Если `pip-audit` жалуется на закреплённую CVE,
см. [ранбук по обновлению зависимостей](../admin/runbooks/dependency-updates.md).

---

## Самолечение (Phase 2)

`vesma doctor heal` лечит один класс дефектов: **штампованные дубли** — копии
собственных скилл-артефактов Vesma (префикс `vesma-*` со штампом владения
`vesma-integration`), оказавшиеся в skills-поверхностях `~/.agents/skills` и
`~/.copilot/skills` под живым плагинным носителем.

```bash
vesma doctor heal            # превью плана — ноль мутаций (по умолчанию)
vesma doctor heal --apply    # исполнить план
```

- **Dry-run по умолчанию.** Без `--apply` команда печатает план переносов и
  ничего не меняет.
- **Перенос, а не удаление.** Каждый дубль уезжает одним атомарным rename в
  timestamp-бэкап — `~/.local/share/vesma/backups/skills-prune-<UTC>`, поэтому
  любой перенос обратим.
- **Проверка с авто-откатом.** После переносов работает композитная проверка;
  при провале весь батч автоматически возвращается из бэкапа, а дефект
  докладывается громко.
- **Бэкапы живут 14 дней.** Timestamp-каталоги бэкапов старше этого срока
  чистятся только при явном запуске команды — никогда в фоне.
- **Жёсткая граница.** `mcp.json` и любые MCP/конфиг-файлы команде запрещены —
  всегда.
- **Проверка после рестарта.** Живые харнесы могут кэшировать свои списки
  скиллов; после лечения отчёт помечает затронутые поверхности «verify after
  restart», вместо того чтобы обещать живую свежесть.

Контракт самолечения через другой инструмент (лечение штампованных артефактов
внутри store-слоёв носителя) описан отдельно в
[проектном seam-документе](../../project/him-seam-plugin-sync-heal.md) — vesma
этот инструмент в Phase 2 не вызывает и его вывод не разбирает.

---

## Health check

Если `vesma doctor` отвечает на вопрос «цела ли установка», то `vesma health check`
отвечает «работает ли функциональность»: семь функциональных проб (roundtrip памяти,
compress/retrieve, assemble/usage, статус графов, свежесть recall, транспорт, хуки)
с текстовым или JSON-отчётом и кодами выхода 0/1/2. Каждый запуск с включённой
историей пишет в metrics sidecar; `vesma health trends --out health.html`
отрисовывает накопленные тренды в автономный офлайн HTML. Подробности — в
[CLI-справочнике](cli-reference.md#health).

---

## Интеграция и MCP

**Ручная настройка MCP отменена.** Не добавляйте блоки в `mcp.json` и родные
конфиги харнесов руками — единственный путь: утилита. (Старые сниппеты ручной
регистрации, которые вы могли встретить в ранних доках, больше применять не нужно.)

### Развёртывание

```bash
vesma integration setup
```

Один неинтерактивный проход: обнаруживает все харнесы этого хоста, регистрирует
MCP-сервер в каждом поддерживаемом, разворачивает поведенческий пак (инструкции,
скиллы, промпт-режим) и подключает всех агентов. Идемпотентна: повторный запуск
обновляет устаревшее, не дублируя. Сбой одного таргета не блокирует остальные.

| Флаг | Действие |
|------|---------|
| `--target <имя>` (`-t`, можно повторять) | Только указанные харнесы: `copilot`, `zcode`, `pi`, `hermes`, `claude-code`, `cursor`, `codex`, `windsurf`, `agents`… |
| `--no-wire-agents` | Пропустить подключение агентов к MCP |
| `--select a,b` | Подключить только перечисленных агентов |
| `--no-mcp` | Не регистрировать MCP-сервер |
| `--dry-run` | Показать, что будет развёрнуто, без записи |
| `--home <путь>` | Развёртывание в альтернативный home (другой контейнер, dotfiles-чеккоут) |

### Обновление развёрнутого

После обновления пакета освежите уже развёрнутые файлы:

```bash
vesma integration update            # все харнесы
vesma integration update -t zcode   # только один
```

Обновляются только файлы с устаревшим штампом версии пака. Остальные глаголы
группы: `vesma integration detect` (что обнаружено и куда развёрнуто),
`vesma integration verify` (сверка развёрнутых файлов с паком),
`vesma integration uninstall` (снимает только файлы со штампом пака).

### Статус памяти

В любой момент можно посмотреть, как память подключена к каждому обнаруженному
харнесу:

```bash
vesma integration memory
```

Отчёт только для чтения, по каждому харнесу: состояние пака (штампы),
MCP-регистрация (только ключи серверов), маркеры локального хранилища и активный
режим приоритета (`overlay+mirror` по умолчанию; ADR-0034). Прежнее написание
`vesma memory status` работает как скрытый устаревший алиас.

Полная карта таргетов и флагов — [руководство по интеграции](integration-guide.md);
копипаст-блоки для нестандартных харнесов — [mcp-presets.md](../../../integrations/mcp-presets.md).

---

## Completion

```bash
vesma completion            # автоопределение $SHELL и установка
vesma completion zsh        # явно: bash / zsh / fish
vesma completion --show-instructions   # инструкция ручной установки без записи файлов
```

Устанавливает скрипты автородного движка (`vesma __complete`): команды,
подкоманды, опции и значения опций на любом уровне, с описаниями кандидатов
(zsh и fish показывают описания; bash — только значения, его readline не умеет
их рисовать). Идемпотентно: повторный запуск перезаписывает скрипты и обновляет
встроенный штамп версии.

`vesma doctor` знает о штампе: устаревший скрипт completion даёт WARN с командой
`vesma completion` для обновления. Ручные source-строки для bashrc/zshrc — в
`vesma completion --show-instructions`.

---

## Первая запись (CLI)

```bash
vesma add "Hello world" --tags "project:test,agent:getting-started,vesma:learning"
```

Ожидаемый вывод:

```text
✓ Saved: Hello world (550e8400-e29b-41d4-a716-446655440000)
```

Vesma автоматически:

1. **Записал запись в SQLite** по пути `~/.vesma/data/vesma.db` (создаётся при первом запуске).
2. **Отразил её в Obsidian-vault** `~/.vesma/vault/` как markdown-файл с YAML-фронтматтером.
3. **Проверил контракт тегов** — `project:test` + `agent:getting-started` + `vesma:learning` —
   корректная тройка. Пропустите один из тегов, и вместо подтверждения получите
   `❌ Tag contract violation: ...`.

Контракт тегов описан в [tag-contract.md](tag-contract.md). Коротко: каждая запись требует
**ровно одного** `project:<slug>`, **ровно одного** `agent:<slug>` и **хотя бы одного**
`vesma:<subtype>` (например, `vesma:learning`, `vesma:bug-pattern`, `vesma:decision`). Старое написание `mnemos:` принимается как входной алиас везде и нормализуется в канон; в хранилище теги сохраняют каноническую форму `vesma:*`.

> **Замечание.** Свежедобавленная запись получает статус `raw`, но сразу видима
> поиску: по умолчанию `vesma search` включает и `raw`-записи (полнотекстовая
> нога), так что сохранённое не прячется на время доводки. Фоновый процессор
> (работает в режимах MCP и HTTP API, а в CLI-развёртывании —
> `vesma processor start`) затем кластеризует, синтезирует, проверяет качество
> и публикует записи; до тех пор `vesma doctor` считает их «awaiting
> refinement». Доводка касается зрелости вектор-индекса, а не видимости:
> векторная нога покрывает записи в статусе `published`. Перестроить индекс
> вручную: `vesma reindex`.

Внешний контент — отдельные подкоманды (с 5.6.2): `vesma ingest url URL` (страница
из веба) и `vesma ingest file PATH` (локальный файл), обе с `--dry-run` для
предпросмотра контекстного фильтра.

## Первый поиск

Гибридный поиск объединяет полнотекстовый FTS5 SQLite с векторным сходством
и сливает ранжирования через Reciprocal Rank Fusion (RRF):

```bash
vesma search "hello"
```

Полезные флаги:

| Флаг | Действие |
|------|---------|
| `--limit N` / `-l N` | Максимум результатов (по умолчанию 10) |
| `--project P` / `-p P` | Ограничить slug'ом проекта |
| `--tags T` | Фильтр по тегам (через запятую) |
| `--published-only` | Только записи, опубликованные конвейером |

Для программного доступа с расширенными опциями (вес вектора, сырой контент, фильтр
по тегам) используйте HTTP API — см. [http-api.md](http-api.md).

---

## Ваш проект индексируется сам (граф проектов)

Vesma умеет индексировать и **структуру кода** проекта — схемы файлов, поиск по
символам, трассировку вызовов — без единого байта исходника в хранилище. Это
[граф проектов](project-graph.md), включённый по умолчанию. С волны PG-0.5 он
не требует настройки: **ваш проект индексируется сам**. Первый MCP-вызов (или
хук `pre_llm_call`), который агент делает внутри каталога с packaging-манифестом
(`pyproject.toml`, `package.json`, `go.mod`, `Cargo.toml` или `setup.py`),
авторегистрирует и индексирует проект в фоне (`auto_index`, причина аудита —
`auto-first`). Ни явного вызова, ни инструкций, ни скиллов.

Что происходит, по шагам:

1. Работайте в проекте как обычно — агент вызывает там любой MCP-инструмент.
2. Первый индекс идёт в фоне (`auto-first`); дальше строка-маячок в выводе
   `assemble_context` сама сообщает свежесть графа.
3. Проверьте: `vesma_project_graph_status` (сначала найдите `project_id` через
   `vesma_list_graph_projects`).

Предпочитаете явный путь? Зарегистрируйте корень вручную
(`mgr.sqlite.save_project(Project(name="myproj", paths=["/abs/path/to/myproj"]))`)
и вызовите `vesma_index_project` с `project_id` и `agent` — ручной поток
доступен всегда, а успешный ручной индекс к тому же снимает приостановку
авто-пути.

Не хотите этого? Два выключателя в `config.yaml`: `code_graph.auto_index:
false` останавливает только фоновый авто-путь (ручные инструменты
работают); `code_graph.enabled: false` выключает всю поверхность — каждый
вызов графа отвечает `code: "disabled"`. Полный гид:
[project-graph.md](project-graph.md).

---

## Подключите ваш харнес (MCP)

MCP-сервер — основная поверхность интеграции: ваш агентский харнес порождает
`vesma mcp-server` по stdio и получает полный набор инструментов `vesma_*`.
Выберите свой харнес:

| Харнесс | Самый быстрый путь |
|---------|--------------------|
| VS Code Copilot | `curl -fsSL …/scripts/mcp-setup.sh \| bash`, затем перезагрузить окно |
| Claude Code | `vesma integration setup --target claude-code` (нативный `CLAUDE.md` + MCP scope пользователя) или `claude mcp add --scope user vesma -- vesma mcp-server` |
| Cursor | `vesma integration setup --target cursor` или вставить одну строку в `~/.cursor/mcp.json` |
| OpenCode | вставить один блок в `~/.config/opencode/opencode.json` |
| Codex / Windsurf | `vesma integration setup --target codex` / `--target windsurf` (слияние в родной конфиг) или по одному TOML / JSON блоку |
| ZCode, pi, Hermes Agent | `vesma integration setup --target zcode` / `--target pi` / `--target hermes` |
| Всё остальное | [adapter-template.md](../../../integrations/adapter-template.md) |

**Полные инструкции для копирования для каждого харнесса собраны на одной странице:
[Подключите Vesma к любому харнесу](../../../integrations/mcp-presets.md).** Поведенческий
слой — инструкции, скиллы и режим промпта, из-за которых агенты реально *пользуются*
памятью, — отдельный шаг в один проход:

```bash
vesma integration setup
```

Простая команда развёртывает пак во **все обнаруженные харнесы этого хоста и
подключает всех агентов** — неинтерактивно и идемпотентно (повторный запуск
обновляет устаревшее). Флаги сужают: `--target <имя>` (можно повторять) ставит
только в указанный харнес, `--no-wire-agents` пропускает wiring агентов.
Все таргеты и флаги — в [руководстве по интеграции](integration-guide.md).

### Статус памяти

В любой момент можно посмотреть, как память подключена к каждому обнаруженному
харнесу:

```bash
vesma integration memory
```

Отчёт только для чтения, по каждому харнесу: состояние пака (штампы),
MCP-регистрация (только ключи серверов — vesma и внешние движки памяти,
видимые в конфиге харнесса), маркеры локального хранилища (существование и
время изменения, никогда не содержимое) и активный режим приоритета
(`overlay+mirror` по умолчанию; ADR-0034). Канонический домен с CLI
topology v2; прежнее написание `vesma memory status` — скрытый устаревший
алиас.

Ручная справка для VS Code — `mcp.json` уровня user или workspace:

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

> **Примечание о ключе реестра.** Ключ `"vesma"` в MCP-конфигах — это *регистрационное имя*
> сервера, которое integration-слой читает и ведёт (`servers["vesma"]`); ребрендингом оно не
> тронуто. *Команда* — `vesma mcp-server`.

> **Подсказка — режим автосбора.** Установите `VESMA_AUTO_COLLECT=1` в блоке `env`
> сервера, чтобы Vesma предлагал агенту вызывать `vesma_save_context` каждые ~6
> вызовов инструментов. О компромиссах см. [mcp-tools.md#auto-collect-mode](mcp-tools.md#режим-auto-collect).

---

## Запуск HTTP API (опционально)

Для не-MCP клиентов, дашбордов и A2A-трафика:

```bash
vesma serve --host 127.0.0.1 --port 8787
```

| Эндпоинт | Назначение |
|----------|-----------|
| `http://127.0.0.1:8787/health` | Проверка живости |
| `http://127.0.0.1:8787/metrics` | Статистика (в стиле Prometheus) |
| `http://127.0.0.1:8787/docs` | Swagger UI |
| `http://127.0.0.1:8787/v1/sessions` | A2A sessions API (M16) |

> **Безопасность.** Значение по умолчанию — привязка к `127.0.0.1`. Не выставляйте
> порт наружу без обратного прокси с аутентификацией — см. [security.md](../admin/security.md).

Когда работает сервис-супервайзер (`vesma service run` или юнит), ядро HTTP API
уже встроено в него — отдельный `vesma serve` не нужен.

Быстрая проверка:

```bash
curl -s http://127.0.0.1:8787/health | jq
# {"status":"ok"}
```

---

## Обновление

**Проверка обновлений — включена по умолчанию, тихая.** Vesma спрашивает у PyPI
«есть ли версия новее?» одним GET версионного манифеста (таймаут 3 с, никакой
телеметрии, ничего не отправляется), кэширует ответ на 24 часа в
`<data_dir>/update-check.json` и показывает в `vesma stats`, в `vesma --version`
(строка в stderr) и одной INFO-строкой при старте сервера. Офлайн-машины не
страдают: неудачная проверка отдаёт кэшированный ответ (с пометкой «stale») и
никогда ничего не ломает. Выключить проверку:

```bash
VESMA_UPDATES_CHECK=off vesma serve      # жёсткий env-выключатель
```

или в `config.yaml` (env-эквивалент: `VESMA_UPDATES__CHECK_ENABLED=false`):

```yaml
updates:
  check_enabled: false
```

### Обновление Vesma: `vesma self-update`

> С появления компонентного UX (6.2.0) семейство само-обновления приложения
> живёт под `vesma self-update` — топ-левел `update` теперь глагол
> перегенерации манифестов компонентов. Legacy-флаговые формы (`vesma update
> --yes`, `--check`, …) работают как скрытые алиасы.

**Одна команда обновляет всю установку.** `vesma self-update` смотрит, что
установлено — pip-копию, из которой работает этот vesma, пак интеграций,
обёртки хуков zcode, системный профиль и `vesma.service` — спрашивает PyPI,
**печатает план до того, как что-либо изменится**, и в терминале задаёт
вопрос `Apply the plan? [y/N]`. Затем применяет обновление, проверяет
здоровье сервиса и **откатывается сам**, если проверка, зелёная до обновления,
после него стала красной.

```bash
vesma self-update                   # план → подтверждение → применение → проверки
vesma self-update --dry-run          # только план, ничего не меняется
vesma self-update --yes              # без вопроса; включая системный профиль (sudo -n)
vesma self-update --yes --scope=user # без вопроса; только своё — без повышения прав
vesma self-update rollback           # назад, к состоянию до последнего обновления
vesma self-update check              # только отчёт
vesma self-update apply --to 6.0.0   # низкоуровнево: один пользовательский CLI, пин
vesma self-update timer install      # недельная автоматизация
```

Коды выхода: `0` — всё актуально либо применено (также когда напечатан только
план: без `--yes` и без терминала); `1` — отказ, ничего не изменилось; `2` —
применено, затем откатлено автоматически; `3` — откат не завершён, отчёт
перечисляет каждую часть и точные команды для выполнения вручную.

> Нога системного профиля выполняет обновление через `sudo -n`, используя
> console-скрипт **вашего** пользовательского venv — та же граница доверия,
> что у заменённого ручного ритуала; см. примечание в
> [справочнике CLI](cli-reference.md#что-исполняет-системная-нога).

Непосредственно перед первым изменением запуск пишет снимок
(`~/.local/share/vesma/self-update/snapshot.json`): версию каждой части до и
после обновления. `vesma self-update rollback` использует его, чтобы вернуть
предыдущее состояние. **Ограничение:** системный профиль пересобирается из
PyPI, поэтому откат обновления, затронувшего его, требует сети.

Недельный таймер (`vesma self-update timer install`) выполняет
`vesma self-update --yes --scope=user`: без вопроса и никогда не повышая
права — системный профиль и сервис остаются в ведении оператора.
`vesma self-update timer uninstall` / `timer status` снимают таймер и
показывают его состояние.

`vesma self-update apply` — **низкоуровневый примитив**: обновляет ту pip-копию,
которой владеет этот vesma — на месте для venv-установки с маркером, через
`pip --user` для голого user-site — плюс npm best-effort. Без плана, снимка
и отката. Чужие окружения и деревья pipx/`uv tool` отклоняются с именованным
путём обновления. `--to VERSION` закрепляет версию или откатывает на неё.
Каждый запуск дописывает запись в `~/.local/share/vesma/update-history.json`
и удаляет доребрендинговые legacy-дистры (`vesma-memory-server`,
`mnemos-memory-server`) из того же окружения. `vesma self-update components`
— инвентарь поверхностей обновления (только локальное состояние, без сети;
`--json` для скриптов).

`apply` и `--scope user` трогают только то, чем владеет этот vesma. Чужие
окружения (venv другого продукта) и деревья менеджеров (pipx, `uv tool`)
отклоняются с exit 1 и нулём записей; прод-венвы, Go-бинарники и контейнеры
молча не обновляются никогда — они только в отчёте (помечены `MANUAL GATE` /
`report only`). После обновления перезапустите агент-харнес / `vesma serve`,
чтобы подхватить новую версию; `vesma.service` перезапускает сам запуск, как
только изменился системный профиль.

Старые флаговые формы (`--check`, `--to`, `--install-timer`,
`--uninstall-timer`) работают как скрытые устаревшие алиасы с подсказкой в
stderr — новые скрипты пишите на командах выше.

Шаблоны юнитов таймера лежат в
[`contrib/vesma-update.service`](../../../contrib/vesma-update.service) /
[`.timer`](../../../contrib/vesma-update.timer) — в шапке файлов объяснена
адаптация под distrobox (по одному `distrobox-enter` ExecStart на бокс) и что
никогда не обновляется автоматически.

---

## Переезд на новую машину

Vesma не несёт машинно-привязанного состояния: установите на новой машине,
выгрузите на старой, импортируйте на новой. Короткий чеклист:

1. **Остановите сервис на старой машине до SQLite-экспорта** — хранилище
   должно молчать: `vesma service stop core`, затем `vesma service status`
   для подтверждения.
2. **Экспорт** на старой машине: `vesma export -o vesma-full.sqlite -f sqlite`
   (форматы, фильтры, шифрование — [export-import.md](export-import.md)).
3. **Установка** на новой машине — [Установка](#установка).
4. **Импорт** на новой машине: `vesma import vesma-full.sqlite`. Векторы либо
   регенерируются из контента (JSON), либо приезжают внутри снимка (SQLite);
   экспорт несёт vault — цель с пустым vault получает его восстановленным
   при импорте.
5. **Перенесите руками** — экспорт этого не содержит: `~/.vesma/config.yaml`
   (или ваш нестандартный путь `VESMA_CONFIG`), секретные env-файлы
   `~/.config/vesma/env/` (токены; сохраняйте права `0600` на копии) и
   data-каталоги компонентов `~/.local/share/vesma/<name>/`, если компоненты
   работали.
6. **Разверните обвязку** на новой машине: `vesma integration setup`, затем
   `vesma doctor` как гейт.

---

## Вычистка старых установок

Установки времён ребрендинга и сервис-трека оставляют на машине артефакты под
старыми именами. Здесь два сценария. Перед любым из них зафиксируйте текущее
состояние: `vesma doctor paths` (куда смотрит конфиг), `vesma self-update components`
(какие дисты стоят).

### Сценарий А — вычистить легаси, сохранив базу данных

База, vault и конфиги **остаются на месте**. Удаляется только механика старых
имён. Порядок важен: сначала обновите уцелевшую установку и перенесите
легаси-стор 5.x, и только потом сносите механику старых имён.

**Что сохранить (не удалять):**

| Путь | Что это |
|------|---------|
| `~/.vesma/` | Стор движка (канон с 6.0.0): `data/vesma.db` (SQLite + векторный индекс), `vault/` (зеркало Obsidian), `config.yaml`, `logs/` |
| `~/.mnemos/` | Легаси-стор эпохи 5.x — **до миграции не удалять**: сначала `vesma migrate-store --from ~/.mnemos --to ~/.vesma` ([migration-6-0.md](migration-6-0.md)) |
| `~/.config/vesma/` | Конфиг сервис-слоя: `vesma.yaml`, манифесты `components.d/`, env-файлы `env/` |
| `~/.local/share/vesma/` | Данные компонентов + venv движка и компонентов (`venv/`, `venvs/`) — владелец: install-флоу, руками не трогать |
| `~/.local/state/vesma/` | Логи, журнал переходов, fallback runtime |
| `~/.cache/vesma/` | Кэш — регенерируемое, можно удалять в любой момент (создастся заново) |

**Что удалить:**

```bash
# 1. сначала обновите уцелевшую установку — все шаги ниже рассчитаны на актуальный vesma
vesma self-update apply

# 2. перенесите легаси-стор 5.x, прежде чем что-либо сносить (dry-run по умолчанию;
#    полное руководство — migration-6-0.md)
vesma migrate-store --from ~/.mnemos --to ~/.vesma           # только план
vesma migrate-store --from ~/.mnemos --to ~/.vesma --apply   # реальный перенос

# 3. pip-дистры старых имён (оставить один актуальный дист; список — vesma self-update components)
pip uninstall mnemos-memory-server vesma-memory-server

# 4. легаси-юниты vesma-* (systemd user)
systemctl --user disable --now vesma-*.service 2>/dev/null
rm -i ~/.config/systemd/user/vesma-*.service ~/.config/systemd/user/vesma-*.timer
systemctl --user daemon-reload

# 5. старые sh-обёртки и лаунчеры старых имён
rm -i ~/.local/bin/vesma ~/.local/bin/vesma-*

# 6. старые completion-скрипты (легаси-локация 5.x; актуальные живут в
#    ~/.vesma/completion/ — их не трогать)
rm -i ~/.mnemos/completion/vesma.*

# 7. легаси venv-каталоги с версиями в имени (созданные руками — НЕ канонические vesma/venv*)
rm -ri ~/venv-5.x   # пример: любой ручной venv старой установки
```

Затем обновите то, что осталось, до актуального состояния:

```bash
vesma migrate-store --from ~/.mnemos --to ~/.vesma --apply
                            # стор должен переехать на 6.x до гейта
                            # (пропустите, если перенесли на шаге 2 выше — или легаси-дома не было)
vesma completion            # пересоздать актуальные скрипты completion
vesma integration update    # освежить развёрнутый пак
vesma doctor                # база здоровья — все проверки должны быть зелёными
vesma doctor service        # сервис-установка по контракту layout v1
```

### Сценарий Б — полное удаление без сохранения

> ⚠️ **НЕОБРАТИМО.** Стор `~/.vesma/` (база, векторный индекс, vault, логи;
> легаси-стор эпохи 5.x `~/.mnemos/` стирается вместе с ним),
> конфиги сервис-слоя и все данные компонентов стираются без возможности
> восстановления. Если данные хоть что-то значат — сначала сделайте выгрузку:
> `vesma export backup.json` (см. [export-import.md](export-import.md)).

```bash
# 1. корректный teardown сервиса силами утилиты (остановка + снятие юнита + артефакты)
vesma service uninstall --all

# 2. снять таймер обновлений
vesma self-update timer uninstall

# 3. снять поведенческий пак со всех харнесов (только файлы со штампом пака)
vesma integration uninstall

# 4. дисты и глобальный npm-пакет
pip uninstall vesma vesma-memory-server mnemos-memory-server
npm uninstall -g @vesmaro/vesma 2>/dev/null

# 5. юниты сервис-слоя, если что-то осталось
systemctl --user disable --now vesma.service 2>/dev/null
rm -i ~/.config/systemd/user/vesma*.service ~/.config/systemd/user/vesma-update.{service,timer}
systemctl --user daemon-reload

# 6. каталоги данных и конфигов — всё целиком (~/.mnemos — легаси-дом 5.x).
#    Проверьте ~/.local/share/vesma ДО массового удаления: шаг 1 сохранил там
#    data-каталоги компонентов (нужны — сначала экспорт), а тот же каталог
#    может содержать дома ВТОРЫХ экземпляров (например LAN-стор глаз в
#    ~/.local/share/vesma/lan), принадлежащие другой установке, — сохраните их.
rm -ri ~/.vesma ~/.mnemos ~/.config/vesma ~/.local/state/vesma ~/.cache/vesma
ls ~/.local/share/vesma           # внутри есть данные оператора или чужой инстанс?
rm -ri ~/.local/share/vesma/venv ~/.local/share/vesma/venvs   # деревья этой установки
# сохранять нечего → добейте: rm -ri ~/.local/share/vesma

# 7. лаунчеры и completion-скрипты
rm -i ~/.local/bin/vesma ~/.local/bin/vesma-*
rm -i ~/.vesma/completion/vesma.* ~/.mnemos/completion/vesma.* ~/.config/fish/completions/vesma.fish
```

Шаги 1–3 — утилитой, потому что только она знает полный список своих артефактов;
ручное удаление каталогов — для хвостов после уже снесённой установки.

---

## Легаси-слой: как опознать старую установку

Признаки легаси-развёртывания (до сервис-трека):

| Признак | Где смотреть |
|---------|--------------|
| venv-каталоги с версиями в имени (`venv-5.x`, `venv-4.3`), созданные руками | домашний каталог, `~/venv*`, пути из старых юнитов |
| Юниты `vesma-*.service` / `vesma-*.timer` в systemd user | `ls ~/.config/systemd/user/` |
| sh-обёртки `vesma-*-unit.sh`, лаунчеры `vesma`, `vesma-train` | `ls ~/.local/bin/` |
| Конфиги с прежними именами в `~/.config` вне `vesma/` | `ls ~/.config/` |
| env-файл с токеном вне канонического места | путь `env_file` в старых манифестах/юнитах |
| Логи в трёх местах (journald + разрозненные файлы + data-каталог) | старые юниты, `~/.mnemos/logs/` |

Таблица миграции (канон — layout v1, §9): одна точка миграции — **install-флоу**
(`vesma service install`); ручной перенос юнитов и скриптов не предусмотрен.

| Легаси | Канон (layout v1) | Примечание |
|--------|-------------------|------------|
| легаси-конфиги с прежними именами в `~/.config` | `~/.config/vesma/vesma.yaml` (общий конфиг) + `~/.config/vesma/components.d/<name>.yaml` (по компоненту) | легаси-имя не сохраняется: содержимое разбирается по назначению |
| разрозненные файловые логи («логи в 3 местах») | journald (systemd) / `~/.local/state/vesma/logs/<name>/` (не-systemd) | одно место по режиму; старые файлы архивируются оператором и не продолжаются |
| легаси env-файл с токеном вне канонических путей | `~/.config/vesma/env/<name>.env` (права `0600`, fail-closed загрузка) | токен при переносе ротируется |
| данные прежнего развёртывания с тестовыми именами | `~/.local/share/vesma/<name>/` | переименование — отдельная волна движка |
| легаси venv-каталоги с версиями в имени | `~/.local/share/vesma/venvs/<name>/` | один venv на python-юнит; пересоздание из lock-файла, не перенос каталога |
| артефакты отставленного оркестратора | утилизируются (не мигрируют) | — |
| ad-hoc лаунчеры (nohup-скрипты, sh-обёртки) | утилизируются (не мигрируют) | запуск = супервайзер по манифестам |

Порядок миграции: 1) инвентарь — `vesma doctor service` (DR-01…DR-13 + список
легаси-путей) → 2) `vesma service install` создаёт манифесты / env / venvs,
данные переносятся с владельцем и правами → 3) зелёный конформанс компонента →
4) утилизация легаси-механизмов (disable + stop старых юнитов, сценарий А выше).

---

## Миграция с legacy ai-brain

Если у вас есть старая установка `ai-brain` (`~/.ai-brain/ai_brain.db` +
`~/brain-vault/`), Vesma импортирует её одной командой. Сначала dry-run:

```bash
vesma migrate from-ai-brain --dry-run
```

Прочитайте сводку, затем запускайте по-настоящему:

```bash
vesma migrate from-ai-brain
```

Мигратор переводит легаси-типы источников, исправляет контракт тегов
(`project:legacy`, `agent:unknown`, `vesma:legacy`), сохраняет статусы записей
и переносит колонки `content_ru` / `content_en` в `metadata` (без потери данных).
Для нестандартных расположений используйте `--source PATH` и `--vault PATH`.

---

## Конфигурация

Vesma читает `config.yaml` из текущего каталога или `~/.vesma/config.yaml`
(оверрайд: `VESMA_CONFIG`; легаси-локация 5.x — `~/.mnemos/config.yaml`).
Полная схема — в [config.example.yaml](../../../config.example.yaml). Самые полезные ручки:

| Параметр | По умолчанию | Назначение |
|----------|--------------|-----------|
| `vesma.data_dir` | `~/.vesma/data` | Хранилище SQLite + векторный индекс |
| `vesma.vault_path` | `~/.vesma/vault` | Зеркало Obsidian |
| `vesma.strict_tag_contract` | `true` | Принуждать контракт тегов (`false` — только для легаси-импортов) |
| `embedding.provider` | `nano` | `nano` (vesma-embed-v1, встроенная) / `onnx` / `ollama` / `sentence-transformers` |
| `search.hybrid_alpha` | `0.5` | Вес векторной ноги в RRF (0.0 = чистый FTS, 1.0 = чистый вектор) |
| `search.recency_half_life_days` | `30` | Свежесть в ранжировании: запись такого возраста сохраняет половину своего веса (`0` = старое поведение — на дату плевать) |
| `api.host` / `api.port` | `127.0.0.1` / `8787` | Значения по умолчанию для `vesma serve` |
| `llm.provider` / `llm.model` | `ollama` / `qwen2.5:3b` | Синтез конвейера и контекстный фильтр |

Любой из них переопределяется переменными окружения (`VESMA_*`, `__` — разделитель
вложенности). Легаси-написания — `VESMARO_*` (5.0–5.2) и `MNEMOS_*` (4.x) — с 6.0.0
не читаются:

```bash
VESMA_SEARCH__HYBRID_ALPHA=0.7 vesma search "deployment"
```

### Логирование

Vesma пишет логи в `~/.vesma/logs/vesma.log` по умолчанию (ротация, 10 МБ × 3 файла):

```yaml
logging:
  level: INFO                    # DEBUG | INFO | WARNING | ERROR
  log_file: ~/.vesma/logs/vesma.log
  max_file_size_mb: 10
  backup_count: 3
```

CLI: `vesma --verbose serve` для уровня DEBUG, `vesma serve --log-file /path/to/log`
для переопределения пути. Логи сервис-компонентов живут отдельно — см.
[Сервис](#сервис-vesma-service).

---

## Устранение неполадок

### Команда `vesma` не найдена

Если ставили обычным `pip` в venv — venv должен быть активирован. Предпочитайте
изолированную установку (`uv tool` / `pipx`) — она кладёт `vesma` в `PATH` в каждом
шелле (`~/.local/bin`; добавьте каталог в `PATH`, если ваш дистрибутив этого не
делает).

### `pip install vesma` падает с `externally-managed-environment`

Python дистрибутива защищён PEP 668: системный `pip install` отклоняется на
стоковых Debian / Ubuntu / Fedora. Не тянитесь к `--break-system-packages` —
ставьте изолированно: `uv tool install vesma` / `pipx install vesma` (оба держат
собственное окружение) или запускайте
[контейнер](../admin/runbooks/container-deployment.md). Alpine / musl — другая
стена: у `onnxruntime` нет musllinux-колёс, там контейнер — единственный путь.

### `vesma mcp-server` падает с ошибкой импорта `mcp`

Установка сломана либо поверх основного SDK лёг чужой `mcp` 1.x:
`pip install --force-reinstall vesma` (SDK — основная зависимость с 4.1.0 —
ADR-0023; после переустановки транспорт подтверждает `vesma doctor`).

### Клиентские глаголы `vesma service …` отвечают «control socket does not exist»

Супервайзер не запущен. Запустите `vesma service run` (передний план) или юнит
(`systemctl --user start vesma.service`), затем повторите. Диагностика установки —
`vesma doctor service`.

### Поиск возвращает только «raw» записи

Сразу после добавления это нормально: поиск по умолчанию включает и `raw`-записи —
свежая память видна немедленно, — а векторная нога покрывает только
`published`-записи, доведённые конвейером. Нужен только доведённый контент?
Запустите `vesma search --published-only`. Чтобы опубликовать сразу, задайте
`status: "published"` при создании через HTTP API — или дайте конвейеру
отработать (`vesma processor start` в CLI-развёртывании).

### `sqlite3.OperationalError: database is locked`

Другой процесс `vesma` (CLI, MCP или HTTP) держит блокировку записи. SQLite
использует WAL-режим, но писатель в каждый момент один. Закройте другой процесс
или дождитесь коммита его транзакции (таймаут по умолчанию — 5 с). Для
мульти-харнесных установок выдайте каждому харнесу свой data dir — см. замечание
«один владелец на хранилище» в [руководстве по интеграции](integration-guide.md).

### MCP-сервер работает, но инструменты не появляются в харнесе

1. Проверьте, что конфиг харнеса парсится (валидный JSONC / TOML, без висячих запятых).
2. Перезапустите харнес после правки конфига.
3. Не правьте конфиг руками — переразверните утилитой: `vesma integration setup`
   (идемпотентна, обновляет устаревшее), затем снова перезапустите харнес.
4. Проверьте провод напрямую: `printf '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05","capabilities":{},"clientInfo":{"name":"probe","version":"0.0.0"}}}\n' | vesma mcp-server` — JSON-RPC-ответ с `"serverInfo":{"name":"vesma"...}` означает, что серверная сторона в порядке.
5. Запустите `vesma doctor` — проверки MCP-транспорта и регистраций укажут на сломанное звено; `vesma doctor fix` чинит WARN-уровень.

---

## Куда идти дальше

| Если хотите… | Читайте |
|--------------|---------|
| Подключить конкретный харнес (VS Code, Claude Code, Cursor, OpenCode, Codex, Windsurf, pi, Hermes…) | [Подключите Vesma к любому харнесу](../../../integrations/mcp-presets.md) |
| Развернуть поведенческий пакет (инструкции / скиллы / промпты / wiring агентов) | [integration-guide.md](integration-guide.md) |
| Понять сервис-слой: манифесты, супервайзер, control-сокет | [обзор архитектуры](../architecture/overview.md) |
| Посмотреть все подкоманды CLI | [cli-reference.md](cli-reference.md) |
| Посмотреть все MCP-инструменты | [mcp-tools.md](mcp-tools.md) |
| Посмотреть все HTTP-эндпоинты | [http-api.md](http-api.md) |
| Поставить движок на индексацию код-графа этого репозитория для поиска кода — репозиторий индексируется сам (блок `auto_index` конфига: авторегистрация + автопереиндексация) | [project-graph.md](project-graph.md) |
| Прочитать схему тегов | [tag-contract.md](tag-contract.md) |
| Углубиться в граф проектов (поиск по символам, трассировка вызовов, авто-индексация) | [project-graph.md](project-graph.md) |
| Выполнить операционную задачу | [admin/runbooks/install.md](../admin/runbooks/install.md) |
| Пересмотреть границы безопасности | [security.md](../admin/security.md) |
| Узнать, почему принято то или иное решение | [project/adr/](../../project/adr/) |

---

_Последнее обновление: 2026-10-28 (релиз 6.6.0)_
