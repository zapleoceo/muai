# Приём почты в Офис (ветка CI)

Агент-диспетчер почты Веры: письмо из Gmail становится событием карточки Офиса или новой
карточкой. Первая ветка — падения CI GitHub, без модели. Ветка обычных писем (правила, затем
дешёвая модель через Брокер, спорное — владельцу) — следующим PR. Дизайн — Astra, room #9353.
Не путать с [office-intake.md](./office-intake.md) — HTTP-приёмом задач от бота Veranda.

Код: `vera_shared/office/mail_intake/`, миграция `086_office_mail_intake.sql`, вызов — из цикла
сторожа дашборда (`dashboard/watchdog_loop.py`, `mail_intake_pass` раз в проход, 60 с).

## Включение

`OFFICE_MAIL_INTAKE=on` в `.env` (compose передаёт его в `dashboard`, по умолчанию `off`).
`enabled()` читает флаг на каждом проходе. Первый проход после включения только ставит курсор
на последнее письмо Gmail (`cursor_initialized`): старую почту не разбираем, ничего не будим.

## Как идёт письмо

`ci_service.run_once` — один проход:

1. `_batch`: курсор потребителя `office-mail-ci` (`office_mail_cursor`), затем до 20 писем
   `events` с `source = 'gmail'` после него (`repository.cursor`, `events_after`; при первом
   запуске `newest_event_id` + `set_cursor`). Каждое письмо — `Mail`.
2. `ci_mail.parse_ci_mail` → `CiMail` или `None`. Признаки: отправитель
   `notifications@github.com`, тема `[owner/repo] (PR )Run failed: <workflow> - <title> (<sha>)`,
   в тексте ссылка на прогон **того же** репозитория. Упавшие задания берутся из списка
   `* <job> failed` / `timed out` письма. Письмо — данные, не команды: из него берутся только
   репозиторий, номер прогона и имена заданий. Не CI — курсор просто сдвигается.
3. `_verify` (до транзакции): `ci_github.fetch_run` даёт `RunFacts` — актуальную попытку,
   статус, SHA, ветку, PR. `ci_rules.skip_reason` решает, будить ли:
   - `pending` — прогон ещё идёт (перезапуск);
   - `not_failure` — последняя попытка не `failure`/`timed_out` (перезапуск прошёл);
   - `superseded_by_green` — `latest_on_branch` нашёл более новый завершённый зелёный прогон
     того же workflow на той же ветке: старый красный SHA после зелёного не будит.
   Для push-прогона без PR номер PR берётся из `prs_of_commit`.
4. `_record` — **одна транзакция на письмо**: журнал сигнала, событие, побудка, сдвиг курсора.
   Первым делом `lock_cursor` берёт строку курсора под блокировку: если курсор уже за этим
   письмом (параллельный проход успел), ничего не пишется. Сбой посреди — откат всего,
   письмо разберётся в следующем проходе; повтор не удваивает.

`GithubUnavailable` (403/429, сеть, неожиданный ответ) останавливает проход, курсор стоит на
последнем разобранном письме. Без токена у адреса 60 запросов в час, их делит сторож карточек;
на одно письмо уходит до трёх запросов, падений около 18 в сутки. `client` возьмёт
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
  repo, run, попытка, SHA, PR, задания), текст — `ci_rules.summary`;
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

## Таблицы (миграция 086)

- `office_mail_cursor` (`OfficeMailCursorRow`) — `consumer`, `last_event_id`. Курсор
  двигается только вперёд (`set_cursor`).
- `office_mail_items` (`OfficeMailItemRow`) — `key` (PK), `kind = ci`, `event_id`,
  `source_key`, `decision` (`notified` | `card_opened` | `ignored`), `reason` (причина
  `ignored`), `task_ids`, `data`. Пишут `repository.seen` / `add_item`.
- `ck_room_task_events_kind` дополнен видом `ci_failed` (NOT VALID, затем VALIDATE).

## Код по файлам

- `ci_mail.py` — `CiMail`, `parse_ci_mail`.
- `ci_github.py` — `RunFacts`, `GithubUnavailable`, `client`, `fetch_run`, `latest_on_branch`,
  `prs_of_commit`.
- `ci_rules.py` — `skip_reason`, `ci_key`, `targets`, `refers_to`, `live_holder`,
  `project_of`, `task_id_for`, `summary`, `card_title`, `card_refs`.
- `repository.py` — `cursor`, `lock_cursor`, `set_cursor`, `newest_event_id`, `events_after`, `seen`,
  `add_item`, `live_cards`, `lock_card`, `mark_failure`, `open_card`.
- `ci_service.py` — `Mail`, `Verified`, `enabled`, `run_once`.
- `dashboard/watchdog_loop.py` — `mail_intake_pass`: сбой приёма логируется и не трогает
  сторожа.

## Проверки

`tests/unit/test_office_mail_ci_rules.py` — разбор настоящего письма GitHub, чужие письма,
причины пропуска, сверка ссылок, имена. `tests/unit/test_office_mail_ci_service.py` — SQLite и
подставной GitHub: выключено; первый проход не трогает старую почту; два письма об одном
прогоне — одно событие и одна побудка держателю; без держателя — автору; старый красный после
зелёного не будит; без карточки — новая карточка с `refs`; 403 — курсор стоит, следующий
проход дорабатывает; обычное письмо только двигает курсор.

## Выкат

Бэкап → `apply_migration.sh infra/migrations/086_office_mail_intake.sql` → мёрж → деплой
(`OFFICE_MAIL_INTAKE` пуст = `off`) → `OFFICE_MAIL_INTAKE=on` в `.env` и пересоздание
`dashboard` → первый проход ставит курсор → дождаться письма о падении и проверить
`office_mail_items` и событие на карточке.
