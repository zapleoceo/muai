# Журнал действий владельца (owner_actions)

Часть D2 «Офиса с нуля» (T1 §4.1, §4.3). Когда владелец что-то делает в чужой системе
(меняет настройки API, входит с нового устройства), Дуэт, Dot или пульт записывают это
в `owner_actions`. Письмо-уведомление безопасности, пришедшее следом, закрывается как
ожидаемое; без записи — сразу показывается владельцу.

## Таблица (миграция 092)

`owner_actions(id, at, system, account, action, params jsonb, source, recorded_by, confirmed)`.
`at` — UTC без пояса. `source`: `duet` | `dot` | `console` | `owner_retro`.
Строки приводятся к нижнему регистру без пробелов по краям (`system`, `account`, `action`).
ORM: `OwnerActionRow`.

## Сверка (`vera_shared.inbox.owner_actions`)

- `record(system, account, action, params, source, recorded_by)` — записать действие.
- `reconcile(item_id, system, account, action, params)` — вызывает диспетчер (D1) на шаге
  0,3–0,5 с для уведомления безопасности от известного отправителя. Совпадение только
  точное: система + аккаунт + действие + параметры (равенство объектов), действие
  подтверждено, время в окне ±30 минут от получения письма. Есть совпадение — `reaction=expected`,
  `owner_action_id` указывает на запись; нет — `reaction=security_alert`. В обоих случаях
  `kind=security`, `status=decided`, `decided_by=rule:owner_actions`, `reason` объясняет исход.
- `mark_expected(item_id, …)` — кнопка «Это ожидаемо»: создаёт запись `owner_retro` со временем
  письма и закрывает уведомление.

Разбор письма в (система, аккаунт, действие, параметры) делает D1; здесь только журнал и сверка.

## Границы (приёмка DOT, #13190)

- «Это ожидаемо» (`mark_expected`) работает только для `kind=security`, `reaction=security_alert`,
  `status=decided`; иное — `NotSecurityAlert` (409), входящее не меняется.
- Запись действия и решение — одна транзакция под блокировкой строки. Повтор после `expected`
  возвращает то же действие и ничего не добавляет; решение владельца (`decided_by=owner:…`)
  `reconcile` не перетирает.
- Значения проверяются по формату. `system` — из `SYSTEMS` (bybit, binance, okx, github, google), `action` — из
  `ACTIONS`, `account` — адрес или токен без пробелов. `params`: `key_suffix` — 4–8 букв и цифр, `ip` — настоящий
  IP, `key_label`, `device`, `scope`, `setting`, `permissions` — токен до 24 символов без пробелов; до 8 полей. Строка,
  похожая на цельный ключ, не проходит (ValueError, в ручке 422), в журнал и ответы не попадает. Письмо с такими
  параметрами с журналом не совпадает и показывается владельцу.
- Подлинность отправителя: заявленный From подделывается, поэтому `expected` ставится только если провайдер
  подтвердил домен отправителя. Приём почты (`ingestor_gmail.message_parse.authenticated_domain`) смотрит самый
  верхний `Authentication-Results` от серверов Google и кладёт в метаданные только `auth_from` — домен с
  `dmarc=pass` или `dkim=pass`, совпавшим с доменом From. Без `auth_from` (старые письма, нет проверки, чужой
  заголовок) `Notice.authenticated=False`: исход всегда `security_alert` с причиной «отправитель не подтверждён»,
  журнал не сверяется, уведомление не гасится.
- Флаг `OWNER_ACTIONS_AUTO_EXPECTED` (`security.auto_expected`) выключен по умолчанию: пока он не `1/true/on/yes`,
  любое уведомление безопасности, даже подтверждённое и совпавшее с журналом, остаётся `security_alert` с причиной
  «авто-закрытие выключено», а владелец закрывает его кнопкой «Это ожидаемо». Включать флаг можно только после
  доказательства для реального канала доставки Gmail (что верхний `Authentication-Results` ставит именно сервер
  Google на пути приёма и импорта, а не отправитель); без такого доказательства флаг не включать.
- Живой маршрут: `rapid._reaction` вызывает `security.notice(row)`. Письмо gmail от известного отправителя
  (`SENDERS`, тема из `SUBJECTS`) сверяется через `security.reconcile` → `owner_actions.classify` до модели. Аккаунт —
  ящик, куда пришло письмо: под этим именем действие записывают Дуэт и Dot. В документ решения идут
  `reaction=expected|security_alert`, `owner_action_id` и причина (`decision=memory`, срок как у обычных правил).
  Копия `inbox_items` (миграция 092 заменяет `inbox_items_derive`) получает `kind=security`, `reaction`,
  `owner_action_id`, `decided_by=rule:owner_actions`; решение владельца («Это ожидаемо») повторная запись документа
  не откатывает. Сквозной тест: `test_security_notice_live_route_to_owner_feed` (письмо → маршрут → `inbox_items` →
  `recent()` ленты). Telegram-уведомление — шаг D1 по `Reconciled.show_owner`; D2 показывает несовпадение в ленте.

## Пульт

`GET/POST /console/api/inbox/owner-actions`, `POST /console/api/inbox/items/{id}/expected`.

Накат: `scripts/apply_migration.sh infra/migrations/092_owner_actions.sql`.

## Имена в коде

`OwnerAction` — запись журнала; `Reconciled` — исход сверки (`reaction`, `owner_action_id`, `show_owner`);
`find_match` и `classify` — поиск совпавшего действия и исход сверки; `clean_params`, `clean_identity`,
`MAX_PARAMS`, `SYSTEMS`, `ACTIONS` — проверка значений; `Notice`, `notice`, `reconcile` (модуль `security`) —
разбор письма и решение живого маршрута; `NotSecurityAlert` — отказ «Это ожидаемо»; `WINDOW` — окно 30 минут; `RULE` и
`RETRO_SOURCE` — метки решения и источника. Ручки пульта: `get_owner_actions`, `post_owner_action`,
`mark_expected`.
