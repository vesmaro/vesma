# Нога B — дифф находок аудита 14.12 (VESMA-R7)

Исполнитель: L3-субагент-аналитик (read-only) под L1 sess_3c4672b3 · Дерево main @ d38611c (с учётом PR #548)
Приёмка L1: ПРИНЯТ С ПОПРАВКОЙ — 3/3 спот-чека сошлись (mcp_namespace.py:287; ccr.py:71; хук в config.json); утверждение «фикс heal не на hub main» ОПРОВЕРГНУТО по REST: hub origin/main = edd11ff (PR #33 merged), источник ошибки — протухший локальный клон /var/home/abyss/LABs/MCP/agent-plugins (его main = 048ddb0, его же origin/main-реф = edd11ff). Дефекта нет; гигиена: git fetch клона.

## Судьба рекомендаций R1–R13 (рекомендации аудита — §7 базы, не путать с план-ID VESMA-R*)

| R | Вердикт | Доказательство |
|---|---|---|
| R1 граф-доступ + гейт «0 файлов» | fixed | codegraph/acl_grant.py; CLI `vesma graph grant/revoke` (graph_cmd.py:223–269); DR-27 в doctor_checks.py:2876,3010–3032; W1-предупреждение с grant_hint (service.py:992–1014); корень репо на хосте 750+ACL (был drwx------) |
| R2 имена агентов | fixed (а+б+в) | hint-gating mcp_server.py:2598–2605,2766–2790 (пин TestHintGating); канон AGENTS.md:46–50; lax-подстановка mcp_namespace.py:287–310 на save_context (:3601) и assemble (:4264), «archcom 149def1f» |
| R3 контракт тегов/маркер | partial | маркер: CCR_MARKER_TOOL=vesma_retrieve (ccr.py:22,50,71), legacy принимается (:65) — FIXED; пара «доска+задача»: двойной task: по-прежнему fatal (models.py:738), легальна пара board:*+task:* (manager.py:4822) — OPEN как заявлено; legacy-токен из коммента doctor вычищен (c430db3) |
| R4 автосборка перед моделью | fixed (харнес) | хук ~/.zcode/hooks/vesma-assemble.py (UserPromptSubmit → REST /context/assemble, ArchCom 15.12, карта 831ae602); регистрация config.json → hooks.events.UserPromptSubmit (timeoutMs 300); лог: 561+ строк, 454–457 ok, свежие 20–21.12; хвост: 29 Timeout (сокет 0,25 с < 300 мс), 44 URLError (инцидент 17.12), 33 no-session |
| R5 память субагентам | fixed | 52 профиля gcw-*.md: 25 с полной пятёркой памяти (recall/search/save/add/assemble), 15 граф-only, **0 без vesma** (база: 0 из 51 с тулзами); у ключевых ролей «когда»-строка в теле (gcw-tech-lead.md:33); GCW-сторона: W4 a35eb1be (гранты 15 ролей) |
| R6 мост компакции | partial | PoC-пробник ~/.local/share/vesma/zcode-hooks/vesma-sessionstart-compact.py (SessionStart source=compact, карта 657b3bd0; «ACTIVATED BY EVIDENCE», выбор 2a/2b НЕ сделан); в config.json НЕ зарегистрирован; ledger /dev/shm/vesma-compaction отсутствует; инструкции честны (G3, append-over-rewrite, скилл compaction-resilience) |
| R7 цепочка сжатия | partial | разворот починен (R3-маркер); PostToolUse CCR-хук работает; триггер «большой вывод → сжать» НЕ в always-on слое (только глубокий канон vesma-memory-ops:414–423 + скилл); учёт разворотов не найден |
| R8 качество сборки | partial | file-параметр с applyTo-пиннингом (assemble.py:295,314); governance-lanes E1 (assemble.py:134–142); whole-block budget fill; sticky-лимита/дедупа нет; query_source 100% derived |
| R9 свежесть графа | partial | staleness_check (incremental.py:140–163); watch — реальный poll-механизм («stub is gone», config.example.yaml:187–189 armed by default); порога «7 дней» нет; включён ли watch на проде — не установлено |
| R10 гигиена чекпойнтов | partial | дубли: save_checkpoint возвращает duplicate=true (mcp_server.py:3631,3662) — дедуп сильнее запрошенного; «лёгкий инкрементальный формат» — не найдено |
| R11 пакетный режим | partial + остаток | сервер исполняет operations (codemode_bridge.py:1048–1130, тот же enforcement); НО MCP-схема требует code (mcp_server.py:2344) — operations-режим недостижим через MCP; подтверждено живым отказом 21.12; борд 76ec02b3 |
| R12 деплой инструкций + доки | fixed | targets.yaml:110–117 (путь instructions, коммент называет D-6 класс аудита); на машине vesma-memory-ops.instructions.md 713 строк + vesma-codegraph (169) + vesma-canon-records (144), штамп v6.23.5; схемы 5 json + manifest; доки 3 тулз обновлены |
| R13 телеметрия | partial | assemble_metrics(project, agent) (schema.py:731, sink.py:412) — FIXED; след прочтения: только assembly-уровень (block_ids_touched_json, schema.py:172–178), поискового следа нет; codemode-таблицы наполнились (8945/737/745); awareness_events пусты |

Свод: fixed 5 (R1, R2, R4, R5, R12); partial 8 (R3, R6, R7, R8, R9, R10, R11, R13); regressed 0.

## Вердикты по 4 «мёртвым» подсистемам базы

- **Сборка контекста — ЛУЧШЕ**: lax на чтении и записи, hint-gating, хук UserPromptSubmit жив (~83/день). Остатки: таймауты 0,25<0,3 с, no-session, sticky/derived (R8).
- **Сжатие/компакция — сжатие ЛУЧШЕ, мост ТАК ЖЕ**: маркер живой; мост остался PoC-пробником без wiring — единственная подсистема, концептуально на месте.
- **Граф кода — ЛУЧШЕ (разблокирован)**: ACL-грант + DR-27 + W1-гейт убили «молчаливый успех»; корень 750+ACL; watch реален. Не подтверждено: прод-включение watch, переиндексация стухших (→ нога A: 8 из 10 стухли).
- **Память субагентов — ЛУЧШЕ**: 25/52 с полной пятёркой, 0 пустых (было 26 из 51 пустых). Противоречие-заметка: tool-profiles.yaml:48–52 несёт только графовые синглы, память приходит из W4-фрагмента; деплой-штампы ссылаются на несуществующий worktree wt/engine-stale-fix (косметика project:gcw).

## Карта «правки после 14.12 → направления»

6.23.3 (ретайр двойной поверхности + prune) → R12/версионный дрейф; 6.23.4 (HIM reader + матрица v2 80 поверхностей + doctor-honesty + A1-валидатор) → R13-смежное/R12; 6.23.5 (healer mv + doctor heal + copilot-ретайр + F2) → R12/эксплуатация; #544/#546 → R12 док-правда; хаб PR #33 edd11ff (plugin-sync heal + argparse-фикс a2afbcd) → R11/R12-стык, ре-вендор ждёт поезда; канон трёхуровневой модели + installer-claims (GCW 0416f706) → R5-смежное; хуки zcode (автосборка 15.12, SessionStart-пробник 17.12) → R4 fixed / R6 пробник — главный рычаг «денег» аудита.
