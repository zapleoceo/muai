# Приёмка архитектурного обзора Студии

Карточка `muai-six-hour-architect-review-agent-20261230`, проект muai, доработка №1.
Основание — текст поручения Дмитрия и уточнения §33541 из задания. Предыдущий
run 703596 указан в карточке. Проверка исходников подтвердила его вывод:
сравнение ревизий в планировщике разрешало второй запуск того же процесса.

## Регрессия и локальная версия

До изменения планировщика четыре сценария одного регрессионного теста завершились
ошибкой. В каждом после тика в БД было два запуска вместо одного. Проверены
queued, sending, running и review. После исправления незавершённый запуск
занимает процесс до своего завершения. Пропущенный слот продвигается.
Два конкурентных тика затем создают один запуск следующей редакции.

Команда воспроизведения на исходном планировщике:

```sh
export PYTHONDONTWRITEBYTECODE=1
export PYTHONPATH="$PWD/vera3/shared:$PWD/vera3/services/dashboard/src:$PWD/vera3/tests"
PY=/opt/aibroker-test-envs/muai/ecbe54a7991dae0f/venv/bin/python
"$PY" -m pytest -p no:cacheprovider vera3/tests/unit/test_studio_team.py -k waits_for_previous_revision
```

Первый результат — 0 passed, 4 failed, 0 skipped, 16 deselected.
Сырой лог на исполнителе — `/tmp/muai-architect-before.log`.

Итоговая команда из корня проекта с тем же окружением:

```sh
"$PY" -m pytest -p no:cacheprovider -rs --basetemp=.architect-verification \
  vera3/tests/unit/test_studio_team.py vera3/tests/unit/test_department_plan_runs.py \
  vera3/tests/integration/test_studio_items_pg.py vera3/tests/unit/test_studio.py \
  vera3/tests/unit/test_console_browser.py \
  -k 'not test_console_browser or test_architect_preset_uses_common_schedule_editor'
```

Проверки на SQLite и тестовом Брокере используют обычные API сохранения и
запуска плана. Проверяются смена модели между запусками, отказ HTTP 429,
терминальный ответ quota_exhausted, ограничение инструментов правами
сотрудника и режимом чтения. Фактические ответы двух поставщиков в этих
тестах не запрашиваются. Проверки синтаксиса flows.js и ruff 0.7.4 I001 прошли.

## Передача координатору и оператору выпуска

- В исходной карточке приложить итог команды, версию поставки брокера и ссылку на CI.
  Историю и дубли сверить через PM. Вызов Офиса для чтения карточки получил
  «MCP tool call requires approval, but approval policy is never». Номер дубля и
  идентификатор прошлой поставки в полученных сведениях отсутствуют.
- Ресурс — muai, GitHub Actions и производственная Студия. Роль — штатный оператор
  выпуска. Операция — проверить CI, развёрнутую ревизию, состояние планировщика
  и открыть общий редактор. Срок — в ходе приёмки этой поставки, до закрытия карточки.
  Координатору передать запрос владельцу ресурса. Дополнительные права агенту
  или доступ к чужим проектам для этой проверки не требуются.
- Проверить существующую матрицу выбранной роли, исключение IT STEP и отсутствие
  доступа на запись. Сохранить одну запись обзора, указать две доступные модели,
  включить шесть часов. На разрешённом тестовом источнике записать два номера
  заданий, фактические модели, токены, результат и ревизию. Проверить паузу и
  изменение промпта во время активного запуска.
- Для подтверждённой находки проверить обычный приём PM, связь с существующей
  карточкой или автоназначение. В режиме чтения сам обзор оставляет результат
  в журнале. Из него доступно создание задачи через штатную форму Офиса.
  Автоматическая передача находки из одиночного этапа чтения не реализована.
  Факт создания или назначения производственной задачи не подтверждён.
- Оперативный откат — поставить процесс на паузу. При необходимости остановить
  активный запуск отдельно. Откат приложения выполняет оператор штатным выпуском
  предыдущей версии. Схема БД не менялась.

## Итоговая проверка

**75 passed, 0 failed, 3 skipped** за 99,42 с. Два теста PostgreSQL требуют
изолированной базы в CI. Браузерный модуль пропущен целиком из-за отсутствия
Playwright. Сырой лог — `/tmp/muai-architect-verified.log`.
Автоназначение на реальной находке и версия production остаются на приёмке.
Для прямой передачи из департамента адаптер `office.create_task` в этом
дереве допускает только Vera, Office и AIbroker. Координатору до закрытия
уточнить у PM разрешённый маршрут для muai в рамках существующей матрицы;
подстановка другого проекта нарушит границу поручения.

Контрольная сумма исходников, тестов и руководства (без этой записки) —
`24b229b37e7f9f9ffde32abefb8eed1caed82ee325e0eff7f475b1bd50e8e0eb`.
Для воспроизведения запустить из корня:

```sh
sha256sum \
  vera3/docs/vera-studio.md \
  vera3/services/dashboard/src/dashboard/console/department/decision.py \
  vera3/services/dashboard/src/dashboard/console/department/plan_runs.py \
  vera3/services/dashboard/src/dashboard/console/department/worker.py \
  vera3/services/dashboard/src/dashboard/console/static/js/views/flows.js \
  vera3/services/dashboard/src/dashboard/console/studio_broker.py \
  vera3/services/dashboard/src/dashboard/console/studio_team/api.py \
  vera3/services/dashboard/src/dashboard/console/studio_team/catalog.py \
  vera3/services/dashboard/src/dashboard/console/studio_team/engine.py \
  vera3/services/dashboard/src/dashboard/console/studio_team/plans.py \
  vera3/services/dashboard/src/dashboard/console/studio_team/repo.py \
  vera3/services/dashboard/src/dashboard/console/studio_team/scheduler.py \
  vera3/services/dashboard/src/dashboard/console/studio_team/state.py \
  vera3/tests/unit/test_console_browser.py \
  vera3/tests/unit/test_department_plan_runs.py \
  vera3/tests/unit/test_studio_team.py | sha256sum
```
