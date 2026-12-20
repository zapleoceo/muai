# Операционные разделы Брокера

Пульт показывает запросы всех проектов, попытки, аудит, неясные резервы и настройки
через `request_list`, `request_detail`, `request_queue`, `request_csv`,
`audit_list`, `holds_list` и `broker_settings`. Запросы и CSV используют одни
и те же фильтры и часовой пояс браузера. Сервер Пульта читает данные из Брокера ключом управления с областью
`observability:read`. Доступ к результатам определяет сессия владельца Пульта.

«Проекты» сохраняют прежнюю форму лимитов и добавляют список с управлением.
`project_options` и `project_detail` читают доступные параметры. `project_create`,
`project_edit`, `project_agent`, `project_rotate` и `project_delete` выполняют операции
через область `projects:manage` с проверкой источника запроса. Новый ключ выдаётся
в ответе создания или замены без кэширования и показывается отдельной квитанцией.

«Провайдеры» показывает состояние ключей и их квоты. `providers`,
`add_provider_key`, `edit_provider_key`, `test_provider_key` и `delete_provider_key`
используют область `providers:manage`. Текущее значение ключа не выдаётся интерфейсу.

«Подписки» показывает состояние учётных записей Codex и Claude. `subscriptions`,
`subscription_login`, `start_subscription_login`, `submit_subscription_code`
и `cancel_subscription_login` используют `subscriptions:manage` и существующую
процедуру входа Брокера. Обновления статуса идут только при открытой карточке.

Конструктор цепочек передаёт `follow_latest` для подписочного шага, если оно задано.
Семейство, доступность аккаунта и политика списаний проверяются Брокером.
