# Раздел «Вера» пульта (часть R2)

Старые экраны Веры (`/events`, `/graph`, `/entities/duplicates`, `/approvals`, `/search-ui`, `/_progress`, `/hub`) остаются на месте и работают как раньше. R2 добавляет им новый дом в пульте: те же данные и те же правила, но под входом в пульт (`session.require_console`) и в окнах приложения «Вера». Удаление старых экранов — часть R3. Облик (цвета, шрифты) решает DOT: новые экраны используют общие классы, свой файл `static/css/vera.css` задаёт только раскладку.

## Правила доступа

- Все ручки лежат под `/console/api/vera/*`. Без входа в пульт каждая отвечает 401; вход старого дашборда её не открывает.
- Запись (`POST`) требует ещё и запроса с того же источника (`require_same_origin`): чужой источник получает 403.
- Слияние, перенос связей, правка ролей и решения по согласованиям применяются только после подтверждения владельца на экране. Предпросмотр ничего не пишет. «Вернуть» вызывает `/people/undo` в течение пяти минут после правки людей. Подписанная cookie подтверждает весь набор записей последней правки в этом браузере (до 20). После успешной отмены cookie удаляется.
- Секреты не выходят наружу: тексты событий, согласований, поиска и графа проходят `redact_view`; у апстрима хаба отдаётся только признак «секрет задан» и адрес без логина и параметров запроса; токен агента показывается один раз при создании и ротации (`Cache-Control: no-store`), дальше виден только его префикс. Токен Slack проверяется до записи и в ответ не возвращается. В журнал пишутся только коды причин.
- Ошибка проверки тела запроса (`SafeRoute`) не повторяет присланные значения: токен Slack и секрет апстрима в ответ не попадают. Право `*` («все серверы») новый экран не выдаёт; его по-прежнему можно выдать на старой странице.
- Решение по предложению Веры принимается один раз: `decide_suggestion` меняет только ещё не решённое (`UPDATE … WHERE status='pending'`), повторный клик получает 409, неудачное слияние возвращает предложение в очередь.
- Список хаба (`vera_hub_admin`) отдаёт только поля для экрана: команда, заголовок авторизации, подсказка и заметка агента наружу не выходят, остаётся признак «задано» (`has_command`, `has_hint`, `has_note`). При правке эти поля, если их не прислали, остаются прежними на сервере. Ошибки хаба и Slack — фиксированные тексты без адресов, хостов и ответа сервиса.
- Правка апстрима не затирает то, чего нет на экране: категорию, описание, прямой доступ, кэш и адрес с параметрами.
- Отказ внешнего сервиса называется честно (502 «Поиск недоступен», 503 «Счётчики разбора недоступны»), без адресов хостов. Пустые данные дают пустые списки, отсутствующая карточка — 404.

## Что где

| Старый экран | Новый раздел «Вера» | Ручки |
|---|---|---|
| `/search-ui` | «Поиск» | `POST /search` (`vera_search`, `SearchBody`) |
| `/events`, `/events/{id}` | «События» и окно события | `GET /events` (`vera_events`), `GET /events/{id}` (`vera_event`) |
| `/graph`, `/api/graph*` | «Люди» | `vera_graph`, `vera_person`, `vera_person_events`, `vera_avatar`, `vera_people_search`, `vera_roles` |
| слияние, перенос, роли | «Люди», карточка | `vera_merge_preview`, `vera_merge_apply`, `vera_move_preview`, `vera_move_apply`, `vera_connection_break`, `vera_connection_reject`, `vera_connection_set`, `vera_people_undo`, `vera_recluster` |
| `/entities/duplicates` | «Дубли» | `vera_duplicates`, `vera_duplicate_pair`, `vera_duplicate_merge`, `vera_duplicate_reject`, `vera_duplicates_analyze` |
| `/approvals` | «Согласования» | `vera_approvals`, `vera_decide` |
| `/_progress` | «Ход разбора» (рядом с «Оповещениями и очередью») | `vera_progress`; пауза и лимит — прежние `studio/backfill` и `studio/settings` |
| `/hub` (запись) | «Настройка хаба» | `vera_hub_admin`, `vera_hub_upstream`, `vera_hub_agent`, `vera_hub_rotate` (`UpstreamBody`, `AgentBody`, `RotateBody`) |
| `/api/slack/start` | «Подключить источник» | `vera_connect_slack` (`SlackToken`) |

Ключи разделов в адресе: `#vera-search`, `#vera-events`, `#vera-people`, `#vera-dupes`, `#vera-approvals`, `#vera-progress`, `#vera-connect`, `#vera-hub-edit`. Тела запросов: `PairBody` (дубли), `RolePair` (отклонить выведенную роль), `UndoBody` (откат последней правки). Пакетные `merge-email-dupes`, `merge-collisions`, `roster-sync` остаются машинными адресами, кнопок для них нет.

## Что ещё не перенесено

- Вход по коду для Telegram и Instagram остаётся на `/api/telegram/start` и `/api/instagram/start`: он держит в памяти процесса живой клиент и ждёт защиты сессией пульта (часть L1). Экран «Подключить источник» говорит об этом прямо.
- Перенаправления старых адресов (`legacy_pages`) не менялись: их переназначение на новые разделы — часть R3.

## Код

`dashboard/console/vera/`: `gate.py` (общие зависимости, `section_router`), `suggestions_repo.py` (`decide_suggestion`), `routes.py` (`ROUTERS`, подключаются в `mount.py`), по одному модулю на экран. Экраны: `static/js/views/vera-*.js`, подключены в `static/js/apps.js`. Тесты: `test_console_vera_section.py` (только владелец, старые экраны живы, без секретов, пустые данные), `test_console_vera_people.py`, `test_console_vera_browser.py`.

## Ребро графа и роль из переписки

`edge_payload` отдаёт `source` и `target` как номера узлов всегда. Раньше для роли, выведенной из переписки, он затирал `source` строкой `"history"`, и `graph_snapshot` падал на сравнении строки с числом: «Люди» открывались с ошибкой 500 (прод, 19.12). Теперь такая роль помечена полем `origin: "history"`. Проверка: `test_graph_snapshot_with_a_history_role_keeps_numeric_edge_ends` и `test_console_people_graph_opens_with_a_history_role` в `test_pair_roles_db.py`.
