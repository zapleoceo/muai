# Предварительный ответ Веры и проверка исполнителем

Решение владельца 06.12.2026: «пусть предварительно Вера сама отвечает, а Dot
потом проверяет и, если нужно, дополняет». Повод — живой замер задачи
`help-vc-6ff9ae702f3ab463` («Срочно: 17 в квадрате сколько»): ack dispatch от dot
пришёл через ~100 с, ответ — ещё через ~86 с, владелец ждал 3 мин 24 с.

## Путь

```
подтверждённый владелец ─▶ voice_worker.open_and_notify
   1. bot_telegram.preliminary.reserve_preliminary  (одно сообщение, цель ≤10 с)
        compose_preliminary: quick_question → ask_brain(quick=True) → ответ по сути (ANSWER),
                             send_preliminary шлёт его сразу
                             иначе/отказ/сбой → handoff_text «Поняла… Завела срочную задачу для Dot» (HANDOFF)
                             открыто окно IT STEP → NEUTRAL_ACK без цитаты и без мозга (HANDOFF)
   2. open_help_task(preliminary=preliminary_note(...)) → задача в комнате, как раньше
        HANDOFF уходит владельцу только теперь; задача не завелась — drop_preliminary, сообщения нет
   3. диспетчер → dot (без изменений) → dot проверяет и закрывает done
        первая строка CONFIRM_MARK → confirm_preliminary: второго сообщения нет
        иначе → дополнение: deliver_result шлёт owner_result, одно сообщение с квитанцией
```

Маршрут больше не выбирается классификатором: **любая** подтверждённая команда
получает предварительный ответ и задачу исполнителю. `quick_route.quick_question`
решает только, чем будет предварительный ответ: по сути или «завела задачу для Dot».
Неподтверждённый источник (guard/версия/уверенность/сомнения) предварительного
ответа не получает: удержание и один вопрос об авторстве.

## Классификатор (`vera_shared/voice_help/quick_route.py`)

`quick_text` снимает обращение («Вера», «срочно», «мне нужна помощь»).
`quick_question` — короткий (≤160 символов, ≤24 слов) справочный вопрос:
арифметика, «что такое», «сколько», перевод, «столица» и т.п. Всегда нет:
`external_facts` (курсы, погода, новости), цены/курсы/«сейчас/сегодня», поручения
про dot (`routes_to_dot`), личная память («мы решили», «у меня», «помнишь»),
любой глагол действия («напиши», «проверь», «спроси», «переведи 100 гривен»).
`quick_declined` — мозг вернул пусто или маркер `QUICK_DECLINE` (`NEED_EXECUTOR`).

## Быстрый режим мозга (`brain-search`, `quick=true`)

`SearchQuery.quick` → `brain_search.quick.quick_answer`: один вызов
`chat_async(capability="chat:fast", workflow="search")` без эмбеддинга, поиска по
событиям и агентного цикла. Срок брокера `QUICK_ANSWER_DEADLINE_S` (8 с) + 2 с;
бот ждёт не дольше `QUICK_TIMEOUT_S` (15 с). Промпт велит ответить `QUICK_DECLINE`,
если нужны действия, свежие данные, дата/время, личная память или нет уверенности.
Таймаут или `LLMCallFailed` — тоже `QUICK_DECLINE`. Ключ брокера, бюджет и
capability — существующие (`chat:fast` уже у triage).

## Квитанции и идемпотентность

Заявка `PRELIMINARY_KEY` (`preliminary`) в `voice_command_queue.source` — отдельно
от `delivery` финала исполнителя; `delivery_claim.claim(..., extra=...)` кладёт в неё
`kind` и `text`, `settle` — состояние и message_id. Заявка берётся до отправки;
повтор/рестарт с существующей заявкой не шлёт второй раз (и не зовёт LLM).
Точный отказ Telegram → `error`, таймаут/нет message_id → `unknown`; автоповтора
нет. Ответ по сути шлётся только до открытия задачи, «завела задачу» — сразу после (`task_id` пуст), так
что старые задачи и строки старше `MAX_AGE` (уходят в `stale_unopened`) его не
получают. Отправка не задерживает задачу: при сбое задача всё равно открывается.

## Как Dot подтверждает или дополняет

Задача несёт `preliminary_note`: текст, который владелец уже получил, и
инструкцию. Dot закрывает задачу обычным `done` (`room_task_update`/release
`status=done`). Подтверждение пишется в note, ответ владельцу — в `owner_result`:

* **Подтверждаю:** первая строка ровно `VERA_PRELIMINARY_CONFIRMED`
  (`CONFIRM_MARK`, `confirms_preliminary`). Дальше можно пояснение для журнала —
  владельцу оно не уходит. `help_worker.deliver_result` вызывает
  `confirm_preliminary`: строка очереди `closed`/`done`,
  `source.execution_outcome = "preliminary_confirmed"` (`CONFIRMED_OUTCOME`), без
  ключа `delivery` и без второго сообщения.
* **Дополняю/исправляю:** `owner_result` у `room_task_release`. Он уходит владельцу
  одним сообщением прежним путём (`reserve_result` → отправка → `record_receipt`).
  Для свежих внешних фактов по-прежнему нужен контракт `FRESH_FACTS_V1` в note.

## Технический note владельцу не уходит (23.12.2026)

Владелец получал сырой note закрытой карточки `help-vc-…` вместо `owner_result`:
`executor_result` читал только текст события done. Теперь:

| Что в событии done | Что получает владелец |
|---|---|
| карточка рабочая | одна строка `JIRA_NOTICE`, что бы ни стояло в событии |
| `owner_result` | `✅ <owner_result>` и номер карточки со ссылкой |
| только note | `✅ Просьба «…» закрыта. Подробности в карточке.` и та же ссылка |
| `FRESH_FACTS_V1` в note | проверенный ответ с источником, как раньше |
| `VERA_PRELIMINARY_CONFIRMED` | ничего: ответ уже был |
| ни note, ни `owner_result` | ничего, `result_review` / `missing_final_text` |

Нейтральная строка вместо молчания: на голосовую просьбу Вера уже ответила
«результат пришлю сюда», поэтому закрытие без единого слова выглядело бы потерей.
У обычных карточек иначе: их закрытие ничего не шлёт (`office-closure-notices.md`).

Вид сообщения общий с отчётом Офиса о закрытии (`office_links.numbered_message`),
поэтому `markers.own_service_notice` узнаёт эхо своего бота в личном диалоге и не
заводит по нему новое входящее. После квитанции строка очереди `closed`: повторный
проход, рестарт и поздний тик второго сообщения не дают.

Подтверждение принимается, только если `confirmable`: предварительный ответ вида
`answer` реально доставлен (`state=sent`, положительный message_id). Над
«завела задачу для Dot» или неясной отправкой маркер не годится: строка уходит в
`result_review` с причиной `confirm_without_preliminary`, владельцу ничего не
шлётся (в задаче об этом сказано заранее).

## Служебные маркеры не уходят владельцу (06.12.2026, vc-f0bcdb336602057d)

Вопрос «что сегодня на веранде» не попал в шаблоны `external_facts`, Dot ответил
`FRESH_FACTS_V1\n{json}`, и владелец получил сырой JSON. Теперь
`help_worker.deliver_result` узнаёт контракт по самому телу: текст, начинающийся с
`fact_route.PREFIX`, всегда проходит `fresh_result` (валидно — ответ и источник,
иначе `result_review` / `unverified_external_result`), независимо от инструкции.
Последний рубеж перед заявкой на отправку — `internal_marker`: любая строка текста,
начинающаяся с `FRESH_FACTS_V1` или `VERA_PRELIMINARY_CONFIRMED`
(`INTERNAL_MARKERS`), — не отправка, а `result_review` / `internal_marker_in_result`.
Быстрый ответ мозга с маркером заменяется на «завела задачу для Dot».

Пустой `instruction` в закрытой строке очереди — штатная очистка при записи
квитанции (`store_result_receipt`, `confirm_preliminary`); на момент доставки текст
был, на предварительный ответ и проверку это не влияет.

## Где видно

`room_task_history.voice_status.preliminary` (`status_read`): `kind`, `state`,
`receipt` (message_id), `confirmed` — без текста ответа. Office/дашборд
(`voice_delivery_phase`) считает подтверждённую задачу доставленной по квитанции
предварительного ответа.

## Тесты

`tests/unit/test_voice_preliminary.py` (классификатор, ответ раньше задачи,
подтверждение без второго сообщения, дополнение, «завела задачу» после карточки и без карточки, окно Jira IT STEP, карточка стала рабочей, маркер → review,
отказ/сбой мозга, неподтверждённый источник, рестарт, сбой отправки),
`tests/unit/test_search_quick.py` (быстрый режим brain-search).

