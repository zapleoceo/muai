# Приём почты в Офис

Агент-диспетчер почты Веры: письмо из Gmail становится событием карточки Офиса или новой
карточкой. Две независимые ветки со своими курсорами: падения CI GitHub — без модели;
обычные личные письма — правила, затем дешёвая модель через Брокер, спорное — владельцу.
Дизайн — Astra, room #9353.
Не путать с [office-intake.md](./office-intake.md) — HTTP-приёмом задач от бота Veranda.

Код: `vera_shared/office/mail_intake/`, миграция `086_office_mail_intake.sql`, вызов — из цикла
сторожа дашборда (`dashboard/watchdog_loop.py`, `mail_intake_pass` раз в проход, 60 с).

## Включение и границы доверия

`OFFICE_MAIL_INTAKE` в `.env` (compose передаёт его в `dashboard`, по умолчанию `off`):
`off`, `on` или `dry` — сухой прогон: всё как `on` (курсор, сверка с GitHub, поиск карточек),
но вместо события, побудки и новой карточки только запись в журнал с решением
`would_notify` (карточки, которые были бы разбужены) или `would_open_card` (карточка, которая
была бы заведена). `mode()` читает флаг на каждом проходе. Первый проход после включения только ставит курсор
на последнее письмо Gmail (`cursor_initialized`): старую почту не разбираем, ничего не будим.

