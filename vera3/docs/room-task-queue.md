# Очередь карточек комнаты: модули

Пульт, этап 8 (карточка `pult-r8-task-queue-split-20261226`). Прежний `vera_shared/room/task_queue.py`
(390 строк) разделён по обязанностям. Функции перенесены целиком: SQL, порядок выдачи, условия допуска,
зависимости карточек, видимость личного, блокировки `FOR UPDATE SKIP LOCKED` и границы транзакций прежние.
Миграций нет.

## Где код (`vera_shared/room/`)

| Модуль | Назначение | Имена |
|---|---|---|
| `task_queue.py` | атомарный подбор следующей карточки, постраничный перебор кандидатов | `next_task`, `CANDIDATES`, `_candidate_ids` |
| `queue_picker.py` | правила одного вызывающего: запрос кандидатов и все проверки карточки с арендой, один код для `next_task` и спутников офера | `picker`, `Picker`, `WHOLE_QUEUE` |
| `queue_checks.py` | допуск карточки под блокировкой: статус, зависимости, проверка, ворота §3 | `_still_eligible`, `_deps_done` |
| `queue_addressing.py` | кому адресована карточка: имя сессии, самоподбор, назначение владельца, адресный запрос | `_own_label`, `_named_for`, `_addressed_elsewhere`, `_delivery_reserved` |
| `queue_filters.py` | условия SQL очереди | `_no_live_lease`, `_not_waiting`, `_unresolved_question`, `_takeable` |
| `queue_list.py` | списки с вниманием: очередь комнаты и карточки держателя | `list_tasks`, `held_by`, `Queue` |

Зависимости идут в одну сторону: `task_queue` → `queue_picker` → `queue_checks`, `queue_addressing`,
`queue_filters`; `queue_list` → `queue_filters`. Круговых импортов и переходников нет: имя берут из
модуля, где оно определено. `FINAL_STATUSES` берут из `task_status`, не через очередь.

Подмены в тестах ставятся туда, где имя читается: `record_event` — в `queue_picker`, `CANDIDATES` и
`next_task` — в `task_queue`.

Набор внешних имён, их параметры и место определения проверяет `tests/unit/test_task_queue_split.py`;
он же следит, что никто не берёт перенесённое имя через `task_queue` и что модули не длиннее 200 строк.
