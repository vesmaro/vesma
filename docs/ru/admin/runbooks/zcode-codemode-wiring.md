# Рантбук: подключение харнеса zcode к CodeMode

**🌐 Language / Язык:** [English](../../../en/admin/runbooks/zcode-codemode-wiring.md) · Русский

Архитектура: [ADR-0053](../../../project/adr/0053-codemode-trust-boundary-output-interception.md)
(направление B, волна B1/B2) · Токен-канал: [ADR-0052](../../../project/adr/0052-seamless-harness-mcp-token-injector.md) ·
Серверная сторона: `POST /signals/turn-usage` (`src/vesma/api/main.py`), `POST /hooks/post_tool_call`
(`src/vesma/hooks.py`) · Ассеты: `contrib/zcode-hooks/`

## Что это

Два hook-скрипта на чистом stdlib, соединяющие харнес zcode с CodeMode-плоскостью
vesma. Это РЕПО-АССЕТЫ: волна кладёт их в `contrib/zcode-hooks/`; в прод-конфиг
харнеса волна ничего не вносит — сниппет ниже применяет владелец (предварительно
скопировав скрипты на стабильный путь).

| Скрипт | Событие zcode | Вызов | Эффект |
|---|---|---|---|
| `vesma-turn-usage-sender.py` | `Stop` | `POST /signals/turn-usage` | Money-строки per-turn + shadow-coverage (плоскость B2: в проде начинает кормиться `codemode-shadow-v1`) |
| `vesma-posttooluse-ccr.py` | `PostToolUse` | `POST /hooks/post_tool_call` | Секрет-скан + CCR-сжатие сырого вывода тулзы; `compressed_text` с маркером возвращается в контекст как `additionalContext` (плоскость B1) — но только когда сжатие реально укорачивает вывод (no-gain guard B1.5) |

Оба скрипта **fail-open по контракту** (контролы §B ADR-0053): любая ошибка —
пустой payload, нечитаемый роллаут, мёртвое ядро, таймаут — тихий выход 0
(обвязка печатает пустой успешный ответ хука). Ход агента телеметрией не
роняется. Пропуски остаются ГРОМКИМИ на сервере: типизированные skip-события и
сверка полноты канала (n↔m) живут в ядре, не в хуках.

## Контракт (на чём стоят скрипты)

- **Форма батча** — `TurnUsageSignalIn` (`src/vesma/api/main.py`):
  `harness_id` (`"zcode"`), `session`, опциональные `project`/`agent`,
  `turns` 1..500; каждый turn: `turn_id` (≤128), `ts` (эпоха, СЕКУНДЫ),
  `model`, `status` (`completed`), просуммированные `input`/`cached_read`/
  `cached_write`/`output`, `reasoning=0`, `requests` (число model-запросов
  в ходе). Сендер группирует запросы роллаута сессии по `turnId`.
- **Дедуп money-плоскости серверный** — уникальный индекс
  `(harness_id, session, turn_id)` поглощает повторы: тело 202 —
  `{"accepted": N, "deduped": M}`. **Дедуп coverage НЕ серверный** —
  `record_codemode_coverage` это слепой INSERT: повтор сигнала дублировал бы
  coverage-строки. Поэтому сендер ведёт ЛОКАЛЬНЫЙ LEDGER отправленных turn id
  (tmpfs: `$XDG_RUNTIME_DIR/vesma-turn-usage/`, фолбэк `/dev/shm/`) и шлёт
  только отсутствующие в нём ходы. Потеря ledger переживаема (money-плоскость
  дедупит); цена — одна дубль-строка coverage.
- **CCR-конверт** — обвязка берёт `compressed_text` из ответа хука и печатает
  один HookJSONOutput: `{"hookSpecificOutput": {"hookEventName":
  "PostToolUse", "additionalContext": <compressed_text>}}`. Вердикт спайка B0:
  вывод хука APPEND-ONLY (нативная подмена вывода — предмет более позднего
  дизайна волны B1); >10K символов харнес сам уводит в artifact-store.
