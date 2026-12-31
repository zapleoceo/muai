# Облачная среда для любого агента

Одна установка, один текст задания и один список правил на все подписки. Сейчас включён Claude;
другой аккаунт Claude добавляется записью в Пульте, без кода. Запуск карточек: [office-cloud-pickup.md](office-cloud-pickup.md).

## Что в среде

| Файл | Что делает |
|---|---|
| `vera3/scripts/cloud_env_bootstrap.sh` | Вставляется в поле установки. Берёт свежий `cloud_setup.sh` из открытого репозитория |
| `vera3/scripts/cloud_setup.sh` | Python 3.12, пакеты vera3, Postgres 16 с pgvector, Chromium, gh. Срок 5 минут |
| `vera3/scripts/cloud_start.sh` | В начале сессии: Postgres, база `vera_test`, пакеты из рабочей копии |
| [cloud-task-prompt.md](cloud-task-prompt.md) | Текст задания |

`.github/workflows/cloud-env.yml` ставит среду на чистую Ubuntu 24.04 под root за те же 5 минут, запускает Chromium
и тесты на Postgres. Пакеты остальных проектов сессия ставит сама по их README.

Поля среды: сеть полная (Chromium и репозиторий PostgreSQL не входят в короткий список), переменные
`BASH_DEFAULT_TIMEOUT_MS=600000` и `BASH_MAX_TIMEOUT_MS=600000`. Секретов в среде нет: переменные видит каждая её сессия.

## Правила сессии

1. Код vera3: `bash vera3/scripts/cloud_start.sh`, затем выполни напечатанную строку `export`. Тесты запускай точечно.
2. Репозиторий бери по проекту карточки. Перед работой прочитай его `CLAUDE.md`.
3. Сервер, базы, журналы и сервисы доступны только через хаб. Боевых ключей и `.env` в облаке нет, не проси их и не выводи.
4. Ветка с началом `claude/`, PR в основную ветку. `gh pr` в облаке Claude не работает: используй встроенные
   инструменты GitHub или `gh api repos/zapleoceo/<репозиторий>/...`.
5. Выпуск как у всех: зелёный CI, слияние, проверка выкладки. Выпуск не завершился за час, запиши в карточку, что осталось.
6. Нужен владелец: задай вопрос через Офис и закончи сессию. В чате облака его никто не увидит.

## Поставщики

Проверено по документации 01.01.2027.

| | Claude | Codex | Antigravity |
|---|---|---|---|
| Тот же скрипт установки | да, [Setup script](https://code.claude.com/docs/en/cloud-environments) | да, [Install script](https://learn.chatgpt.com/docs/environments/cloud-environments); среду собирает сам Codex, скрипт ему дают текстом | да, [Setup script](https://antigravity.google/docs/remote-agents/) проекта; права root документация не обещает |
| Хаб и Офис по OAuth | да, [коннекторы аккаунта](https://code.claude.com/docs/en/cloud-environments) | через свой плагин с MCP; в облачной задаче не проверено | [свой MCP](https://antigravity.google/docs/mcp/) описан, для облака дан отдельный адрес возврата OAuth; не проверено |
| Запуск с сервера по HTTP | да, [ключ на задачу](https://platform.claude.com/docs/en/api/claude-code/routines-fire) | не описан. Есть расписание и [события GitHub, Slack, Gmail](https://learn.chatgpt.com/docs/automations) | по подписке не описан, есть расписание. HTTP есть у [агента Gemini API](https://ai.google.dev/gemini-api/docs/antigravity-agent), но это отдельная оплата по расходу |

Codex на подписке по-прежнему запускается на нашем сервере. Среды принадлежат аккаунту: общий доступ есть только
в тарифах Team и Enterprise у Claude и Enterprise у Codex, поэтому в каждом аккаунте среда создаётся заново из тех же кусков.

## Как добавить аккаунт

1. Войти в аккаунт, подключить GitHub и проверить, что доплата выключена.
2. Подключить `https://dima.veranda.my/mcp` (Офис) и `https://dima.veranda.my/hub/mcp` (хаб), при согласии выбрать `claude-cloud`.
3. Создать среду с полями выше и задачу с запуском API и текстом задания.
4. Пульт → Офис → Коннекторы → Служебное → «Облачные исполнители»: имя, вид, адрес, ключ, затем «Проверить».

Новый поставщик с запуском по HTTP: строка в `KINDS` (`shared/vera_shared/office/cloud_launchers.py`) и его имя
в `ROOM_OAUTH_ACTORS` и `HUB_OAUTH_ACTORS`. Остальной код общий.
