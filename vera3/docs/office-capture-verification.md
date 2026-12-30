# Проверка снятия локальных ограничений Офиса и Студии

Карточка: [Снятие квоты и отказов захвата](https://my.zapleo.com/#task:main:muai-drop-own-quota-and-capture-gates-20261230).
Проект: muai. Исполнитель: broker-codex, модель GPT-6; замеров токенов нет.
Версия файлов: `capture-gates-20261230.1`. Исходная версия рабочего каталога по журналу Брокера:
`dbcccec5e1a3`; указанная в задании `f47524017` не является версией этого каталога.
Начало прогона по журналу: 30.12.2026 10:51:27 UTC. Успешный локальный контроль подтверждён
30.12.2026 11:43:19 UTC; интервал от начала — 51 минута 52 секунды.
SHA итогового коммита и выпуска назначит Брокер; квитанции публикации и отправки в Офис из этого прогона нет.

## Реализовано

- Удалены собственный запас подписки 5 %, прогноз расхода и связанная настройка.
  Они больше не участвуют в очереди, оферах, явном захвате, передаче, повторном запуске,
  подборе PM и выборе между серверным и облачным исполнителем. Исчерпание сообщает Брокер;
  карточка остаётся доступной следующему исполнителю. Устаревшие интервалы локального ожидания
  читаются и закрываются, новые такие интервалы не создаются.
- В исходной версии барьер уже не блокировал две карточки без файлов. Удалено оставшееся
  такое ограничение внутри пачки. Явно пересекающиеся пути сохраняют прежнюю сериализацию.
- Отсутствие рабочей оценки PM не отказывает в новой аренде. Подготовка оценки остаётся работой PM.
- В Студии удалены дневной лимит профиля, его форма и исключение, потолок 12 предварительных чтений
  и одного дополнительного круга. Старое сохранённое поле дневного лимита игнорируется без смены
  ревизии профиля. Предварительное чтение, распознавание неизменившихся данных и статистика запросов сохраняются.
- academy добавлена в умолчания самоподбора и автовыпуска в реестре и compose. Явная конфигурация
  сохраняет свой список, включая пустой: в production оператор должен дописать academy в существующие списки.
- Правило подписочных моделей сохранено. Ресурсные ограничения сервера, доступ, назначение владельца,
  вопросы владельцу, защита от повторной отправки и явно пересекающихся файлов сохраняются.
- Удалены модули локального расчёта расхода и их устаревшие тесты. Проверка ссылок на удалённые
  имена в документации учитывает оставшиеся определения в других модулях и отличает ссылки на код
  от обычных слов; это нужно для удаления прежних проверок без ложного падения CI.

Изменены общий код Офиса в `vera3/shared/vera_shared`, серверная и клиентская части Студии,
уведомления бота, `vera3/infra/docker-compose.yml`, проверка документации и соответствующие тесты.
Изменений в `.github` нет. Работы с git, коммитов, веток, PR и выкладки из этого прогона не было.

## Проверки

| Прогон | passed | failed | skipped | Журнал в `$TMP` |
|---|---:|---:|---:|---|
| Основной, промежуточная версия | 1068 | 28 | 34 | `capture-tests-2.log` |
| Контроль исправлений и новых сценариев | 379 | 0 | 34 | `capture-final.log`, `capture-final.xml` |
| Дополнительные потребители, до исправления ожиданий | 87 | 2 | 0 | `capture-consumers.log` |
| Контроль потребителей после исправлений | 10 | 0 | 0 | `capture-consumers-verified.log` |
| Проверка документации и попытка браузерной проверки | 5 | 0 | 1 | `capture-browser-tests.log` |

Два итоговых контрольных прогона охватывают 389 разных тестов, ошибок нет.
34 пропуска относятся к Postgres; один отдельный пропуск браузерного модуля — к отсутствию Playwright.
Промежуточные падения не скрыты: исправлены оставшийся потребитель удалённой проверки PM,
ожидания прежней квоты/лимитов, реестр настроек и зависимость теста восстановления ТЗ от короткого срока офера.
Ранние отладочные прогоны сохраняются отдельно и не считаются результатом текущей версии.

Ruff 0.7.4 с набором CI (`E,F,W,I,B,UP,SIM,C4,RET,RUF006,DTZ003`, исключения `E501,E402,B008`) — успешно.
Синтаксис четырёх изменённых модулей JavaScript проверен Node; синтаксис shell-проверки документации — Bash.
Проверка ссылок на удалённые символы выполнена без команд git — её исполняемая часть и регрессионные тесты проходят.
Полные гейты CI и независимое ревью exact SHA остаются шагами выпуска.

Исходники рабочего каталога задавались явно:

```sh
capture_python_path="$(pwd)/vera3/shared:$(pwd)/vera3/scripts:$(pwd)/vera3/tests:$(pwd)/vera3/tests/unit"
for capture_src in vera3/services/*/src; do
  capture_python_path="$capture_python_path:$(pwd)/$capture_src"
done
export PYTHONPATH="$capture_python_path"
```

Интерпретатор: `/opt/aibroker-test-envs/muai/cf9fa085572a2a94/venv/bin/python`.
Везде pytest запускался с `-p no:cacheprovider`. Не суммировать строки таблицы: часть тестов повторяется.


Точная команда основного прогона — `sh "$TMP/run-capture-tests.sh"`; скрипт сохранён рядом с журналом.
Он задаёт приведённый выше `PYTHONPATH` и вызывает указанный интерпретатор с
`-m pytest -p no:cacheprovider -q` для следующих файлов:

```text
vera3/tests/unit/test_room_claim_gate.py
vera3/tests/unit/test_office_file_barrier.py
vera3/tests/unit/test_office_batches.py
vera3/tests/unit/test_office_batch_queue.py
vera3/tests/unit/test_office_batch_delivery.py
vera3/tests/unit/test_office_batch_capacity.py
vera3/tests/unit/test_studio_team.py
vera3/tests/unit/test_department_economy.py
vera3/tests/unit/test_department_plan_runs.py
vera3/tests/unit/test_pm_model_routing.py
vera3/tests/unit/test_office_broker_scale.py
vera3/tests/unit/test_office_broker_quota.py
vera3/tests/unit/test_office_cloud_pickup.py
vera3/tests/unit/test_office_self_pickup_broker.py
vera3/tests/unit/test_office_quota_waits.py
vera3/tests/unit/test_bot_office_waiting.py
vera3/tests/unit/test_pm_project_access.py
vera3/tests/unit/test_office_broker_model.py
vera3/tests/unit/test_pm_canary_delivery.py
vera3/tests/unit/test_flags_registry.py
vera3/tests/unit/test_compose_office_env.py
vera3/tests/unit/test_office_self_pickup.py
vera3/tests/unit/test_office_auto_release.py
vera3/tests/unit/test_room_release_wait.py
vera3/tests/unit/test_room_claim_refusals.py
vera3/tests/unit/test_office_ci_incident_close.py
vera3/tests/unit/test_pm_architecture_admission.py
vera3/tests/unit/test_pm_complexity.py
vera3/tests/integration/test_office_file_barrier_pg.py
vera3/tests/integration/test_office_batches_pg.py
vera3/tests/integration/test_office_broker_admission_pg.py
vera3/tests/integration/test_office_cloud_pickup_pg.py
```

Воспроизведение итогового контрольного прогона после установки приведённого выше `PYTHONPATH`:

```sh
cat > "$TMP/capture-final-tests.txt" <<'CASES'
vera3/tests/unit/test_office_broker_scale.py
vera3/tests/unit/test_flags_registry.py
vera3/tests/unit/test_compose_office_env.py
vera3/tests/unit/test_pm_canary_delivery.py
vera3/tests/unit/test_office_quota_waits.py
vera3/tests/unit/test_studio_import.py
vera3/tests/unit/test_docs_namesync_removed.py
vera3/tests/unit/test_office_broker_split.py
vera3/tests/unit/test_office_batch_delivery.py::test_a_card_taken_beside_the_batch_waits_for_it
vera3/tests/unit/test_office_batch_delivery.py::test_cards_without_files_are_not_serialized
vera3/tests/unit/test_department_plan_runs.py::test_legacy_daily_limit_does_not_stop_a_scheduled_run
vera3/tests/unit/test_department_plan_runs.py::test_legacy_limit_is_ignored_and_changed_rights_switch_the_plan_off
vera3/tests/unit/test_pm_model_routing.py::test_a_card_of_every_complexity_gets_an_executor
vera3/tests/unit/test_pm_model_routing.py::test_a_complex_card_prefers_its_family_without_a_quota_requirement
vera3/tests/unit/test_pm_model_routing.py::test_sim_wait_mentions_auto_retry_once_and_keeps_the_actual_shortage
vera3/tests/unit/test_pm_model_routing.py::test_a_self_pickup_follows_the_same_order
vera3/tests/unit/test_office_self_pickup.py::test_switch_leaves_one_path_per_project
vera3/tests/unit/test_office_auto_release.py::test_empty_switch_touches_neither_the_base_nor_github
vera3/tests/unit/test_room_claim_gate.py::test_pending_pm_estimate_does_not_refuse_a_new_lease
vera3/tests/unit/test_department_economy.py::test_prefetch_has_no_twelve_read_cap
vera3/tests/unit/test_department_economy.py::test_multiple_extra_rounds_are_allowed
vera3/tests/unit/test_studio_team.py::test_legacy_daily_cap_does_not_stop_sends
vera3/tests/unit/test_studio_team.py::test_parallel_sends_keep_ticket_idempotency_without_daily_cap
vera3/tests/unit/test_office_auto_release.py::test_academy_is_enabled_by_default_and_explicit_configuration_wins
vera3/tests/integration/test_office_file_barrier_pg.py
vera3/tests/integration/test_office_batches_pg.py
vera3/tests/integration/test_office_broker_admission_pg.py
vera3/tests/integration/test_office_cloud_pickup_pg.py
CASES
/opt/aibroker-test-envs/muai/cf9fa085572a2a94/venv/bin/python -m pytest -p no:cacheprovider -q \
  --junitxml="$TMP/capture-final.xml" $(cat "$TMP/capture-final-tests.txt")
```

Точная команда итоговой проверки потребителей:

```sh
/opt/aibroker-test-envs/muai/cf9fa085572a2a94/venv/bin/python -m pytest -p no:cacheprovider -q \
  vera3/tests/unit/test_office_broker_scale_log.py \
  vera3/tests/unit/test_office_broker_retry.py::test_the_next_run_after_a_return_gets_the_whole_brief \
  vera3/tests/unit/test_office_broker_admission.py::test_broker_quota_refusal_leaves_the_card_for_another_executor
```

Дополнительный полный прогон потребителей: тот же интерпретатор и ключи pytest для файлов
`test_office_broker_admission.py`, `test_office_broker_scale_log.py`, `test_office_broker_executor.py`,
`test_office_broker_retry.py` в `vera3/tests/unit/`.
Браузерная попытка: тот же интерпретатор и ключи pytest для
`vera3/tests/unit/test_console_studio_policy_browser.py` и `vera3/tests/unit/test_docs_namesync_removed.py`.

Сырые журналы остаются только в `$TMP`: `capture-tests-1.log`, `capture-tests-2.log`,
`capture-final.log`, `capture-final.xml`, `capture-consumers.log`, `capture-consumers-final.log`,
`capture-consumers-verified.log`, `capture-retry-final.log`, `capture-browser-tests.log`,
`capture-support-tests.log`, `capture-ruff-final.log`, `capture-docs-names.log`.
В репозитории сырых журналов нет. Браузерные проверки требуют Playwright, которого здесь нет;
Postgres здесь тоже отсутствует. Пропущенные проверки должны пройти в CI, это не локальное доказательство их успеха.

## Передача PM и приёмка выпуска

Запись в Офис из прогона запрещена. Исполнителю Офиса перенести этот отчёт и итоговые числа
в исходную карточку, приложить новый SHA Брокера, результаты независимого ревью и CI.
Точного дубля по просмотренному реестру не установлено. Связать через PM с
[прежней карточкой масштабирования серверных исполнителей](https://my.zapleo.com/#task:main:muai-pm-dynamic-server-capacity-20261223)
как изменением прежней политики расхода, а не новым внедрением пула.
[Карточка восстановления оценки PM](https://my.zapleo.com/#task:main:muai-pm-estimate-manual-assignee-recovery-20261230)
решает отдельную задачу подготовки оценки; не закрывать её как дубль автоматически.

Связать зависимость с [исследованием academy v3](https://my.zapleo.com/#task:main:academy-product-research-v3-20261230):
в истории подтверждён [PR academy 23](https://github.com/zapleoceo/academy/pull/23), для которого выпуск не был передан.
30.12 в 11:02 UTC карточку принял другой исполнитель; его действующую аренду не менять.
Добавление academy в настройки не подтверждает выпуск этого PR или продуктовую приёмку.

Запрос оператору через координатора по [справочнику доступов muai](office-access-library.md#muai):

| Поле | Запрос |
|---|---|
| Проект | muai |
| Роль | оператор выпуска и проверки production |
| Ресурсы | CI muai, сервисы Офиса/Студии в `/var/www/vera3/infra`, таблица `room_task_events` рабочей БД vera |
| Операция | выпустить точный коммит Брокера после ревью и зелёного CI, сверить версию всех потребителей общего кода, эффективные настройки и агрегаты событий |
| Среда | production Hetzner, существующий авторизованный путь оператора; без передачи секретов |
| Срок | проверка версии сразу после выкладки; итог наблюдения через 24 часа после неё |
| Продолжение без нового доступа | оператор возвращает в эту карточку SHA, время выкладки, состояние сервисов, только два списка проектов и счётчики отказов |

Координатору передать запрос владельцу ресурса или назначенному оператору. Справочник сам прав не выдаёт.
Не выдавать локальный результат за выпуск: новая версия ещё не опубликована этим прогоном.

После выкладки:

1. Зафиксировать точный SHA и время полной выкладки Офиса/Студии/бота. Сверить работающие сервисы,
   успешные CI с Postgres и браузером. Сохранить квитанции в этой карточке.
2. Сверить эффективные `OFFICE_SELF_PICKUP` и `OFFICE_AUTO_RELEASE`: сохранить прежние проекты и дописать academy.
   Не выгружать `.env`. Отдельно проверить передачу выпуска academy с её текущим исполнителем.
3. Проверить захват без оценки, две карточки без файлов, ожидание при явном пересечении путей,
   работу Студии сверх прежних потолков и переход карточки следующему исполнителю после отказа Брокера.
4. Через 24 часа снять счётчики ниже. Нужны нули по трём удалённым причинам и фактические захваты
   за этот интервал. Допустимые отказы из-за явно пересекающихся файлов не считать нарушением.
   Если работы не было, нулевые счётчики сами по себе приёмку не доказывают.

Ниже — запрос для оператора, здесь он не выполнялся. `deployed_at` — зафиксированное время
полной выкладки в UTC; интервал ровно 24 часа, не скользящие последние сутки:

```sql
SELECT
  count(*) FILTER (WHERE kind = 'claimed') AS claims,
  count(*) FILTER (
    WHERE data->>'action' IN ('no_quota', 'claim_refused')
      AND (data->>'reason' LIKE 'no_quota:%'
           OR data->>'waits' = 'true'
           OR text ILIKE '%запаса подписки 5%')
  ) AS local_quota_refusals,
  count(*) FILTER (
    WHERE data->>'action' = 'claim_refused'
      AND data->>'reason' LIKE 'files_busy:%'
      AND (data->>'reason' ILIKE '%без файлов%'
           OR data->>'reason' ILIKE '%не указаны файлы%')
  ) AS unnamed_files_refusals,
  count(*) FILTER (
    WHERE data->>'action' = 'claim_refused'
      AND data->>'reason' LIKE 'pm_estimate_pending:%'
  ) AS missing_estimate_refusals
FROM room_task_events
WHERE room = 'main'
  AND at >= :'deployed_at'::timestamp
  AND at < :'deployed_at'::timestamp + interval '24 hours';
```

Критерий суток, новая production-версия, независимое ревью и выпуск остаются незавершёнными до квитанций PM.
Рекомендации и действия оператора выше не помечены выполненными.

## Текст результата владельцу после передачи

В Офисе и Студии сняты собственная квота и ограничения, мешавшие брать карточки и завершать работу.
Карточки без списка файлов и без оценки PM теперь не задерживаются по этим причинам;
пересечение явно названных файлов и подписочные модели сохраняются.
PM должен подтвердить выпуск и сутки работы без прежних отказов.