- **Дедлайн** — обвязка держит собственный дедлайн 10 с (перекрывается env);
  таймаут = ПУСТОЙ успешный ответ, никогда не зависший ход.

## No-gain guard (B1.5)

Сжатие, не ЗАСЛУТИВШЕЕ свою дорожку в контексте, подавляется вместо
добавления почти дословного дубля: append-only-дорожка `additionalContext`
заставляет окно модели платить ДВАЖДЫ (сырой вывод + копия), что замерено
как токен-отрицательное на реальных выводах инструментов (≈0% сжатия на
MCP JSON / чтениях файлов / выводе bash). Две серверные ноги, обе —
типизированный `skip_reason: 'no_gain'`: `hooks.min_output_chars`
(по умолчанию 2 048 символов — ниже пола сжатие даже не запускается) и
`hooks.min_reduction_pct` (по умолчанию 10.0% — compress выполнился и его
строка кэша легла, но `compressed_text` ниже порога придерживается).

Обвязка добавляет клиентский defense-in-depth: она перепроверяет ТЕ ЖЕ два
условия по байтам, которые сама отправила —
`VESMA_POSTTOOLUSE_MIN_OUTPUT_CHARS` (по умолчанию 2 048, выровнено с
серверным полом) и `VESMA_POSTTOOLUSE_MAX_COMPRESSED_RATIO` (по умолчанию
0.8: конверт печатается, только когда сжатое тело составляет не более 80%
длины сырого вывода, т.е. ≥20% короче) — иначе не печатает ничего.
Подавленный конверт считается ЛОКАЛЬНО в reasons-карте окна под slug'ом
`no_gain` (попытка всё равно считает в n; транспортного отказа не было).
Обе env-ручки — полы, а не выключатели: неположительное значение откатывает
к дефолту — guard из окружения отключить нельзя.

**Скью версий — обновляйте парой.** Локальные пропуски обвязки едут в
reasons-карте `POST /signals/tool-calls`, чей домен slug'ов ЗАКРЫТ на
стороне ядра; `no_gain` появился там только в B1.5. НОВАЯ обвязка против
СТАРОГО ядра получает отказ 422 на свои signal-чанки (fail-closed — вся
строка целиком, а не только неизвестный slug), и окно никогда не
закрывается: обновляйте обвязку и ядро ПАРОЙ.

## Auth-канал

- Дефолтный локальный деплой (`api.auth_enabled=false`, loopback): REST-эндпоинты
  без креденшелов; заголовок `Authorization`, если послан, игнорируется.
- Оба скрипта несут `Authorization: Bearer <токен>` из канонического
  ADR-0052-файла (`~/.secrets/vesma_zcode_agent_token`, 0600), если файл
  существует. Токен никогда не логируется, не выводится и не сохраняется
  скриптами.
- Честная оговорка: агент-токен — креденшел плоскости `/mcp`. При
  `api.auth_enabled=true` (multi-principal) REST-плоскость впускает API-токены
  `mnk_` (direct-bearer путь ADR-0014) — при такой постуре направьте
  `VESMA_AGENT_TOKEN_FILE` на файл с `mnk_`-токеном.

## Активация

```sh
# 0. Ядро живо: vesma serve (REST 127.0.0.1:8787), vitals.enabled=true,
#    codemode.enabled=true (прод-дефолт — shadow-гейт).
# 1. Скопируйте ассеты ИЗ чекаута на стабильный путь
#    (ворктри-пути репо переезжают при каждом обновлении; чекаут-пути в конфиг не шить):
install -m 755 contrib/zcode-hooks/vesma-turn-usage-sender.py \
  contrib/zcode-hooks/vesma-posttooluse-ccr.py ~/.local/share/vesma/zcode-hooks/
# 2. Влейте hooks-фрагмент в ~/.zcode/cli/config.json (ниже).
# 3. ЗАПУСТИТЕ НОВУЮ zcode-СЕССИЮ — конфиг читается на старте сессии;
#    живая сессия хуки не подхватывает (hot-reload на ключ hooks не действует).
```

Фрагмент (влить в существующий ключ `hooks`; `events.PostToolUse` — СПИСОК:
добавьте элемент рядом с существующими, не заменяя их):

