# Проверка длинного текста: передача PM

Карточка: [убрать пределы длины текста](https://my.zapleo.com/#task:main:muai-remove-text-length-limits-20261230).
Проект muai (vera); роль broker-codex; прогон 705047. Базовая версия по истории карточки:
`4be89ca45ee0`. Коммита выпуска в этом прогоне нет. Идентификатор рабочего набора
без этого отчёта: SHA-256 `17597c1f03b9982f6fa8ba43024a5da9994ced3b1ff9cfc981b7b091be270b3f`; перечень хешей — `$TMP/text-limits-files.sha256`.
Точная версия модели и расход токенов не измерены.

## Сверка цели и источников

Прочитаны правила проекта, конвенции, порядок миграций, справочник доступов,
карточка с её историей и открытый реестр Офиса. История подтверждает поручение
Дмитрия от 30 декабря и отказ из-за ограничения следующего шага до 2000 знаков.
В 22 открытых карточках отдельного дубля этого поручения не найдено. Связывание
возможных исторических дублей и запись этого отчёта остаются за PM: запись в Офис
данному прогону запрещена. Другие проекты не изменялись.

## Сделано

- Перечисленные в поручении свободные поля карточек и сообщений, включая короткие
  и старые инструменты, вопросы, пояснения и результат владельцу, используют общий
  технический предел 200 000 знаков. Идентификаторы и имена сохранены.
- Пульт, Студия, конструктор агентов и правила проекта принимают длинный текст;
  ограничения ввода в соответствующих формах убраны. HTTP-приём не сокращает задание
  при переносе в карточку; транспортный предел 16 MiB проверяется при чтении потока.
- Убраны сокращения ТЗ PM, причины доработки, контекста вопроса PM, результатов
  предыдущего агента, собранных источников, события отдела и результата коннектора.
  Короткие списки показывают начало; чтение карточки и выдача исполнителю полные.
- [Миграция 159](../../infra/migrations/159_office_text_lengths.sql) снимает CHECK
  следующего шага. ORM приведён в соответствие. Других CHECK длины свободного текста
  в таблицах Комнаты и Студии не найдено; Студия хранит текст в JSONB.
  [Откат](../../infra/migrations/rollback/159_office_text_lengths.down.sql) сохраняет
  уже записанные длинные значения, возвращая прежний CHECK как NOT VALID.
- Исторические сокращённые карточки PM продолжают восстанавливаться из истории.
  Обновлены [контракт текста](../office-text-lengths.md), документация Комнаты,
  HTTP-приёма, Студии, PM и отдела, а также JSON-схема конструктора агентов.

## Проверки

Настоящие локальные MCP-вызовы проверяют создание через `task_open`, полное чтение
через `task_get`, получение через `task_next`, обновление и завершение с текстом
на 30 000 и 200 000 знаков. Проверяются полный заголовок, шаг, заметка и сообщение.
HTTP-тест передаёт экранированный Unicode этих размеров и проверяет полный шаг
в карточке и при захвате. Студия проверяется сохранением длинного промпта и
валидацией длинных правил, названия процесса и задания. Передача результата между
агентами, источников и чтения коннектора имеет отдельные тесты.

| Прогон | passed | failed | skipped | Состояние |
|---|---:|---:|---:|---|
| Первый MCP | 17 | 0 | 0 | Создание, чтение и выдача длинной карточки |
| Первый смежный | 364 | 3 | 1 | Исправлены устаревшие граничные ожидания и имя ключа в новом тесте |
| Изолированный повтор | 9 | 0 | 0 | HTTP, MCP, сообщения, Студия и исправленные сценарии |
| Расширенная регрессия | 532 | 2 | 1 | Два ожидания прежней обрезки до 2000 исправлены; повтор ниже |
| Дополнительная регрессия | 227 | 2 | 0 | Исправлена проверка чтения в новом тесте Студии; повтор ниже |
| Локальная приёмка | 7 | 0 | 1 | Все выбранные проверки пройдены; Postgres отсутствует |

Все ранее упавшие сценарии прошли в последующих проверках. Числа прогонов не складываются: часть тестов повторялась.

Postgres отсутствует. Пропущен [тест миграции и отката](../../tests/integration/test_office_text_lengths_pg.py);
он должен пройти в CI на Postgres. Локальный skip не подтверждает накат.
Зависимости не устанавливались. Ruff 0.7.4 с набором правил CI проходит. Vulture в окружении отсутствует; его проверка остаётся за CI.
Синтаксис 10 изменённых файлов JavaScript проверен Node. Визуальный браузерный
прогон не выполнялся. Полный набор проекта и независимая приёмка остаются за CI и проверяющим.

Все команды запускались из корня проекта с локальными исходниками:

```sh
export PYTHONPATH="$(find "$PWD/vera3/services" -type d -name src | paste -sd:):$PWD/vera3/shared:$PWD/vera3/scripts"
```

Команда расширенной регрессии:

```sh
/opt/aibroker-test-envs/muai/cf9fa085572a2a94/venv/bin/python -m pytest -p no:cacheprovider --asyncio-mode=auto \
vera3/tests/unit/test_short_tools.py \
vera3/tests/unit/test_office_http.py \
vera3/tests/unit/test_studio.py \
vera3/tests/unit/test_studio_team.py \
vera3/tests/unit/test_studio_run_recovery.py \
vera3/tests/unit/test_department_memory.py \
vera3/tests/unit/test_department_reads.py \
vera3/tests/unit/test_department_factories.py \
vera3/tests/unit/test_department_roles.py \
vera3/tests/unit/test_department_listener.py \
vera3/tests/unit/test_agent_builder.py \
vera3/tests/unit/test_agent_builder_api.py \
vera3/tests/unit/test_console_agent_prompts.py \
vera3/tests/unit/test_console_api.py \
vera3/tests/unit/test_console_task_notes.py \
vera3/tests/unit/test_project_rules.py \
vera3/tests/unit/test_office_project_profiles.py \
vera3/tests/unit/test_room_queue.py \
vera3/tests/unit/test_room_questions.py \
vera3/tests/unit/test_room_owner_pause.py \
vera3/tests/unit/test_room_recover_start.py \
vera3/tests/unit/test_room_tracker_progress.py \
vera3/tests/unit/test_room_inbox_event.py \
vera3/tests/unit/test_outbound_modules.py \
vera3/tests/unit/test_outbound_sends.py \
vera3/tests/unit/test_console_outbound.py \
vera3/tests/unit/test_pm_improvements.py \
vera3/tests/unit/test_office_auto_release.py \
vera3/tests/unit/test_office_broker_ci.py \
vera3/tests/integration/test_office_text_lengths_pg.py
```

Команда дополнительной регрессии:

```sh
/opt/aibroker-test-envs/muai/cf9fa085572a2a94/venv/bin/python -m pytest -p no:cacheprovider --asyncio-mode=auto \
vera3/tests/unit/test_pm_improvements.py \
vera3/tests/unit/test_pm_blocks.py \
vera3/tests/unit/test_pm_owner_text.py \
vera3/tests/unit/test_full_brief.py \
vera3/tests/unit/test_console_queue_search.py \
vera3/tests/unit/test_office_broker_retry.py \
vera3/tests/unit/test_studio.py::test_long_studio_text_survives_validation_and_storage \
vera3/tests/unit/test_pm_engine.py::test_a_long_brief_in_a_code_fence_is_issued_whole_at_once \
vera3/tests/unit/test_voice_help_attest.py \
vera3/tests/unit/test_office_attested_access.py \
vera3/tests/unit/test_office_closure_report.py
```

Команда локальной приёмки:

```sh
/opt/aibroker-test-envs/muai/cf9fa085572a2a94/venv/bin/python -m pytest -p no:cacheprovider --asyncio-mode=auto \
vera3/tests/unit/test_studio.py::test_long_studio_text_survives_validation_and_storage \
vera3/tests/unit/test_mcp_room_tools.py::test_closure_attestation_route_auth_validation_and_no_push \
vera3/tests/unit/test_short_tools.py::test_long_task_text_survives_open_get_and_pickup \
vera3/tests/unit/test_office_http.py::test_long_unicode_body_reaches_the_executor_whole \
vera3/tests/integration/test_office_text_lengths_pg.py
```

Сырые журналы находятся только в `$TMP`: `text-limits-first.log`,
`text-limits-suite.log`, `text-limits-focused.log`, `text-limits-regression.log`,
`text-limits-final.log`, `text-limits-acceptance.log`, `text-limits-ruff.log`, `text-limits-migration.log`.
В репозитории сохраняется этот итог, а не сырые журналы тестов.

## Оставшиеся шаги PM

1. Передать этот результат в исходную карточку. Не отмечать выпуск проверенным и не
   закрывать карточку по локальным тестам. Начало прогона по журналу Офиса:
   30.12.2026 14:26:45 UTC. Локальный результат готов: 30.12.2026 14:53:38 UTC;
   интервал от старта брокера: 26 мин 53 с. Это не время выпуска.
2. Брокеру отправить итоговые файлы штатным способом. Git, коммиты, ветки и PR в этом
   прогоне не использовались. Изменений `.github` нет; патчи для неё не требуются.
3. Проверяющему провести независимую приёмку и получить зелёные docs, quality, tests,
   включая Postgres и проверку цепочки миграций. Сверить точную версию выпуска.
4. Оператору проверить накат миграции, состояние MCP и Пульта и синтетическую
   карточку на 30 000 знаков через рабочие `task_open`, `task_get` и выдачу исполнителю.
   До этого фактический production-результат и версия выпуска неизвестны.

Координатору: передайте оператору выпуска запрос по
[справочнику доступов muai](../office-access-library.md#muai).
Проект: muai. Роль: PM / оператор выпуска. Операция: публикация результата брокером,
CI с Postgres, независимая приёмка и проверка рабочего выпуска. Среда: репозиторий
muai, GitHub Actions, production Vera и её Postgres. Срок: ближайший штатный выпуск
этой карточки, до её закрытия. Продолжение без выдачи доступа прогону: оператор
выполняет эти действия и возвращает точную версию и факты проверок в карточку.
Секреты не нужны.

## Рекомендации отдельно от сделанного

В отдельном формате обзора архитектуры остаются ограничения полей 88 знаками и
подписи Telegram; у пересказа вопроса владельцу остаются 80/900 знаков. Это не поля
карточки или сообщения Комнаты. Если PM включает эти специализированные публикации
в общий объём поручения, их надо продолжить в этой же карточке вместе с изменением
доставки: простое снятие проверки может превысить предел платформы. Они данным
набором не изменены. Ограничения имён, идентификаторов и числа элементов сохранены.

## Текст владельцу после проверки выпуска

В Офисе и Студии длинные задания сохраняются целиком и передаются исполнителю без
потери контекста. Полный текст можно открыть в карточке; короткие списки показывают
только начало.
