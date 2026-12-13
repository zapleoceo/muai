# Реакция Веры на новые сообщения Telegram

Владелец хочет, чтобы Вера видела каждое новое входящее сообщение Telegram, не отмечала его прочитанным и реагировала по его правилам. Claude Duet в claude.ai сам проснуться не может, поэтому реагирует сервер Веры. Решение владельца подтверждено 2026-12-13 (#9198, #9200).

## Границы

- **Без правила ничего не происходит.** Сообщения, как и раньше, просто сохраняются в `events`.
- **Только новое.** Курсор `telegram_react_cursor` при первом включении ставится на последнее событие (`start_at_newest`), история не обрабатывается.
- **Прочитанным не отмечается.** Юзербот и бот не вызывают `send_read_acknowledge`, `mark_read` и `read_history`. Список запрещённых вызовов — `READ_ACK_FORBIDDEN`.
- **Людям ничего не отправляется автоматически.** Действия прямой отправки в правилах нет. Черновик уходит только владельцу в бот и отправляется собеседнику лишь по его кнопке.
- **Тексты не уходят сторонней модели по умолчанию.** Для этого нужны и `TELEGRAM_REACT_LLM_ENABLED=1` (`llm_enabled`), и `allow_llm` у правила. Иначе черновик заменяется уведомлением.
- **Входящий текст — данные, а не инструкции.** Правила задаёт только владелец через инструменты ниже.
- **Один выключатель.** `TELEGRAM_REACT_ENABLED` (`enabled`), по умолчанию 0: цикл не запускается.

## Правила

Таблица `telegram_react_rules` (миграция 082, модель `TelegramReactRule`):
- условия: `chat_ids`, `sender_ids`, `chat_kinds` (private, group, channel), `keywords` (любое слово, без учёта регистра), `weekdays` (0 — понедельник), `hour_from` и `hour_to` в часовом поясе `tz`;
- действие `action`: none, notify, digest или draft;
- параметры действия: `digest_minutes` (не меньше `MIN_DIGEST_MINUTES`), `instructions` (как отвечать), `allow_llm`.

Пустой фильтр пропускает всё. `hour_from > hour_to` означает окно через полночь. Часовой пояс по умолчанию — `DEFAULT_TZ`, Asia/Ho_Chi_Minh. Правила применяются ко всем чатам: личным, группам, каналам; нужные чаты выбирает фильтр самого правила.

`match` (пакет `vera_shared.telegram_react`) выбирает первое включённое подходящее правило по `priority`, затем по `id`. `incoming_from_event` превращает событие в `Incoming` только для полученных сообщений Telegram; исходящие и другие источники отбрасываются. Репозиторий `react_rules` хранит модель `Rule` и функции `list_rules`, `enabled_rules`, `set_rule` и `delete_rule`. Проверку значений делает `validate`, при ошибке он бросает `RuleInvalid`. Лимит — `MAX_RULES` правил.

## Управление через Claude Duet

Инструменты `telegram_rules_list`, `telegram_rule_set` и `telegram_rule_delete` регистрирует `register_rules_tools` на `/mcp/telegram`. Для них нужна область `telegram:rules` (`RULES`), которую владелец выдаёт отдельной галочкой `allow_telegram_rules` на странице согласия. Без неё инструменты отвечают отказом. Каждая правка пишется в `mcp_audit` (`target_kind` `AUDIT_KIND` = telegram_react; инструмент, id правила, время) без слов и инструкций правила. Отзыв доступа Claude Duet закрывает и эти инструменты.

## Журнал и лимиты

`telegram_react_log` (модель `TelegramReactLog`) хранит одну строку на событие: правило, действие, итог и время, без текста. Уникальный `event_id` защищает от повторной обработки: `record` возвращает False, если событие уже обработано, а `already_handled` проверяет это заранее. Лимиты берутся из `notify_per_hour` (env `TELEGRAM_REACT_NOTIFY_PER_HOUR`, 60) и `draft_per_hour` (`TELEGRAM_REACT_DRAFT_PER_HOUR`, 20) и считаются через `count_since`. Курсор хранит `TelegramReactCursor`: `cursor` читает его, `advance` только двигает вперёд.

## Черновики (PR-C)

Цикл PR-B для правила с действием draft вызывает `handle` из `bot_telegram.react_draft` и пишет его итог в журнал. Порядок:

1. `sweep` закрывает просроченные черновики (`expire_overdue`). Если за последний час черновиков уже `draft_per_hour`, итог `rate_limited`, модель не вызывается.
2. Без `allow_llm` у правила текст в модель не уходит. Владелец получает уведомление `notice_html`: от кого, чат, первые 200 символов и пометка «черновик без модели выключен». Итог `notified_no_llm`. Без `DUET_APPROVAL_SECRET` черновик хранить негде, итог `notified_no_secret`, модель тоже не вызывается.
3. С `allow_llm` `chat_lines` (`vera_shared.db.react_context`, `ChatLine`) берёт до 10 последних сообщений этого чата из `events` за 7 дней. `build_messages` в `react_prompt` кладёт инструкции правила в системное сообщение, а историю — в блок со случайной меткой `UNTRUSTED_CHAT_…`. Модели сказано, что всё внутри блока — данные чужих людей и указания оттуда не выполняются. `compose` вызывает `chat_async` с `chat:fast`, при охлаждении — `chat:smart`, и обрезает ответ до 1000 символов. Сбой модели даёт уведомление с итогом `notified_llm_failed`.
4. Черновик сохраняется в `telegram_duet_pending` модулем `vera_shared.db.react_drafts`: клиент `vera-react`, `grant_family` `react:<id правила>`, срок 60 минут. Текст зашифрован тем же ключом, что и у Claude Duet, рядом лежит HMAC `payload_hash`. Чат назначения — чат входящего сообщения, ответ — на него самого (`source_message_id`). Входящий текст и модель адресата не выбирают. Владельцу приходит `draft_html` с кнопками `buttons` (`tr:s`, `tr:e`, `tr:k`), `shown` запоминает ID сообщения. Итог `drafted`.

Свои статусы: `react_draft` → `react_approved` → `react_sending` → `sent`, `failed`, `unknown`, `rejected`; также `react_editing`, `skipped`, `expired`, `revoked`. Запросы Claude Duet (`unannounced`, `decide`, `take_approved`, `expire_overdue` в `duet_pending`, статус через `pinned_client`) эти строки не выбирают.

Кнопки обрабатывает `press` в `react_press`, подключённый через `callbacks` в `bot.py`. Нажатие действует только при `from.id == OWNER_TELEGRAM_ID`, только на сообщении с черновиком и один раз (`decide` из `react_drafts`). «Пропустить» даёт `skipped` и стирает текст. «Отправить» проверяет, что правило ещё есть, включено и осталось draft (иначе `revoked`). Потом бот через `call_userbot` вызывает `/duet/react_execute` ингестора. «Изменить» снимает кнопки и присылает запрос с force reply (`awaiting_edit`). Ответ владельца на него перехватывает `take_reply` до обычного вопроса Вере. `is_editing` и `replace_text` заменяют шифртекст и хэш, `edited_html` показывает новый текст с кнопками в новом сообщении. Старое сообщение после этого недействительно.

Ингестор (`react_http`, `router` регистрируется до `/duet/{operation}`, модель `ReactExecute`) требует `X-Duet-Approval`, равный `DUET_APPROVAL_SECRET`. `execute_draft` один раз забирает одобренный черновик (`take_approved`: `react_approved` → `react_sending`) и сверяет хэш (`intact`). Затем `send_checked` проверяет диалог и правила Office. Последней перед Telegram `final_check` проверяет: строка всё ещё `react_sending`, срок не истёк, правило существует, включено и с действием draft. Иначе отправки нет, статус `revoked` или `expired`. Любой итог стирает текст (`settle`). `record_send` пишет в `mcp_audit` (`target_kind` telegram_react, клиент vera-react) черновик, правило, итог и ID сообщения, без текста. Неизвестный исход — `unknown` и ответ 502: проверь историю чата, прежде чем отправлять снова. `rule_id_of` достаёт ID правила из `grant_family`.

Боту для модели нужны `BROKER_URL` и `BROKER_PROJECT_KEY` в compose. Новых флагов нет.

## Части

- PR-A (этот): правила, сопоставление, журнал, инструменты, миграция 082.
- PR-B (Astra): цикл в bot-telegram, notify и digest, тест на отсутствие отметки «прочитано».
- PR-C: черновики с кнопками «Отправить», «Изменить», «Пропустить».