```json
{
  "hooks": {
    "enabled": true,
    "events": {
      "Stop": [
        {
          "hooks": [
            {
              "type": "command",
              "command": "/home/USER/.local/share/vesma/zcode-hooks/vesma-turn-usage-sender.py",
              "timeout": 15
            }
          ]
        }
      ],
      "PostToolUse": [
        {
          "matcher": "*",
          "hooks": [
            {
              "type": "command",
              "command": "/home/USER/.local/share/vesma/zcode-hooks/vesma-posttooluse-ccr.py",
              "timeout": 12
            }
          ]
        }
      ]
    }
  }
}
```

Подставьте реальный домашний путь в оба `command`. `timeout` — бюджет
раннера харнеса: держите его ВЫШЕ собственного дедлайна каждого скрипта
(10 с у обвязки; 5 с HTTP у сендера), чтобы fail-open-ответ скрипта всегда
побеждал в этой гонке.

## Проба компакции (карточка 657b3bd0 PoC — по выбору оператора)

`vesma-sessionstart-compact.py` — доказательный шаг моста компакции:
в поверхности хуков zcode события компакции нет, но SessionStart-хуки
запускаются с `source="compact"` ПОСЛЕ компакции. Проба добавляет ОДНУ
JSONL-строку на срабатывание в
`$XDG_RUNTIME_DIR/vesma-compaction/probe.jsonl`
(`VESMA_COMPACTION_PROBE_LEDGER_DIR` переопределяет): имена КЛЮЧЕЙ
полезной нагрузки, безопасные id (source/session/cwd) и метаданные
файла транскрипта (существует/размер/mtime) — никогда значения
полезной нагрузки, никогда контент, ничего никуда не отправляется.
После одной реальной компакции леджер отвечает, возможен ли мост в
собственном репо (восстановленное окно уходит в `POST /context/rewrite`
— REST-близнец ADR-0018) или нужен PreCompact-хук в самом харнесе
(кросс-проект — слово владельца).

Активация (по выбору, тот же ручной фрагмент):

```json
"SessionStart": [{ "matcher": "compact", "hooks": [{ "type": "command",
  "command": "python3 -I <stable-path>/vesma-sessionstart-compact.py", "timeout": 5 }] }]
```

Проверка: после реальной компакции в леджере строка с
`"event": "sessionstart-compact"`; объект transcript отвечает,
достижим ли до-компакционный контент. Fail-open: скрипт на любом
сбое выходит 0 и никогда не блокирует старт сессии.

## Сверка канала

```sh
# 1. Ядро живо (на дефолтном loopback-бинде без auth):
curl -s http://127.0.0.1:8787/health
# 2. После одного живого хода в подключённой сессии — money-строки легли:
#    строки turn_usage с harness_id='zcode' (sidecar metrics.sqlite)
#    и строки codemode_coverage с теми же turn_id (плоскость B2 накормлена).
# 3. Обвязка: после крупных выводов тулзов в контексте виден текст
#    маркера [compressed: hash, N→M]; оригиналы — в CCR-сторе.
# 4. Пропуски сендера видны (опционально): задайте VESMA_TURN_USAGE_LOG —
#    отказы пишут туда безликие однострочники (без содержимого).
# 5. Сверка полноты канала (B1.3): после ≥20 вызовов обвязки или ≥600 с
#    сессии в sidecar ложится signal-строка codemode_channel; джоб ядра
#    (раз в codemode.channel_reconcile_interval_sec, дефолт 900 с) пишет
#    verdict-строку — смотрите свежую kind='reconcile': verdict 'ok'
#    означает n≈m; 'drift' — клиент насчитал больше входов в канал, чем
#    ядро обработало (WARNING в логе ядра; kill-switch РУЧНОЙ — хуки
#    джоб не останавливает).
```

## Откат

1. Уберите элементы `Stop` и `PostToolUse` из hooks-фрагмента (соседние
   существующие элементы сохраните) и запустите новую сессию.
2. Больше ничего не persists: ledger — runtime-состояние в tmpfs, удаляется
   или просто исчезает при ребуте; другого состояния у скриптов нет.

