# Клиент Брокера по модулям

Пульт, этап 8 (2026-12-26). Клиент AIbroker на стороне Веры раньше был одним файлом
`vera_shared/llm/broker_client.py` на 437 строк. Теперь это шесть модулей рядом, у каждого одно
назначение. Поведение прежнее: те же адреса, параметры, сроки, повторы, порядок запросов, учёт
расхода и тексты журнала. Как работает сам вызов, описано в [llm-broker.md](llm-broker.md).

| Модуль | Назначение | Что в нём |
|---|---|---|
| `broker_conn.py` | соединение и сроки | `BROKER_URL`, `BROKER_PROJECT_KEY`, сроки `BROKER_*_TIMEOUT_S`, `broker_enabled`, общий клиент `_http` и `_client()`, `_timeouts()` |
| `broker_post.py` | отправка и разбор отказа | `_post` (один POST в Брокер), `_refusal` (объект `error` из тела отказа) |
| `broker_client.py` | ответ чата | `chat_via_broker`, `chat_async_via_broker`, `_chat_payload`, `JOB_POLL_DEADLINE_S` |
| `broker_job_calls.py` | задания с опросом | `_send_job` (повтор после обрыва связи, `SUBMIT_RETRIES`, `SUBMIT_RETRY_PAUSE_S`), `_submit_job` (очередь или capability), `_poll_job` (опрос, meta, учёт) |
| `broker_embed.py` | векторы | `embed_via_broker`, `last_embed_model` и его `_embed_model` |
| `broker_usage.py` | учёт расхода | `_log_usage` (строка в `usage_log`), `_chat_meta`, `_count` |

Без изменений остались `broker_errors.py` (отказы, коды `NETWORK`/`UNREACHABLE`/`LOCAL_POOL`, `_short`)
и `broker_jobs.py` (цикл `poll_job`).

Зависимости идут в одну сторону, круговых импортов нет:
`broker_client` → `broker_job_calls` → `broker_post` и `broker_usage` → `broker_conn`.
`broker_embed` берёт `broker_conn`, `broker_post` и `broker_usage`.

## Правила

- **Одно место у каждого имени.** Переходников нет, `broker_client` ничего не реэкспортирует.
  Отказы импортируются из `broker_errors`, `broker_enabled` — из `broker_conn`,
  `embed_via_broker` и `last_embed_model` — из `broker_embed`. Пакет `vera_shared.llm` по-прежнему
  отдаёт свои имена (`BrokerCallFailed`, `broker_enabled`, `chat_via_broker`, …).
- **Один HTTP-клиент на процесс.** `_http` живёт только в `broker_conn`; `client.close_http_client`
  закрывает его там же. `_embed_model` живёт только в `broker_embed`.
- **Адрес Брокера читается из `broker_conn` при каждом вызове** (`broker_conn.BROKER_URL` в `_post`
  и `_poll_job`). Подмена `broker_conn.BROKER_URL` в тесте поэтому действует на все запросы сразу.
- **Имя журнала прежнее.** `broker_job_calls`, `broker_usage` и `broker_jobs` пишут в журнал
  `vera_shared.llm.broker_client`: на это имя завязаны фильтры.

## Подмены в тестах

Подменять имя надо в том модуле, где его ищет вызывающий код, иначе подмена ничего не делает:

| Что подменить | Где |
|---|---|
| `_client`, `prepare_payload`, `_poll_job`, `_submit_job`, `_send_job`, `JOB_POLL_DEADLINE_S` для чата | `broker_client` |
| `_post`, `poll_job`, `_log_usage`, `queue_usable`, `mark_absent` для задания | `broker_job_calls` |
| `_client`, `_post`, `_log_usage` для векторов | `broker_embed` |
| `get_agent` для `/v1/embed` | `broker_post` |
| `get_session` | `broker_usage` |
| `BROKER_URL`, `BROKER_PROJECT_KEY`, `_http` | `broker_conn` |
| `time.monotonic`, `asyncio.sleep` в опросе | `broker_jobs` |

`tests/unit/test_broker_client.py` проверяет, что набор внешних функций и их параметры остались
прежними, что реэкспортов нет, что у `_http` и `_embed_model` одно место, что имя журнала прежнее и
что ни один модуль не длиннее 200 строк.
