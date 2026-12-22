# Локации устройств владельца

Сбор точек с устройств владельца (OwnTracks на телефоне, Vera Listener, будущий трекер скутера).
Миграция 088 (номер предварительный, сверяется с очередью muai). Доступ к точкам — только владельцу.

## Приём

`gateway/locations.py`:

- `POST /v1/location/owntracks` (`owntracks`) — HTTP-режим OwnTracks, Basic-авторизация: логин — `device_id`,
  пароль — токен устройства. `parse_basic` разбирает заголовок, `authenticate` сверяет `hash_token(токен)`
  с хранимым sha256, `receive_point` принимает точку, `parse_owntracks` отбрасывает не-точки (`lwt`, waypoint)
  и неверные координаты.
- `POST /v1/location/devices` (`create_device`, `register_device`, модель `DeviceIn`) — регистрация устройства
  под `X-Internal-Secret`. Токен показывается один раз, в базе только хэш. Устройство создаётся выключенным.

Хранилище — протокол `LocationStore` (`get_device`, `create_device`, `add_point`), реализация `SqlLocationStore`
в `gateway/locations_repo.py`. Таблицы: `DeviceTokenRow` (`device_tokens`), `DeviceLocationRow` (`device_locations`)
в `vera_shared/db/models_locations.py`.

## Управление владельцем

Все маршруты под `X-Internal-Secret`, ответ 404 для неизвестного устройства (`owner_action`):

- `POST /v1/location/devices/{id}/enabled` (`set_enabled`, модель `EnabledIn`) — включить или выключить сбор.
- `POST /v1/location/devices/{id}/revoke` (`revoke_device`, в хранилище `revoke`) — отозвать допуск устройства.
- `DELETE /v1/location/devices/{id}/points` (`delete_points`) — удалить всю историю устройства.
- `POST /v1/location/purge` (`purge`, в хранилище `purge_expired`) — удалить точки старше `retention_days`;
  вызывается по расписанию.

## Подключение OwnTracks (инструкция владельцу)

1. Токен устройства выдаёт регистрация (`create_device`), он показывается один раз; в тексте и логах его нет.
2. В OwnTracks: режим HTTP, адрес `<адрес Веры>/v1/location/owntracks`, логин — идентификатор устройства,
   пароль — выданный токен.
3. Сбор начнётся только после включения устройства владельцем (`set_enabled`). До этого приём отвечает 403.

## Свойства

- Сбор по устройству выключен (`enabled = false`), пока владелец не включит: до этого приём отвечает 403.
- Отзыв одного устройства (`revoked_at`) другие не затрагивает.
- Повтор точки `(device_id, ts)` историю не удваивает (первичный ключ, `ON CONFLICT DO NOTHING`).
- Маршрутов чтения нет: бюджет, модели и другие агенты точек не видят.
- Срок хранения по умолчанию 90 дней (`retention_days`); очистка по сроку и карта в пульте — отдельными шагами.
- Откат миграции: `DROP TABLE device_locations, device_tokens`.

Проверка — только вымышленные координаты: `tests/unit/test_gateway_locations.py`.