## Env-ручки (оба скрипта)

| Переменная | Дефолт | Смысл |
|---|---|---|
| `VESMA_API_URL` | `http://127.0.0.1:8787` | База REST ядра |
| `VESMA_AGENT_TOKEN_FILE` | `~/.secrets/vesma_zcode_agent_token` | Источник Bearer (паттерн ADR-0052) |
| `VESMA_ZCODE_ROLLOUT_DIR` | `~/.zcode/cli/rollout` | Корень model-I/O JSONL (сендер) |
| `VESMA_TURN_USAGE_LEDGER_DIR` | `$XDG_RUNTIME_DIR/vesma-turn-usage`, фолбэк `/dev/shm/...` | Дедуп-ledger сендера |
| `VESMA_TURN_USAGE_LOG` | не задан = без файла лога | Только отказы, без содержимого (кап 200 строк) |
| `VESMA_TURN_USAGE_HTTP_TIMEOUT_S` | `5` | HTTP-таймаут сендера |
| `VESMA_POSTTOOLUSE_TIMEOUT_S` | `10` | Дедлайн обвязки на весь хук |
| `VESMA_POSTTOOLUSE_MIN_OUTPUT_CHARS` | `2048` | Пол no-gain guard'а (B1.5): сырой вывод меньше этого конверт не получает; выровнено с серверным `hooks.min_output_chars`; неположительное значение → дефолт (отключить нельзя) |
| `VESMA_POSTTOOLUSE_MAX_COMPRESSED_RATIO` | `0.8` | Соотношение no-gain guard'а (B1.5): конверт печатается, только когда сжатое тело ≤ этой доли длины сырого вывода (≥20% короче); неположительное значение → дефолт (отключить нельзя — defense-in-depth) |
| `VESMA_CODEMODE_CHANNEL_LEDGER_DIR` | та же папка, что ledger сендера (`$XDG_RUNTIME_DIR/vesma-turn-usage`, фолбэк `/dev/shm/...`) | ledger счётчиков n обвязки (B1.3), файл `channel-<session>.json` |
| `VESMA_CODEMODE_SIGNAL_EVERY_CALLS` | `20` | слать chunk счётчиков после N вызовов обвязки |
| `VESMA_CODEMODE_SIGNAL_EVERY_SEC` | `600` | …или когда окну столько секунд |
| `VESMA_CODEMODE_CHANNEL_LOG` | не задан = без файла лога | отказы channel-сигнала обвязки, без содержимого (кап 200 строк) |

## Траблшутинг

- **Coverage-строк нет после живого хода** — проверьте shadow-гейт
  (`codemode.enabled`, прод-дефолт включён) и metrics-плоскость
  (`vitals.enabled`; выключенная плоскость отвечает сендеру 503, тот
  молча fail-open-ит), затем ledger сендера: turn id уже в ledger — повторной
  посылки не будет (удалите файл ledger для форс-реплея; money-плоскость
  дедупит, а coverage-INSERT задублируется — делайте это осознанно).
- **422 (окно считает `http_4xx`)** — на актуальном ядре это НЕ over-cap-путь:
  по ADR-0053 over-cap пропускает компрессию, НЕ скан (серверный
  `skip_reason: over_cap`, без ошибки). 422 на `POST /signals/tool-calls`
  чаще всего означает нарушенную пару B1.5 — новая обвязка со slug'ом
  `no_gain` против старого ядра, чей закрытый домен slug'ов его не знает;
  обновляйте обвязку и ядро ПАРОЙ (см. секцию no-gain guard'а).
- **429** — сработал per-harness rate-кап (120 сигналов/мин); честный
  Stop-каденс ниже его на порядки.
- **Хуки не стреляют** — ключ hooks читается на старте сессии: запустите
  НОВУЮ сессию; проверьте, что фрагмент влит в `hooks.events` (там списки;
  замена существующего элемента теряет соседний хук).
- **Сессии субагентов** — Stop-события с сессионными id субагентов
  обрабатываются так же (роллауты существуют per session); отсутствие файла
  роллаута — тихий no-op.
