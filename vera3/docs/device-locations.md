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

## Свойства

- Сбор по устройству выключен (`enabled = false`), пока владелец не включит: до этого приём отвечает 403.
- Отзыв одного устройства (`revoked_at`) другие не затрагивает.
- Повтор точки `(device_id, ts)` историю не удваивает (первичный ключ, `ON CONFLICT DO NOTHING`).
- Маршрутов чтения нет: бюджет, модели и другие агенты точек не видят.
- Срок хранения по умолчанию 90 дней (`retention_days`); очистка по сроку и карта в пульте — отдельными шагами.
- Откат миграции: `DROP TABLE device_locations, device_tokens`.

Проверка — только вымышленные координаты: `tests/unit/test_gateway_locations.py`.

## Карта и история в пульте

Страница `/locations` (`dashboard/locations_routes.py`, `locations_page`) — только владельцу: без сессии редирект на `/login`,
данные до проверки не читаются. `device_rows` отдаёт устройства с последней точкой, `day_points` — точки за сутки
(`dashboard/locations_repo.py`). `locations_body` и `track_svg` (`dashboard/locations_view.py`) рисуют карточки
и схему маршрута SVG в рамке точек. Внешних карт и тайлов нет: координаты не уходят третьим лицам. Это схема,
не географическая карта; подложку добавим только по решению владельца.

