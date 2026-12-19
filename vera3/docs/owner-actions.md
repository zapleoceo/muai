# Журнал действий владельца (owner_actions)

Часть D2 «Офиса с нуля» (T1 §4.1, §4.3). Когда владелец что-то делает в чужой системе (меняет настройки
API, входит с нового устройства), Дуэт, Dot или пульт записывают это в `owner_actions`. Письмо биржи о
безопасности, пришедшее следом, **ничем не закрывается автоматически**: оно идёт прежним путём (модель,
карточка, память), получает пометку «Безопасность: проверьте» в ленте пульта и подсказку «похоже на
записанное вами действие». Закрывает его только владелец кнопкой «Это ожидаемо».

## Таблица и миграции

`owner_actions(id, at, system, account, action, params jsonb, source, recorded_by, confirmed, used_event_id)`.
`at` — UTC без пояса. `source`: `duet` | `dot` | `console` | `owner_retro` (запись кнопки «Это ожидаемо»).
`used_event_id` — письмо, которому запись дала подсказку: одна запись подсказывает одно письмо.

- `092_owner_actions.sql` создаёт таблицу и **заменяет** рабочую функцию `inbox_items_derive` (триггеры
  зеркала из 091). Новое в ней: документ решения с объектом `security` даёт `kind=security`,
  `reaction=security_alert`; решение владельца (`decided_by owner:…`) повторная запись документа не
  откатывает. Остальные ветки слово в слово из 091.
- Порядок выката любой. Без 092 код работает: пометка лежит в документе решения, журнал недоступен
  (подсказки нет, ручки журнала отвечают 503), колонки `inbox_items` обычные. Без кода 092 безвредна.
- `infra/rollback/092_owner_actions_down.sql` — откат: возвращает функцию из 091 и удаляет таблицу. Тест накатывает 092,
  откатывает и сравнивает определение функции с состоянием после 091.

## Живой маршрут

`rapid.process_event` после обычного разбора вызывает `security.annotate`. Письмо gmail от известной
биржи (`SENDERS`: bybit, binance, okx) с темой из `SUBJECTS` получает в документе решения объект
`security` (система, ящик, действие, IP из текста, подсказка). Маршрут, решение и карточка не меняются;
обычная почта (в том числе github и google) не затрагивается. `security.notice` разбирает письмо,
`owner_actions.hint_for` ищет подсказку: подтверждённая запись `duet`/`dot`/`console` строго ДО письма, не
раньше 30 минут (`WINDOW`), с теми же системой, ящиком, действием и параметрами; закрепляется за этим
письмом.

Лента пульта (`feed.security_view`) отдаёт в строке `security`: система, действие, `hint`, `expected`. Ящик
и параметры в ленту не попадают. Интерфейс показывает пометку и кнопку «Это ожидаемо».

## «Это ожидаемо»

`POST /console/api/inbox/{event_id}/expected` → `owner_actions.mark_expected`. Только для письма с
`kind=security`, `reaction=security_alert` и пометкой `security`; иначе 409. Система, ящик и действие
берутся из самого письма (`kv_receipt.security`), не из запроса. Запись `owner_retro` и решение — одна
транзакция под блокировкой строки; повтор возвращает то же действие; решение владельца не перетирается.
После закрытия в документе решения ставится `security.expected`, и пометка гаснет в ленте.

## Значения

`system` из `SYSTEMS`, `action` из `ACTIONS`, `account` — адрес без пробелов. `params`: `key_suffix` —
4–8 букв и цифр, `ip` — настоящий IP, `key_label`, `device`, `scope`, `setting`, `permissions` — токен до
16 символов без серии из 12 и более букв и цифр (ключ Bybit не пройдёт); до 8 полей. Ошибка (`ValueError`,
в ручке 422) не повторяет имена полей и значения.

## Ручки пульта

`GET/POST /console/api/inbox/owner-actions` (запись от `console`), `POST /console/api/inbox/{event_id}/expected`.
Нет таблицы (092 не накатана) — 503.

## Имена в коде

`OwnerAction` — запись журнала; `NotSecurityAlert` — отказ «Это ожидаемо»; `clean_params`, `clean_identity`,
`SYSTEMS`, `ACTIONS`, `MAX_PARAMS`, `BAD_PARAMS`, `SOURCES`, `RETRO_SOURCE`, `WINDOW` — проверка значений и
окно; `record`, `hint_for`, `mark_expected`, `recent` — операции журнала; `Notice`, `notice`, `annotate`,
`SENDERS`, `SUBJECTS` (модуль `security`) — разбор письма; `security_view` — строка ленты;
`get_owner_actions`, `post_owner_action`, `mark_expected` — ручки.

Накат: `scripts/apply_migration.sh infra/migrations/092_owner_actions.sql`.
