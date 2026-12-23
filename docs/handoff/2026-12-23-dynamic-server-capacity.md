# muai-pm-dynamic-server-capacity-20261223 — технические доказательства

Карточка Офиса `muai-pm-dynamic-server-capacity-20261223`, проект muai. Поручение владельца 23.12 20:02.

## Изменения

| Файл | Что |
|---|---|
| `vera3/shared/vera_shared/office/executors/broker_scale.py` | новый: расчёт N (`ScaleBoard`, `plan_for`, `quota_view`, `host_room`, `HostHistory`, `read_host`), флаги |
| `vera3/shared/vera_shared/office/executors/broker_scale_cli.py` | новый: `plan` — расчёт по живым данным, только чтение |
| `vera3/shared/vera_shared/office/executors/broker_adapter.py` | `parallel()` вместо `worker.max_parallel` в заявке, офере, самоподборе и hello; повторный hello при смене N |
| `vera3/shared/vera_shared/office/executors/broker_runner.py` | общий `ScaleBoard`, замер на такте, join/leave исполнителей |
| `vera3/services/bot-telegram/src/bot_telegram/office_broker.py` | неверные флаги расчёта — ERROR и исполнители не стартуют |
| `vera3/infra/docker-compose.yml` | `OFFICE_BROKER_AUTOSCALE=off` и числа, только у bot-telegram |
| `vera3/docs/office-broker-executors.md` | раздел «Сколько исполнителей работает сразу» и тесты |
| `vera3/tests/unit/test_office_broker_scale.py` | новый: 23 теста, 30 случаев с параметрами |
| `vera3/tests/unit/test_compose_office_env.py` | флаги выключены по умолчанию и только у bot-telegram |

По умолчанию `off`: поведение прода не меняется (тот же `/n`, без замеров).

## Проверки

**Не запускались в этом прогоне.** В рабочем каталоге исполнителя нет оболочки: ни pytest, ни ruff
запустить нельзя. Арифметика каждого теста сверена вручную. ОТК запускает:

```
cd vera3
pytest tests/unit/test_office_broker_scale.py tests/unit/test_compose_office_env.py \
       tests/unit/test_office_broker_executor.py tests/unit/test_office_broker_account.py \
       tests/unit/test_office_broker_retry.py tests/unit/test_office_broker_faults.py \
       tests/unit/test_office_broker_resume.py tests/unit/test_office_broker_access.py \
       tests/unit/test_office_broker_service.py tests/unit/test_office_broker_stop.py \
       tests/unit/test_office_broker_recovery.py tests/unit/test_office_broker_publication.py -q
ruff check shared/vera_shared/office/executors/broker_scale.py \
           shared/vera_shared/office/executors/broker_scale_cli.py tests/unit/test_office_broker_scale.py
```

Покрытие требований карточки: гонка двух исполнителей одной учётки за последний слот
(`test_two_executors_race_for_the_last_quota_slot`), общий потолок
(`test_total_ceiling_covers_all_executors_of_the_server`), общая учётка, нехватка памяти, давление и
swap, один замер не норма, stale и сброшенное окно, свежий замер после reset, противоречия и дубли
замеров, отказ/выключенный профиль/занятый слот брокера, уменьшение без срыва идущих прогонов,
режимы off/shadow/on, сбой замера, связка с исполнителем на SQLite.

## Расчёт по замеру 12:52 UTC (вручную, для сверки)

4 ядра, доступно 2213 МБ, swap 1810/4095 (44 %). По умолчанию (пик прогона 1024 МБ, запас 1024 МБ):
память даёт `(2213 − 1024) // 1024 = 1` прогон сверх идущих, ядра — 3, swap ниже 60 %. Брокер:
`max_parallel=1` у обоих воркеров → `free` не больше 1 на capability. Итог сегодня: N = 1 на
capability, то есть настоящий рост упирается в брокер (блокер 1), а не в Офис.

## Пилот (после одобрения ОТК и выпуска)

1. Выпуск штатным CD, флаг остаётся `off`. Проверить версию на сервере.
2. Read-only: `docker exec vera3-bot-telegram python -m vera_shared.office.executors.broker_scale_cli plan`
   — N, причины, очередь по проектам. Приложить вывод к карточке.
3. `OFFICE_BROKER_AUTOSCALE=shadow`, пересоздать bot-telegram. 24–48 ч на существующих карточках,
   нагрузку не создавать. Собрать строки `broker scale shadow` из журнала, пики `MemAvailable`/swap
   во время прогонов, проценты окон до/после прогонов → уточнить `OFFICE_BROKER_RUN_PEAK_MB` и
   `OFFICE_BROKER_RUN_QUOTA`.
4. Решение владельца о `on`. Откат на любом шаге — `off` и пересоздание bot-telegram; идущие
   прогоны доводятся.

## Блокеры и вопросы — PM

1. **Брокер держит один прогон на воркер** (`max_parallel=1` у agent:claude и agent:codex). Пока так,
   N > 1 на capability невозможно при любом расчёте. Варианты: (а) оставить 1, пилот в `shadow`
   только собирает данные; (б) после пилота попросить администратора AIbroker поднять слоты
   agent-executor до 2 для одной capability; (в) отдельная карточка брокеру на подбор слотов по тем
   же правилам. Рекомендация — (а), затем (б) по данным пилота. Решение — у владельца брокера.
2. **Один рабочий каталог на проект у брокера.** Параллельно идут только карточки разных проектов;
   «10 мелких задач одного проекта» сейчас невозможны. Варианты: (а) принять; (б) каталог на прогон
   у брокера (диск, клоны, отдельная карточка брокеру). Решение — владелец.
3. **Доступ для пилота.** Запрос координатору для оператора выпуска: проект muai; роль — оператор
   выпуска; операция — выпуск этой версии штатным CD, затем чтение `broker_scale_cli plan` и смена
   `OFFICE_BROKER_AUTOSCALE` off→shadow (и обратно) с пересозданием bot-telegram; среда — прод
   Hetzner; срок — 48 ч пилота. Секреты не нужны и не передаются.
4. Оценки расхода квоты на прогон (5h 10 %, week 2 %) и пика памяти (1024 МБ) — резерв до замеров
   пилота, не измерения.

## Не сделано / рекомендации

- Причины N видны в журнале и CLI; на странице «Агенты» отдельной строки нет (нужна схема паспорта)
  — рекомендация отдельной карточкой.
- Оценка задачи по тексту до accept невозможна (офер непрозрачен, #8939): учитывается резерв на прогон.
- Платные fallback, новые учётки, права и лимиты не менялись.