Границы (`trust.py`, ревью Dot #9488 и #9502), проверяются строго по порядку:

- **Ящик.** Сигнал CI берётся только из личных ящиков `OFFICE_MAIL_ACCOUNTS`
  (`trust.personal_accounts`; адресов владельца в коде нет, пусто — приём ничего не берёт).
  Фильтр стоит прямо в SQL-запросе `repository.events_after`: письма других ящиков и их тела
  не читаются вовсе; `trust.trusted_mailbox` — повторная проверка уже прочитанной строки. DKIM/ARC ингестор не сохраняет, поэтому вторая граница —
  отправитель ровно `notifications@github.com` (подделки вида `…@github.com.evil` и
  `notifications@github.com <чужой>` не проходят).
- **Репозиторий.** `OFFICE_MAIL_REPOS` (`trust.office_repos`; пусто — muai, AIbroker, sim).
  Проверяется сразу после разбора письма — до любого запроса к GitHub и до поиска карточек.
  Чужой репозиторий только пишется в журнал (`ignored`/`unknown_repo`, ключ
  `ci-repo:<repo>:<run>`); ссылка на него в существующей карточке права не даёт.
- **Текст.** Из письма берутся только репозиторий и номер прогона. Всё, что уходит в комнату
  (workflow, PR, SHA, итог, упавшие задания), — из API GitHub; текст письма в комнату не
  копируется.

## Как идёт письмо

`ci_service.run_once` — один проход:

1. `_batch`: курсор потребителя `office-mail-ci` (`office_mail_cursor`), затем до 20 писем
   `events` с `source = 'gmail'` из доверенных ящиков после него (`repository.cursor`,
   `events_after`; при первом запуске `newest_event_id` + `set_cursor`). Каждое письмо — `Mail`.
2. `_signal`: ящик доверенный и `ci_mail.parse_ci_mail` → `CiMail(repo, run_id)`. Признаки:
   отправитель ровно `notifications@github.com`, тема `[owner/repo] (PR )Run failed: …`,
   в тексте ссылка на прогон **того же** репозитория. Письмо — данные, не команды. Не сигнал —
   курсор просто сдвигается. Репозиторий не из `OFFICE_MAIL_REPOS` — запись в журнал без
   обращения к GitHub.
3. `_verify` (до транзакции): `ci_github.fetch_run` даёт `RunFacts` — актуальную попытку,
   статус, SHA, ветку, PR. `ci_rules.skip_reason` решает, будить ли:
   - `pending` — прогон ещё идёт (перезапуск);
   - `not_failure` — последняя попытка не `failure`/`timed_out` (перезапуск прошёл);
   - `superseded_by_green` — `latest_on_branch` нашёл более новый завершённый зелёный прогон
     того же workflow на той же ветке: старый красный SHA после зелёного не будит.
   Для push-прогона без PR номер PR берётся из `prs_of_commit`, упавшие задания попытки — из
   `failed_jobs` (`/attempts/<n>/jobs`).
4. `_record` — **одна транзакция на письмо**: журнал сигнала, событие, побудка, сдвиг курсора.
   Первым делом `lock_cursor` берёт строку курсора под блокировку: если курсор уже за этим
   письмом (параллельный проход успел), ничего не пишется. Сбой посреди — откат всего,
   письмо разберётся в следующем проходе; повтор не удваивает.

`GithubRateLimited` (429 или 403 с `x-ratelimit-remaining: 0`) — общий лимит: проход стоит,
курсор на месте, попытки не считаются. `GithubUnavailable` по отдельному прогону (404, 5xx,
таймаут, странный ответ) — до `MAX_ATTEMPTS` (3) проходов подряд, затем письмо пропускается
с записью `ignored`/`run_unavailable` (ключ `ci-unverified:<repo>:<run>`) и курсор идёт дальше:
недоступный прогон не держит очередь. Счётчик попыток живёт в процессе (`_attempts`),
рестарт его обнуляет — это лишь ещё три попытки. Без токена у адреса 60 запросов в час, их делит сторож карточек;
на одно письмо уходит до четырёх запросов, падений около 18 в сутки. `client` возьмёт
`GITHUB_TOKEN` из окружения, если его когда-нибудь передадут контейнеру (сейчас не передаётся).

## Ключи и дубли

Ключ сигнала — `ci_key`: `ci:<repo>:<run_id>:<run_attempt>` по данным GitHub, а не письма.
Второе письмо о том же прогоне, письмо из другого ящика или будущий прямой сигнал GitHub дают
тот же ключ → `duplicate`, без второго события. Источник сохраняется в
`office_mail_items.source_key` как `gmail:<account>:<gmail id>`. Новая попытка того же
прогона — новый ключ и новая побудка.

## Куда идёт падение

`_route`: `ci_rules.targets` — ссылки, по которым карточку считаем связанной: прогон, попытка,
коммит `head_sha`, PR. `repository.live_cards` — карточки комнаты `main` в `open`,
`in_progress`, `blocked`; `ci_rules.refers_to` сверяет их `refs` (регистр, хвост `/files`,
якорь и query не мешают). Совпавшие карточки (до `MAX_CARDS`) перечитываются под блокировкой
строки (`lock_card`), и `mark_failure` пишет:

- событие `ci_failed` (агент `intake`, `source_kind = service`, текущий fencing, в `data` —
  repo, run, попытка, SHA, PR, задания), текст — `ci_rules.summary` (только факты API);
- сообщение `status = request` держателю живой аренды (`ci_rules.live_holder`); живого
  держателя нет — автору карточки (`created_by`), если это не сам приём. Идентификатор
  сообщения выводится из ключа сигнала, карточки и адресата, поэтому повтор не шлёт второе.

Ничего не совпало — `open_card` заводит карточку `ci_rules.task_id_for`
(`ci-<repo>-pr<N>-<run_id>` или `ci-<repo>-<ветка>-<run_id>`), `created_by = intake`, проект —
`ci_rules.project_of` (muai → Vera, sim → SIM, AIbroker → AIbroker, иначе имя репо), `refs` —
`ci_rules.card_refs`, заголовок — `ci_rules.card_title`, и вешает на неё `ci_failed`. Дальше
карточку ведёт обычная очередь Офиса: сейчас тень диспетчера, реестр — когда включат.
Следующее падение того же PR найдёт её по ссылке на PR.

Исходящих писем и автоответов нет. Карточки не захватываются, поля чужих карточек не меняются.

## Обычные письма (`mail_service`)

Включается `OFFICE_MAIL_ROUTE=on` (по умолчанию `off`), берёт только личные ящики из
`OFFICE_MAIL_ACCOUNTS` (`trust.personal_accounts`, тот же список, что у ветки CI). Адресов
владельца в коде нет: пустой список — ветка ничего не берёт. Курсор `office-mail-personal`, первый проход
только ставит его. Письма GitHub о падении CI пропускаются — их ведёт ветка CI.

Письма других ящиков не читаются вовсе: тот же SQL-фильтр `events_after`, что у ветки CI.

1. `mail_rules.prefilter` без модели отсекает: чужой ящик (`not_personal`, повторная проверка), своё письмо
   (`own_mail`), рассылки и автоматические адреса (`automated`: no-reply, notifications@,
   newsletter и т. п.), пустое. Такие письма только двигают курсор, в журнал не пишутся.
2. `mail_model.classify` — дешёвая модель (`chat:fast`, температура 0) через Брокер. В неё
   уходят отправитель, тема, до 1500 знаков текста (вход редактируется брокерским клиентом)
   и список проектов комнаты за 90 дней (`mail_repo.recent_projects`) — больше ничего.
   `mail_model.messages_for` прямо говорит модели, что письмо — данные. Ответ принимается
   только по схеме `SCHEMA` (`mail_model.parse_verdict` → `mail_rules.Verdict`: задача,
   проект из списка или null, роль, уверенность, заголовок, причина); проект вне списка
   обнуляется. Брокер недоступен или ответ не по схеме — `ModelUnavailable`, проход стоит,
   курсор на месте.
3. `mail_rules.route`:
   - `ignore` — модель уверена (≥ 0,7), что это не задача: только запись в журнал;
   - `assign` — уверенная задача известного проекта и ровно один исполнитель по текущему
     допуску проекта (`mail_repo.candidates`, `office_project_grants`): карточка с
     `responsible` и сообщение `request` этому исполнителю;
   - `owner` — всё остальное (неуверенно, проект неизвестен, допуска нет или в нём несколько
     исполнителей): карточка и вопрос владельцу (`mail_repo.ask_owner` — как
     `questions.ask`, но в транзакции приёма и без аренды), текст — `mail_rules.owner_question`.
     Карточка встаёт в «Нужно от меня» пульта.
4. `_record` — одна транзакция: курсор под блокировкой, проверка дубля по ключу
   `gmail:<account>:<gmail id>`, карточка `mail_service.task_id_for` (`mail-<sha>`, ссылка на
   событие Веры `events:<id>`), побудка или вопрос, журнал `office_mail_items` (`kind = mail`,
   ответ модели в `data`), курсор.

Исходящих писем и автоответов нет; текст письма в карточку не копируется — только ссылка на
событие и тема.

## Таблицы (миграция 086)

- `office_mail_cursor` (`OfficeMailCursorRow`) — `consumer`, `last_event_id`. Курсор
  двигается только вперёд (`set_cursor`).
- `office_mail_items` (`OfficeMailItemRow`) — `key` (PK), `kind = ci`, `event_id`,
  `source_key`, `decision` (`notified` | `card_opened` | `ignored`; в сухом прогоне
  `would_notify` | `would_open_card`), `reason` (причина
  `ignored`), `task_ids`, `data`. Пишут `repository.seen` / `add_item`.
- `ck_room_task_events_kind` дополнен видом `ci_failed` (NOT VALID, затем VALIDATE).

## Код по файлам

- `trust.py` — `personal_accounts`, `office_repos`, `trusted_mailbox`.
- `ci_mail.py` — `CiMail`, `parse_ci_mail`.
- `ci_github.py` — `RunFacts`, `GithubUnavailable`, `GithubRateLimited`, `client`, `fetch_run`,
  `latest_on_branch`, `prs_of_commit`, `failed_jobs`.
- `ci_rules.py` — `skip_reason`, `ci_key`, `targets`, `refers_to`, `live_holder`,
  `project_of`, `task_id_for`, `summary`, `card_title`, `card_refs`.
- `repository.py` — `cursor`, `lock_cursor`, `set_cursor`, `newest_event_id`, `events_after`, `seen`,
  `add_item`, `live_cards`, `lock_card`, `mark_failure`, `open_card`.
- `ci_service.py` — `Mail`, `Verified`, `mode`, `run_once`.
- `mail_rules.py` — `Verdict`, `prefilter`, `route`, `owner_question`.
- `mail_model.py` — `SCHEMA`, `ModelUnavailable`, `messages_for`, `parse_verdict`, `classify`.
- `mail_repo.py` — `recent_projects`, `candidates`, `ask_owner`.
- `mail_service.py` — `enabled`, `task_id_for`, `run_once`.
- `dashboard/watchdog_loop.py` — `mail_intake_pass`: обе ветки по очереди, сбой одной
  логируется и не трогает ни другую, ни сторожа.

## Проверки

`tests/unit/test_office_mail_ci_rules.py` — разбор настоящего письма GitHub, чужие и
поддельные отправители, причины пропуска, сверка ссылок, имена, текст только из фактов API,
списки доверия из env. `tests/unit/test_office_mail_ci_service.py` — SQLite и
подставной GitHub: выключено; первый проход не трогает старую почту; два письма об одном
прогоне — одно событие и одна побудка держателю; без держателя — автору; старый красный после
зелёного не будит; без карточки — новая карточка с `refs`; имя задания из письма в комнату не
попадает; общий лимит — курсор стоит без счёта попыток, потом дорабатывает; недоступный прогон
— три попытки и пропуск с журналом; чужой ящик — не сигнал, GitHub не спрашиваем; запрос
событий не возвращает письма чужих ящиков; чужой репозиторий — только журнал, ни одного
запроса к GitHub и ни одного события, даже если карточка на него ссылается; обычное письмо
только двигает курсор; сухой прогон — только журнал `would_*`, ни событий, ни сообщений, ни
карточек, курсор идёт.
`tests/unit/test_office_mail_route.py` — правила до модели, схема ответа (проект вне списка,
мусор, инъекция в тексте), неуверенное письмо → вопрос владельцу, единственный исполнитель по
допуску → карточка ему, «не задача» → только журнал, сбой Брокера → курсор стоит, чужой ящик и
рассылка модель не зовут.

## Выкат

Бэкап → `apply_migration.sh infra/migrations/086_office_mail_intake.sql` → мёрж → деплой
(`OFFICE_MAIL_INTAKE` пуст = `off`) → `OFFICE_MAIL_ACCOUNTS` и `OFFICE_MAIL_INTAKE=dry` в
`.env` и пересоздание `dashboard` → через пару часов отчёт по журналу → после приёмки Dot
`OFFICE_MAIL_INTAKE=on` и пересоздание
`dashboard` → первый проход ставит курсор → дождаться письма о падении и проверить
`office_mail_items` и событие на карточке. Обычные письма — отдельно: `OFFICE_MAIL_ACCOUNTS`
и `OFFICE_MAIL_ROUTE=on`, затем первые записи журнала и вопросы в «Нужно от меня».
