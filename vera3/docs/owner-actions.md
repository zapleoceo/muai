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

## Пульт

`GET/POST /console/api/inbox/owner-actions`, `POST /console/api/inbox/items/{id}/expected`.

Накат: `scripts/apply_migration.sh infra/migrations/092_owner_actions.sql`.
