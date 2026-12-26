# Entity dedup + relationship extraction

## The problem we had

2499 entity rows, only 2159 distinct names → ~340 duplicates (groups of
15, 12 and 11 namesakes). 0 relationships. The graph layer existed but
nothing wrote to it.

Root cause: `entity_sync` upserts by `(source, sender_id)`. One person
talking via DM + 2 groups + 1 channel = 4 entities.

## Pieces

### Code layout (с 2026-11-12)

`graph/dedup.py` — фасад для чтения (`find_alias_collisions`, `get_entity_dossiers`, `_as_dict`, …).
Слияние — `merge_actions.apply_merge`. Модули:

| Модуль | Что внутри |
|---|---|
| `dedup_detect.py` | `normalize_name`, чистая группировка `group_alias_collisions` |
| `dedup_read.py` | read-модели ревью: `get_entity_dossiers` / `get_entity_dossier`, `get_entity_context`. Поле `recent_30d_messages` — `vera_shared.links.activity.authored_messages_count` за `RECENT_WINDOW` (30 дней): счёт по индексу связей (роль автора) условием `build_where`, то есть ровно то, что вернул бы `recent_events(author_ids=…, kind="message")`. Скрытые события, связи вне области (`scope_ok=false`), письма и звонки не считаются. До 13.12.2026 счёт шёл по сырому `metadata.sender_id` и из-за префикса `user:` в алиасе был 0 у всех |
| `dedup_store.py` | SQL чтения: `load_handle_candidates` (сущности Telegram из групп с общим @username), `load_dossier_entities`, `load_sender_samples`, `load_sender_chats`, `load_sender_projects`, `load_review_context` |
| `collision_groups.py` | общая часть поиска по email (`collisions.find_email_collisions`) и по @username (`find_alias_collisions`): `sql_normalized`, `complete_on_any_database`, `colliding_ids`, `chunked`, `collect_groups` |

### Поиск по email и @username без чтения всего графа (с 2026-12-26)

До 26.12.2026 каждое открытие «Вера» → «Дубли» читало в память всех людей, все алиасы, связи и
членства, а для @username — все сущности Telegram с атрибутами. Теперь поиск идёт в два шага:

1. База группирует ключи обычными `GROUP BY` и `HAVING count(*) >= min_group` (`colliding_ids`) и
   отдаёт только номера сущностей из групп. Ключ email — первый по id алиас gmail, а если его нет или
   он пуст — `attributes.email`; ключ ника — `attributes.username` у сущностей с алиасом Telegram.
   Нормализация в SQL (`sql_normalized`): `lower(trim(ключ, STRIPPED))`. `STRIPPED` — все 29 символов,
   которые снимает `str.strip()`, полноту сверяет с Python тест. Знак кельвина (`KELVIN`) заменяется на
   `k`: это единственный символ вне ASCII, который `str.lower()` переводит в ASCII.
2. Люди, алиасы, вес (связи и членства) читаются только для этих номеров, частями по `CHUNK` (500)
   номеров на запрос. Python считает точный ключ (`normalize_email`, `strip().lower()`) и группирует
   заново (`collect_groups`).

Группы, порядок групп (по размеру, при равенстве — по наименьшему id), кандидаты и вес прежние: это
проверяет `tests/unit/test_collision_parity.py`, где прежняя реализация сравнивается с новой. Одно
уточнение: прежние запросы шли без `ORDER BY`, и порядок равных групп и кандидатов выбирала база. Он
менялся и на Postgres, и на SQLite. Теперь он всегда по id, а в копию прежнего поиска для сверки добавлен
`ORDER BY id`.

Известное ограничение: `lower()` в SQLite и в Postgres с локалью `C` меняет регистр только латиницы,
поэтому из адресов или ников, которые отличаются регистром нелатинских букв, в группу могут попасть не
все. На боевой базе (`en_US.utf8`) `lower()` их сводит. Чтобы неполная тройка нигде не сошла за пару,
группу с ключом не из ASCII `auto_merge.find_pairs` и `merge_email_collision_pairs` не сливают
(`complete_on_any_database`): она только показывается в «Дублях».

Индекса для шага 1 нет: база всё ещё просматривает всех людей и алиасы gmail, но в память сервиса
уходят только группы. Если просмотр станет медленным, нужен индекс по выражению (миграция), отдельной
карточкой.

