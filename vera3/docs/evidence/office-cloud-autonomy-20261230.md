# Проверка автономности Офиса · muai-office-cloud-autonomy-e2e-20261230

Проект muai, роль broker-codex. Контрольная точка 29 декабря 2026 г., 20:20 UTC.
В рабочем дереве проверялись существующие механизмы. Изменений исполняемого кода нет.

## Локальные доказательства

Сохранённый исходный журнал /tmp/muai-autonomy-20261230-baseline.log
подтверждает 17 passed, 0 failed, 19 skipped за 17,01 с. Точный состав
восстановлен из журнала. Команда повторной проверки из корня проекта:

```sh
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$PWD:$PWD/vera3" /opt/aibroker-test-envs/muai/cf9fa085572a2a94/venv/bin/python -m pytest -p no:cacheprovider -q vera3/tests/unit/test_office_release_retry.py vera3/tests/unit/test_room_lease_identity.py vera3/tests/integration/test_room_lease_identity_pg.py
```

Повтор завершился с кодом 0: 17 passed, 0 failed, 19 skipped за 20,84 с.
Журнал /tmp/muai-autonomy-verify.log. В этот прогон входит тест, ранее
остановившийся при создании базы.

Отдельный расширенный прогон:

```sh
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$PWD:$PWD/vera3" /opt/aibroker-test-envs/muai/cf9fa085572a2a94/venv/bin/python -m pytest -p no:cacheprovider -q vera3/tests/unit/test_office_self_pickup*.py vera3/tests/unit/test_room_lease_identity.py vera3/tests/integration/test_room_lease_identity_pg.py vera3/tests/integration/test_office_broker_*_pg.py
```

35 passed, 0 failed, 41 skipped, 1 setup error за 30,97 с.
В /tmp закончилось место при записи временной SQLite-базы для
test_takeover_and_canary_through_tools. Журнал /tmp/muai-autonomy.Kp8HGf.
Изолированный дополнительный прогон без итоговой строки (код выхода 120)
не засчитан. Для повторной проверки освобождены временные тестовые базы
расширенного прогона. PostgreSQL в локальной среде отсутствует.

## Зависимость и приёмка

[PR #1347](https://github.com/zapleoceo/muai/pull/1347) привязан к
muai-cloud-executors-auto-pickup-20261230. Состояние open, merged=false,
head db78294b3530490dba0af04d52085a2d91d2df20.
[Запуск CI 52600778086](https://github.com/zapleoceo/muai/actions/runs/52600778086)
отменён. docs и image-plan прошли, test, test-part-2 и deploy отменены,
full-after-merge пропущен. Причина отмены не установлена. Это версия
зависимости; подтверждённой версии выпуска по текущей карточке нет.

## Передача координатору

История исходной карточки и матрица §33687 требуют чтения в Офисе.
Инструмент чтения истории потребовал одобрения, недоступного в этой сессии.
Поиск точного идентификатора карточки в заголовках и описаниях PR muai
не вернул совпадений. Принадлежность прежнего PR и наличие дублей не установлены.

Просьба координатору muai передать владельцу ресурса запрос для broker-codex
на чтение §33687 и истории и запись результата в исходную карточку Офиса
на время этой приёмки. Вариант без выдачи доступа — PM сверяет матрицу
и дубли по истории, прикладывает этот отчёт через исполнителя Офиса.
Для 19 PG требуется результат штатного CI на проверяемом SHA.
После готовности #1347 оператор выпуска фиксирует короткие проверки, SHA
выкладки, времена старта и готовности, полный фоновый прогон и результат
повторного чтения одной облачной карточки, пройденной без ноутбуков.
Живые аренды не трогали, облачный запуск и повторную отправку не инициировали.
