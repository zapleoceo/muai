# Управление AIbroker в окне Брокера

[Изменения пульта в PR #211](https://github.com/zapleoceo/muai/pull/211) · Chromium · 16 декабря 2026

Снимки сделаны на изолированном стенде. Данные, операции и учётные записи тестовые.
В браузере открыты штатные формы AIbroker. В тесте менялся бюджет, выключался и снова включался тестовый ключ, запускался и отменялся вход в подписку без подключения внешнего сервиса. Применялся фильтр журнала. Для отображения аудита на локальном стенде использован адаптер записи SQLite. Сохранение в PostgreSQL проверяется отдельно на CI.

| Экран | Телефон 375 | Десктоп 1280 | Узкое окно 320 |
|---|---|---|---|
| Проекты и лимиты | [375](375-admin-projects.png) | [1280](1280-admin-projects.png) | [320](320-admin-projects.png) |
| Изменение дневного лимита | [375](375-admin-form.png) | [1280](1280-admin-form.png) | [320](320-admin-form.png) |
| Провайдеры | [375](375-admin-providers.png) | [1280](1280-admin-providers.png) | [320](320-admin-providers.png) |
| Форма редактирования ключа | [375](375-admin-key.png) | [1280](1280-admin-key.png) | [320](320-admin-key.png) |
| Отмена тестового входа в подписку | [375](375-admin-subscriptions.png) | [1280](1280-admin-subscriptions.png) | [320](320-admin-subscriptions.png) |
| История запросов | [375](375-admin-requests.png) | [1280](1280-admin-requests.png) | [320](320-admin-requests.png) |
| Журнал аудита | [375](375-admin-audit.png) | [1280](1280-admin-audit.png) | [320](320-admin-audit.png) |
| Фильтр изменений бюджета | [375](375-admin-filter.png) | [1280](1280-admin-filter.png) | [320](320-admin-filter.png) |
| Настройки | [375](375-admin-settings.png) | [1280](1280-admin-settings.png) | [320](320-admin-settings.png) |
| Неясные холды | [375](375-admin-holds.png) | [1280](1280-admin-holds.png) | [320](320-admin-holds.png) |
| Обзор | [375](375-admin-overview.png) | [1280](1280-admin-overview.png) | [320](320-admin-overview.png) |

## Проекты и лимиты

![Проекты на десктопе](1280-admin-projects.png)

## Формы на телефоне

![Бюджет](375-admin-form.png) ![Ключ](375-admin-key.png)