### Detection
Кандидатов дают общий @username (`find_alias_collisions`), точные совпадения
идентификаторов и догадки `merge_suggestions`. Группировка по одному имени без
вызовов удалена 26.12.2026: она собирала в основном разных тёзок.

### Поиск по имени — `repo.find_entity_by_name`
Им пользуются `entity_context` в MCP, `/v1/entity/context` в gateway и поиск в графе
`/console/api/vera/people/graph?q=`. Возвращает `NameMatch`. Порядок выбора постоянный:
точное имя, точный псевдоним (`entity_aliases.display_name`), целое слово имени, часть слова.
Регистр и пробелы по краям не важны, `%` и `_` ищутся как обычные символы. Берётся лучший
уровень. Если на нём одна сущность, она и возвращается, как раньше. Если несколько, никто не
выбирается: `NameMatch.candidates` содержит до `CANDIDATES_LIMIT` (10) пар «номер, имя» по
возрастанию номера, `truncated` показывает, что подошли ещё. Тогда MCP отвечает
`{"ambiguous": true, "candidates": […], "candidates_truncated": …, "hint": …}`, gateway
отвечает 409 с тем же списком в `detail`, граф Пульта отдаёт срез без фокуса и с теми же полями.
Уточнять надо по номеру: `entity_id` или `focus`.
Слитые сущности слияние удаляет, поэтому в поиск они не попадают. Имена из `merged_from`
победителя не ищутся. Признака «скрыта» у сущностей нет.
На Postgres отбор идёт в SQL (`lower` и экранированный `LIKE`). У SQLite `lower` понимает
только ASCII, поэтому на ней, в тестах, уровни считаются в Python по всем строкам.
До 26.12.2026 здесь был `ILIKE '%имя%' LIMIT 1` без сортировки, и из двух тёзок
возвращался случайный.

### Merge — `vera_shared.graph.merge_actions.apply_merge`
Единственный путь слияния для пульта, агентов, скрипта и автомата. В одной транзакции: защита
(`merge_guard`: владелец и узлы личности), перенос всех строк (`graph/merge.py`) и запись отчёта в
`mcp_audit`. Откат — `undo` по номеру записи: сущность возвращается с прежним id, вместе с ней алиасы,
связи, прозвища, карта голосов и связи с событиями. Поля, которые поправили после слияния, откат не
трогает. Пока в ту же карточку позже влита другая, откат отказывает: сначала отменяется позднее слияние.
Старое слияние из `graph/dedup.py`, которое
удаляло строку сущности без журнала и теряло прозвища, голоса и связи с событиями, убрано 25.12.2026.

**Ссылки вне графа** (`merge_outside.move_outside_refs`, `return_outside_refs`). Любое слияние переносит на
победителя `inbox_items.counterparty_entity_id`, `fin_parties.entity_id` (только номер карточки, суммы и имена
не меняются), автора фактов (`knowledge_facts.author`) и сами факты: у них вместе с карточкой пересчитывается
`fact_id` и ссылки на него в `derived_from`. Предпросмотр показывает, сколько строк переедет.
Откат возвращает всё обратно. Если у обеих карточек есть один и тот же факт из одного события, слияние
отказывает (`MergeError`); отмена отказывает, если прежний факт записан заново.
Слияние, отмену и запись фактов разводит замок `knowledge.facts_lock` (`lock_fact_moves`, `lock_fact_writes`),
берётся первым.
Индексов по этим колонкам нет: на 25.12.2026 строк в фактах и контрагентах 0, во входящих около 11 тысяч.
Таблиц, которых в базе ещё нет, шаг не касается (`outside_refs.existing_tables`).

Цепочка «B в A, затем A в D» отменяется с конца: отмена первого слияния называет номер второго.

**Производные данные пары.**
- `pair_stats` слияние удаляет каскадом, откат не возвращает: таблица пересобирается целиком из событий,
  алиасов и членств (`pair_stats_loop`, по умолчанию раз в 6 часов; сразу — `scripts/refresh_pair_stats.py`).
- `pair_role_inferences` и `pair_role_runs` сами не вернутся: вывод ролей по умолчанию выключен и платный.
  Поэтому `merge_pair_roles.drop_pair_roles` кладёт их в отчёт, а откат вставляет обратно. Цитаты и пояснения
  в журнал не пишутся (он открыт роли `vera_ro`): после отката они пусты до следующего прогона пары.

