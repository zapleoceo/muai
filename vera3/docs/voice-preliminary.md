# Предварительный ответ Веры и проверка исполнителем

Решение владельца 06.12.2026: «пусть предварительно Вера сама отвечает, а Dot
потом проверяет и, если нужно, дополняет». Повод — живой замер задачи
`help-vc-6ff9ae702f3ab463` («Срочно: 17 в квадрате сколько»): ack dispatch от dot
пришёл через ~100 с, ответ — ещё через ~86 с, владелец ждал 3 мин 24 с.

## Путь

```
подтверждённый владелец ─▶ voice_worker.open_and_notify
   1. bot_telegram.preliminary.send_preliminary  (одно сообщение, цель ≤10 с)
        compose_preliminary: quick_question → ask_brain(quick=True) → ответ по сути (ANSWER)
                             иначе/отказ/сбой → handoff_text «Поняла… Передала Dot» (HANDOFF)
   2. open_help_task(preliminary=preliminary_note(...)) → задача в комнате, как раньше
   3. диспетчер → dot (без изменений) → dot проверяет и закрывает done
        первая строка CONFIRM_MARK → confirm_preliminary: второго сообщения нет
        иной текст → дополнение: deliver_result, одно сообщение с квитанцией
```

Маршрут больше не выбирается классификатором: **любая** подтверждённая команда
получает предварительный ответ и задачу исполнителю. `quick_route.quick_question`
решает только, чем будет предварительный ответ: по сути или «передала Dot».
Неподтверждённый источник (guard/версия/уверенность/сомнения) предварительного
ответа не получает: прежнее удержание и `uncertain_source_text`.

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
нет. Предварительный ответ шлётся только до открытия задачи (`task_id` пуст), так
что старые задачи и строки старше `MAX_AGE` (уходят в `stale_unopened`) его не
получают. Отправка не задерживает задачу: при сбое задача всё равно открывается.

## Как Dot подтверждает или дополняет

Задача несёт `preliminary_note`: текст, который владелец уже получил, и
инструкцию. Dot закрывает задачу обычным `done` (`room_task_update`/release
`status=done`), различие — **в тексте результата (note) этого done-события**:

* **Подтверждаю:** первая строка ровно `VERA_PRELIMINARY_CONFIRMED`
  (`CONFIRM_MARK`, `confirms_preliminary`). Дальше можно пояснение для журнала —
  владельцу оно не уходит. `help_worker.deliver_result` вызывает
  `confirm_preliminary`: строка очереди `closed`/`done`,
  `source.execution_outcome = "preliminary_confirmed"` (`CONFIRMED_OUTCOME`), без
  ключа `delivery` и без второго сообщения.
* **Дополняю/исправляю:** любой другой текст done. Он уходит владельцу одним
  сообщением прежним путём (`reserve_result` → отправка → `record_receipt`).
  Для свежих внешних фактов по-прежнему нужен контракт `FRESH_FACTS_V1`.

Подтверждение принимается, только если `confirmable`: предварительный ответ вида
`answer` реально доставлен (`state=sent`, положительный message_id). Над
«передала Dot» или неясной отправкой маркер не годится: строка уходит в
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
Быстрый ответ мозга с маркером заменяется на «передала Dot».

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
подтверждение без второго сообщения, дополнение, «передала Dot» + маркер → review,
отказ/сбой мозга, неподтверждённый источник, рестарт, сбой отправки),
`tests/unit/test_search_quick.py` (быстрый режим brain-search).