## Почему «что сегодня на веранде» — «передала Dot» (07.12.2026)

Живой случай `help-vc-f0bcdb336602057d`: `quick_question` отвергает вопрос из-за
слова «сегодня» (`_VOLATILE`) — и это правильно. Быстрый режим мозга отвечает без
поиска и без источников, а «что сегодня» — свежий факт. Dot ответил по публичной
афише `https://veranda.my/ru/` (`FRESH_FACTS_V1`, `source_url` — сайт).

**Своего проверенного источника афиши у Веры нет.** В `events` нет ни ингестора
сайта veranda.my, ни канала с афишей: чат «GameZone & Veranda» — объявления
посетителей, а не расписание; единственная интеграция с veranda.my —
`/internal/banya-month-summary` по секрету бани (cron, `deploy-ops.md`). Поэтому
быстрый ответ Веры на такие вопросы без нового источника был бы ответом мозга «по
памяти» — это ломает обязательную проверку источника. Варианты на решение владельца
(ни один не минимален, в коде не сделан):

1. veranda_my отдаёт JSON «афиша на дату» (`/internal/...`), Вера кладёт его в
   предварительный ответ как `FRESH_FACTS_V1` с `source_url` и `checked_at` —
   нужен новый ключ доступа к veranda_my у бота;
2. бот разбирает публичную страницу (блок `#tonight`, атрибуты `data-week` /
   `data-title` / `data-note`, «Сегодня вечером · 07.12») — без ключа, но хрупко к
   вёрстке и требует сверки даты по часовому поясу Нячанга.

Тест маршрута реальной формулировки и соседних — `tests/unit/test_voice_timings.py`.

## Замер этапов (`timings`)

`room_task_history.voice_status.timings` (`voice_help/timings.py`: `timings_for` → `dispatch_marks` + `stage_timings`) — секунды из уже
существующих отметок, без новой схемы; нет отметки — `null`, не ноль:

| ключ | от → до |
|---|---|
| `intake_s` | `spoken_at` → `created_at` (речь → очередь: listener + шлюз) |
| `preliminary_s` | `created_at` → `preliminary.settled_at` (первое сообщение в Telegram) |
| `dispatch_s` | `created_at` → `dispatch-<task>` в комнате |
| `ack_s` | `dispatch-<task>` → первый `ack` исполнителя на него |
| `accept_s` | `dispatch-<task>` → `taken_at` (приём передачи) |
| `receipt_s` | `created_at` → квитанция финала (`delivery.settled_at`; при `VERA_PRELIMINARY_CONFIRMED` — квитанция предварительного ответа) |
| `total_s` | `spoken_at` → та же квитанция |

Базовые цифры (прод, 4 голосовые просьбы 03–06.12.2026): приём 11.7–13.9 с;
предварительный ответ 0.9 с (`f0bcdb…`); ACK dot 37–100 с; итог 80–204 с.
Узкое место — ACK, то есть старт сессии исполнителя, а не Вера.

## Делегированный путь: ожидание Dot

Строить на ноутбуке нечего. Dot держит цикл `room_inbox_wait(to="dot", timeout_s=85)`
и на `dispatch-help-vc-*` сразу вызывает
`room_task_handoff_accept(task_id, session="voice-dispatch-fast")`
(`voice-result-repair.md`). Ожидания: ACK ≤ ~3 с после dispatch, принятие — ещё
≤ ~3 с (предложение Вера делает сразу после ACK), закрытие `done` — только после
проверки источника; задача закрыта для владельца лишь по квитанции Telegram.

Приёмочный запрос (только чтение):

```sql
select q.command_id,
  extract(epoch from a.created_at - d.created_at) as ack_s,   -- цель: <= ~3
  q.help_state,
  q.source->'delivery'->>'state' = 'sent'
    or q.source->>'execution_outcome' = 'preliminary_confirmed' as receipt_ok
from voice_command_queue q
join room_messages d on d.message_id = 'dispatch-' || q.task_id
left join room_messages a on a.in_reply_to = d.message_id and a.status = 'ack'
where q.task_id is not null order by q.created_at desc limit 10;
```

Нарушение — `help_state = 'closed'` при `receipt_ok = false`: строка очереди
закрывается только вместе с квитанцией (`store_result_receipt`,
`confirm_preliminary`), done исполнителя в комнате сам по себе её не закрывает.