### Слияние без владельца — `vera_shared.graph.auto_merge`
`find_pairs` берёт только пары с доказательством:
- один рабочий email (не бесплатная почта) и одинаковый `name_key`;
- один @username и общий числовой номер Telegram (алиасы и `attributes.tg_id`). Без общего номера ник мог
  перейти к другому человеку или каналу. Ник сравнивается только между сущностями Telegram;
- заглушка `tg_user_<id>` и переезд группы в супергруппу с доказательством (`dupe_detect`, случаи 3 и 4).

Группы из трёх и более, группы с адресом или ником не из ASCII, решённые пары и пары, чьё слияние отменили (`merge_actions.settled_pairs`),
не трогаются. Владелец и узлы личности остаются за `merge_guard`. Пара пропускается (`referenced` в отчёте),
если на удаляемую карточку ссылаются вне графа (`outside_refs.referenced_outside`): `knowledge_facts.entity_id` и `author`,
`fin_parties.entity_id`, `inbox_items.counterparty_entity_id`: такую пару решает агент или человек.

`run()` по умолчанию только считает и отдаёт числа без имён. `run(apply=True)` сливает за проход не
больше `MAX_PER_PASS` (20) пар. Расписания нет, запуск ручной:

```
docker compose run --rm --no-deps brain-triage python -m vera_shared.graph.auto_merge
docker compose run --rm --no-deps brain-triage python -m vera_shared.graph.auto_merge --apply
```

`--apply` запускать только после проверки отчёта claude-duet.

Догадки по имени (`merge_suggestions`: `twin_suggest`, судья `identity`) проход с `--apply` отдаёт агенту:
`guess_handover.hand_over` заводит личную карточку Офиса с номерами пар, `waiting_guesses` — ещё не
отданные. Отданное не показывается в очереди владельца. Отданные номера хранят строки
`mcp_audit` с `tool='merge_guesses'` (`handed_ids`), поэтому предложение, вернувшееся после отмены
слияния, не теряется. В старых записях списка нет: отданным считается всё до `target_id`.

Сбой базы на одной паре проход не останавливает: пара попадает в `failed` (номера и вид ошибки), сбой
передачи догадок — в `guess_error`.

### Owner UI — «Вера» → «Дубли»
С 2026-10-05 это очередь проверки: одна пара за раз, три кнопки («Это один человек», «Разные люди»,
«Пропустить»), только ещё не отданные в Офис предложения и точные совпадения идентификаторов (`load_queue`), без дампа групп по имени.
Подробности — `api.md`, «Объединение людей».

Name-only merges stay manual: auto-merge would be reckless given name collisions
("Олег" the brother vs "Олег" the colleague).

### Relationship extraction — `vera_shared.graph.rel_extract.extract_and_store`
Called from brain-triage after successful triage, only for events with
`importance >= 60` that pass the data gate `rel_policy.rel_extract_skip_reason`
(see `brain.md`, rel-extract admission threshold). Asks LLM (capability='structured', max 300 tokens) to
extract 0-3 tuples (subject, predicate, object, fact, confidence).

Predicates: `boss_of`, `reports_to`, `coworker_of`, `co_founder_of`,
`works_at`, `client_of`, `vendor_of`, `spouse_of`, `parent_of`,
`child_of`, `friend_of`, `lives_in`.

Resolution: `repo.resolve_entity_exact(name)` — `entities.name` exact
(case-insensitive), then `entity_aliases.display_name`. Unknown name →
skip (no auto-create). This is the *exact* resolver; `find_entity_by_name`
is the separate ranked one used by the MCP entity lookup (раздел «Поиск по имени»).

Dedup: the `(subject, predicate, object)` soft-upsert is
`repo.upsert_relationship` — the single source of truth (rel_extract used
to inline a nearly identical raw-SQL copy that, unlike repo, never
back-filled a missing `fact`; that duplication was removed). Existing →
bump `last_seen_at` + `confidence = max(old, new)` (+ fill `fact` if it
was empty), returns False. Else INSERT with `derived_from_event_id` for
audit/rollback, returns True (so `extract_and_store` counts real inserts).

Background — spawned as a tracked `asyncio.create_task` held in a module
set (so the GC can't drop it mid-run), never blocks triage; runs *after*
the triage transaction commits.

### Validation before write — `vera_shared.graph.rel_validate` (2026-09-13)

Until 2026-09-03 structured calls were served mostly by mistral-small, and
it wrote a lot of junk that breaks on endpoint types: «Olga Smyachko /
Sintegrum works_at Olga Smyachko», «Ольга Смячко (JIRA) reports_to Vadim
Rumyantsev», «Link works_at OpenRouter, Inc», «OpenRouter Team works_at
OpenRouter». Entity types that actually exist in `entities` (prod
2026-09-13): person 11519, organization 218, supergroup 56, bot 50, group
44, channel 27 — there is no «place» type.

`relationship_reject_reason(subject_name, subject_type, predicate,
object_name, object_type, confidence)` is a pure function, checked on the
*graph entities* (name + type), not on the model's strings — «Я» resolves
to the author, and only an entity has a type. Reasons:

- `low_confidence` — below `MIN_CONFIDENCE` 0.5;
- `not_referential` — `is_referential_name` (pronouns, one-letter scraps);
- `self_loop` — same id, or `same_person_name` after `normalized_name`
  («X / Org» -> X, «X (JIRA)» -> X) plus the translit/diminutive fold of
  `identity.canonical_name_parts`;
- `type_mismatch` — a chat (`bot`/`group`/`supergroup`/`channel`) on either
  end; `boss_of`/`reports_to`/`coworker_of`/`spouse_of`/`parent_of`/
  `child_of`/`friend_of` need person-person; `works_at`/`co_founder_of` need
  person -> organization; `client_of`/`vendor_of` person-or-organization on
  both ends; `lives_in` needs a person subject and a non-person object;
- `service_account` — `is_service_name`: «(JIRA)»-style tool tag or a
  service word (team, jira, noreply, support, `_bot`...) in either name.

Known limit: a structurally valid but semantically invented edge («Дима
friend_of Инна | спасибо, Инна») still passes — types can't catch it;
the data gate upstream is what reduces those.

### Quarantine of old junk — `scripts/quarantine_junk_rels.py`

Runs every current relationship through the same
`relationship_reject_reason` and marks failures `is_current = false` —
reversible, no DELETE. DB access lives in `graph/repo_relationships.py`
(`list_current_relationships_page`, `set_relationships_current`). The
script's `audit()` is read-only; `mark()` writes only after the report file
is saved; `report_ids()` with `--restore <report>` puts them back.

`is_current` semantics for relationships: it was always written as true
and only `list_relationships` (gateway entity card) filtered on it. Since
2026-09-13 `graph_snapshot` (neighbours, degrees, edges) and the avatar
queue degree (`avatars.list_entities_needing_avatar`) filter it too, so a
quarantined edge disappears from the card, the /graph page and degree
counts. `upsert_relationship` does not revive it (it only touches
`last_seen_at`), and the validator stops the same edge from being written
again. Merge (`merge_actions.apply_merge`) moves such rows like any other.

Dry-run on prod 2026-09-13 (read-only): 4406 current -> **2115 to mark**,
2291 stay. By reason: type_mismatch 1987, service_account 67, self_loop 56,
low_confidence 5. By predicate: works_at 1772, client_of 68, coworker_of 62,
lives_in 53, vendor_of 50, co_founder_of 47, reports_to 22, boss_of 15,
friend_of 15, spouse_of 8, parent_of 2, child_of 1. The bulk is «X works_at
<chat X is a member of>» (IT outsource 394, Українці у Вʼєтнамі 295) —
membership is already recorded in `memberships`.

```
docker compose run --rm --no-deps -v /var/www/vera3/scripts:/scripts \
  brain-triage python /scripts/quarantine_junk_rels.py --dry-run
... python /scripts/quarantine_junk_rels.py --report /scripts/junk_rels.json
... python /scripts/quarantine_junk_rels.py --restore /scripts/junk_rels.json
```

## Status: shipped 2026-06-28

## Bugfix 2026-06-28: real memberships schema

The first deploy used wrong column names (`member_entity_id`/`group_entity_id`).
Actual schema is `child_entity_id`/`parent_entity_id`. UNIQUE constraint is
`(parent_entity_id, child_entity_id, source)` — conflict-check fixed
accordingly.

## Honest note on auto-merge

Each same-name duplicate group is N distinct Telegram user_ids, so
auto-merge by name alone is wrong. UNIQUE(source,sender_id) on aliases
already prevents the trivial case (same TG-id → same entity row).

Real auto-merge needs: phone overlap, @username overlap, OR embedding
similarity of message corpora > 0.85. None of those signals are present
in today's data — every alias is a unique TG-id. Manual review remains
the right path.
