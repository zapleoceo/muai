# Живое обновление пульта: хранилище, темы, точечная правка (K1)

Часть K1 «Офиса с нуля» (T1 §13.1). Контракт, на котором строятся экраны I2, F3, F6, B2, A3,
K2–K4. Код: `console/static/js/store.js`, `keyed.js`, `live.js`; сервер — `console/live.py`,
`live_hub.py`, `live_ticker.py`, `live_topics.py`, `queue_changes.py`, `prefs.py`; миграция `100_console_prefs.sql`.

## Принципы

У списка входящих и ленты стола подписка действует, пока виден соответствующий экран.
При смене раздела, сворачивании окна или уходе с вкладки браузера `visibleInbox` снимает
подписку. Лента остаётся активной рядом с обычным окном и засыпает под развёрнутым
или мобильным окном. Пока подписчиков нет, хранилище отмечает пропущенные сигналы
и при показе запрашивает изменения один раз. Закрытие окна снимает наблюдение за ним.
Отдельные подписки счётчиков и вопросов владельца работают как прежде.

- Экраны и виджеты **подписаны на хранилище и сами в сеть не ходят**. Один ресурс — один
  источник данных на всю страницу: значок Офиса, доска и сводка читают один и тот же `tasks`.
- По сигналу потока клиент запрашивает **только изменения** темы с последнего курсора.
- DOM правится **точечно**: строки и карточки с постоянным ключом, правка — только у записей
  с другой подписью. Полная перерисовка списка по сигналу запрещена.
- **Не мешать работе**: узел с полем ввода в фокусе, открытым меню (`[aria-expanded=true]`)
  или перетаскиванием (`[data-dragging]`) не правится — изменение ждёт ухода фокуса.
  Если такая карточка меняет колонку на доске, обновление снимка ждёт целиком. До закрытия
  раскрытия или завершения действия карточка остаётся в одной колонке с прежним счётчиком.
  Прокрутка и выделение сохраняются; новые строки сверху прокрученной ленты копятся под
  кнопкой «Новых: N».
- **Фильтры на клиенте** применяются к уже загруженным данным сразу, без запроса.

## Клиент: `store`

```js
import { store } from "./store.js";

store.define(key, {
  topics: ["tasks"],                 // темы потока, которые будят ресурс
  cursorTopic: "tasks",              // необязательно: курсор ресурса — курсор этой темы
  keyOf: (item) => string,           // постоянный ключ записи
  load: (params, cursor) => Promise<{items, cursor, meta} | {unchanged: true, cursor}>,
  changes: (cursor, params) => Promise<{items, removed, cursor, meta?} | {full: true}>,  // необязательно
  params: null,                      // параметры запроса (фильтр сервера, страница)
});

const off = store.subscribe(key, (state, diff) => { ... });
// state = {items: Map<key,item>, order: key[], meta, cursor, ready, error, lost, at}
// error — последнее чтение не удалось (и полное, и дельта), данные прежние; at — когда они прочитаны, мс
// lost — сорвалось чтение целиком; после сбоя одних изменений Офис на Главной показывает прочитанную доску дальше
// diff  = {added: Set, changed: Set, removed: Set, full: boolean}
store.get(key); store.params(key);
await store.current(key);           // состояние после идущей загрузки — для чтения вне подписки
store.refresh(key);                 // перечитать целиком (явное действие пользователя)
store.reread(key);                  // то же в фоне: пока идёт чтение ресурса, второе не начинается
store.setParams(key, params);       // новый фильтр/страница — перечитать целиком
store.topic(topic, cursor);         // зовёт live.js; "*" — все ресурсы целиком
```

- Ресурс загружается при первой подписке; без подписчиков сигнал только помечает его
  устаревшим.
- Пока идёт чтение изменений, следующие сигналы сливаются в одно. Полное чтение по действию
  человека (`store.refresh`, `store.setParams`) не ждёт предыдущего; опоздавший ответ (или ответ
  на прежние параметры) отбрасывается.
- **Фоновые чтения одного вида не идут одновременно.** Фоновое полное чтение (`store.reread`,
  сигнал темы до первой загрузки, таймер сводки «зависло») не начинается, пока идёт
  полное чтение того же ресурса: сигналы за это время дают одно чтение сразу после него.
  `resync` и кадр без темы (`*`) по-прежнему читают сразу: это догон после обрыва, зависший
  ответ не должен его держать (`test_background_patch_keeps_board_card_and_cursor`). Так же
  устроен короткий кэш чтений вне хранилища (`overviewData`, `daySla`, `ganttData`, `hubData`,
  `activityFeed`): сброс кэша не бросает запрос в пути, а помечает его устаревшим, и все читатели
  ждут одно новое чтение после него. Карточка задачи (`taskData`) читается сразу, как раньше: её
  ждёт человек. До 30.12.2026 каждое событие потока начинало новые `desktop/questions` и `activity`,
  не дожидаясь прежних: при ответе сервера в несколько секунд их шло по 4–12 сразу
  (`test_console_no_overlap_browser.py`).
- Ресурс без `changes` (страница целиком) перечитывается с курсором-etag: сервер без изменений
  отвечает `{unchanged: true}` без тела, подписчик не вызывается.
- Подписчик вызывается только при настоящей правке: одинаковый ответ — ноль мутаций DOM.

Объявленные ресурсы: `tasks` (очередь Офиса, `store.js`; `snapshot()` и `groupTasks()` для
доски и сводки), `attention` (сводка «зависло» для меню: `GET /console/api/desktop/attention`, темы `tasks`, `inbox`,
`inbox_feed`, см. [pult-attention-counter.md](pult-attention-counter.md)), `inbox` (страница входящих, `views/inbox.js`), `finance-menu` (числа в меню Финансов, `views/finance-menu.js`).

## Клиент: `keyed.js`

```js
import { reconcile, whenFree, busy } from "./keyed.js";
const {held} = reconcile(container, items, {key, sig, create, update?, hold?});
if (held) whenFree(container, () => redraw());
```

`create` строит узел новой записи, `update(node, item)` правит его на месте (или возвращает
новый узел на замену); без `update` узел сверяется с новым деревом через `patchNode`
(обработчики, раскрытые блоки и фокус остаются). Подпись `sig` — то, что видно пользователю:
возраст в ней — уже округлённым текстом, иначе каждая секунда трогала бы карточку.

## Поток: темы

`GET /console/api/stream[?after=N]` — Server-Sent Events. Кадры:

```
retry: 3000
id: 41
event: hello
data: {"cursor":41,"topics":{"tasks":"41","inbox":"90211","prefs":"2026-12-18T10:00:00","hub":"9f2c41d0a7b3e815"}}

id: 43
event: change
data: {"topic":"tasks","cursor":43}

id: 43
event: change
data: {"topic":"inbox","cursor":"90212"}
```

- `id:` — всегда курсор темы `tasks` (журнал `room_task_events`): по нему переподключение
  продолжает без пропусков. Курсоры остальных тем — непрозрачные строки.
- `resync`, кадр `change` без темы и опрос при сбоях потока — «все темы сразу».
- Темы v1: `tasks` — журнал карточек; `inbox` — `events` и документы разбора `inbox_*`
  (`console_studio_items`); `prefs` — `console_prefs`; `hub` — состояние коннекторов MCP-хаба
  (`hub_upstreams`, `hub_categories`, миграция 102). Курсор `hub` — отпечаток видимого
  состояния (`live_repo.hub_version`): ежеминутная проверка здоровья без перемен поток не будит.
  `presence` — кто работает, свободен или пропал: отпечаток состояний (`presence_version`), повтор
  сигнала его не двигает, см. [live-presence.md](live-presence.md).
- Будит поток `LISTEN console_live` (`live_hub.py`, отдельное соединение asyncpg на процесс).
  Тик — не реже раза в 2 с (`POLL_S`), между тиками не меньше 0,2 с.
- **Один опрос базы на процесс** (`live_ticker.py`). Журнал, хвост и пробы читает общий тикер
  `Ticker`, готовый снимок `Snapshot` получают все потоки. Тик идёт, только пока снимка ждёт хотя
  бы один поток; `attach` запускает тикер с первым потоком, `detach` останавливает с последним.
  - **Только темы с сигналом** (`live._reader`). Пока LISTEN на связи (`live_hub.listening`),
    тик читает лишь темы, чей счётчик NOTIFY (`topic_versions`) сдвинулся с прошлого тика:
    `tasks` — журнал, остальные — их пробы (`live_topics.probe`; кого будит сигнал —
    `live_topics.woken`, `WAKES`: `inbox` будит и `inbox_feed`). Остальное берётся из прошлого
    снимка; тик без сигналов к базе не обращается вовсе. Новых триггеров нет: сигналы те же,
    что в миграциях 100 и 102 и `live_signal`.
  - **Полный опрос — страховка** раз в 15 с (`live_ticker.FULL_S`), а также на первом тике, после
    обрыва LISTEN (`*`) и всё время, пока LISTEN нет (SQLite, обрыв): тогда каждый тик полный,
    как раньше. Страховка нужна тому, о чём сигнала нет: продление аренды с правкой полей
    (триггер пропускает `heartbeat`), попытка разбора без правки входящего, смена присутствия
    по времени. Их задержка — до 15 с вместо 2 с.
  - У каждого потока свои: проверка входа `allowed()` на каждом тике перед отдачей кадра, курсор
    `tasks`, срок жизни. Тик приходит и без сигналов (не реже `POLL_S`), поэтому отозванный вход
    теряет поток за 2 с, как раньше. Проверки всех потоков идут через общую очередь
    `Ticker.check`: вкладки одного входа сверяются с базой одним запросом, остальные берут ответ
    из памяти `closed_sessions` (не чаще раза в `CACHE_S` = 15 с на вход). Отзыв сессии закрывает
    только её поток. Пробы не зависят от пользователя; проба, зависящая от прав, в `PROBES`
    не допускается — её снимок общий.
  - Хранится только последний снимок: медленный клиент пропускает промежуточные, получает
    накопленное одним кадром и других не задерживает.
  - Новый поток будит тикер (`live_hub.wake`), догон идёт сразу. Если его курсор ниже окна снимка
    (`Snapshot.covers`) или снимок обрезан, поток один раз читает журнал сам.
  - Ошибка базы в тикере закрывает все потоки (`Ticker.after` отдаёт её каждому), браузер
    переподключается через `RETRY_MS`, следующий поток запускает новый тикер.
  - Запросов (`test_console_stream_shared.py`, проверки входа отдельно). Без LISTEN: 7,4 за тик
    при любом числе потоков (до общего тикера было 7,4 на поток). С LISTEN, при 1 и при 8 вкладках:
    тик без сигнала — 0; сигнал `prefs` — 1, `inbox` — 2, `tasks` — 1 (раз в 5 чтений журнала
    ещё 2 на хвост); полный опрос — 9 раз в 15 с (7 и 2 на хвост). Проверка входа — 1 на вход
    раз в 15 с, сколько бы вкладок ни было. Разово при подключении поток читает свой курсор и пробы для `hello`.
  - **Число вкладок не ограничено.** Раньше девятая получала `503`, и `live.js` после трёх неудач
    перечитывал весь экран раз в 10 с. Поток почти ничего не стоит, а такой опрос занимал Пульт
    секундами: 31.12.2026 отказ получали 59 потоков из 70, и ждали все открытые вкладки.
- Контракт для клиента: `hello` перечисляет все темы сервера, кадр `change` несёт одну
  тему. Клиент будит только ресурсы, у которых тема есть в `topics`, а незнакомые темы
  пропускает: новая тема на сервере старые экраны не ломает и не будит.
- **Новая тема** (финансы, агенты, брокер…): проба курсора в `live_topics.PROBES`
  (`async (session) -> str`, дешёвый индексный запрос) и `pg_notify('console_live', '<тема>')`
  из триггера (как в миграции 100) или из кода записи. Тема приходит клиенту сама; ресурс
  с `topics: ["<тема>"]` её слушает.

## Как догоняются пропуски

- **Снимок и курсор.** `board_view` читает курсор журнала *до* строк: событие между ними не
  попадает в снимок, но попадает в дельту `since=cursor` (повтор задачи безвреден).
  Ручка `get_board_queue` вызывает `board_view`, а `load_board` берёт активные карточки через
  `board_rows` и число завершённых через `count_completed`. При первом открытии колонки
  «Готово» видно только `completed_count`. По кнопке `get_completed_queue` вызывает
  `completed_view`, которая через `load_completed_page` и `completed_rows` берёт до 25 карточек
  и отдаёт контракт `CompletedQueue`. У `GET /console/api/queue/completed` следующая порция
  использует `before` из `next`. Если во время листания закрылась новая карточка, после
  последней порции можно обновить первую страницу без дублей.
- **Поиск по задачам.** `GET /console/api/queue/search?q=…&before=…` ищет каждое введённое слово
  среди заголовка, полного ТЗ и заметок открытых, завершённых и отменённых карточек. Возвращает те же карточки,
  что доска, число совпадений `total` и курсор `next`. Доска, архив и поиск используют одну проверку
  действующей сессии владельца Пульта. Поиск охватывает карточки во всех комнатах, доступных этой
  сессии на доске и в архиве. Курсор учитывает дату, комнату и идентификатор задачи.
  `search_queue` передаёт запрос в `search_view`, который собирает карточки по результату `search_page`.
  Поиск и счётчик учитывают только видимый текст после маскирования.
  Фоновое обновление перечитывает уже загруженное число страниц, сохраняя текущие карточки
  до готовности результата. Повтор после ошибки запрашивает страницу, на которой произошёл сбой.
- **Поздний коммит.** id журнала выдаётся до коммита. В окне 64 id ниже курсора тикер и
  дельта перечитывают события каждый раз. Ниже окна тикер пересчитывает события в хвосте
  1024 id (`live._late_commit`, `live_repo.events_between`) на каждом страховочном полном
  опросе (раз в 15 с, `live_ticker.FULL_S`) и между ними раз в 5 чтений журнала
  (`live.TAIL_EVERY`): число выросло — кадр `resync` (`topic: "*"`), клиент перечитывает все
  подписанные ресурсы целиком. В тихой комнате журнал читается только на полном опросе, поэтому
  поздний коммит находится не позже чем через 15 с; без LISTEN журнал читается каждый тик, и
  хвост проверяется раз в 5 тиков (10 с).
  Это обнаружение в ограниченном окне, а не гарантия: коммит, опоздавший больше чем на
  1024 id, хвост не увидит — его догонит перечитывание при переподключении (ниже).
- **Обрыв LISTEN.** NOTIFY за время обрыва потеряны: при переподключении `live_hub`
  (`reconnects`) каждый поток шлёт `resync`. До переподключения каждый тик — полный опрос раз в 2 с.
- **Обрыв потока.** Поток живёт не дольше 10 мин; после любого переподключения первое `hello`
  перечитывает все ресурсы целиком (как и раньше) — пропущенное за обрыв догоняется. Это и есть
  верхняя граница задержки для любого пропуска: не дольше 10 мин.
- **Входящие и I1.** Тема `inbox` будится записью в `events`, документами `inbox_*` в
  `console_studio_items` и (если таблица уже есть) любой записью в `inbox_items` (090/091,
  триггер `console_live_inbox_store`).

## Изменения по курсору

Соглашение для всех ресурсов: `GET <ресурс>?since=<cursor>` →

- `{cursor, items: [...], removed: [key...], full: false}` — правка, или
- `{full: true}` — изменений слишком много, клиент перечитывает целиком.

Реализовано:

| Ресурс | Полное чтение | Изменения |
|---|---|---|
| `tasks` | `GET /console/api/queue/board` (поле `cursor`) | `GET /console/api/queue/changes?since=N&active_only=true`: активные карточки с событиями после `N` (окно 64 id ниже), завершённые выходят в `removed`, счётчик обновляется отдельно; больше 500 событий — `full` |
| `inbox` | `GET /console/api/inbox?…` (поле `etag`) | тот же адрес с `since=<etag>` → `{unchanged: true, etag}`; построчная дельта — часть I2 на `inbox_items` |
| `inbox_feed` | `GET /console/api/inbox/feed` (краткий результат с автором и временем действия, раскрываемые шаги из `inbox_items` и `inbox_attempts`, лента дашборда `views/inbox-feed.js`) | `since=<etag>` → `{unchanged: true, etag}`. Курсор учитывает изменения `inbox_items` и новые попытки у 64 последних входящих (`live_repo.FEED_ITEMS`: диапазон по ключу `inbox_attempts`, без подсчёта всей таблицы) |

`queue/changes` пересчитывает итоги даже при пустой дельте. Для завершений за сутки запрос читает ключ, статус, время изменения, автора, проект, ссылки и пути. Область определяет `area_of`. Время закрытия для неподтверждённой голосовой доставки берётся из события `done`. Пока результат ожидает доставки в пределах 24 часов после закрытия, он остаётся в работе и исключается из итогов. Полные карточки для подсчёта не загружаются.

Сводка Офиса строит подписи исполнителей по участникам уже выбранной недели, действующим назначениям и регистрациям. Для этого хватает книги имён и текущих назначений. Полный перечень авторов за всю историю остаётся в журнале и справочнике имён. Для различения исполнителей с одинаковым именем заголовки личных задач по-прежнему скрыты.

Для виртуального Офиса запрос `decision=undecided&cards=0&office=1` возвращает первую страницу заголовков, три счётчика ожидания, признак неполного подсчёта и SLA. Отбор и порядок те же, что в ленте. Офис пропускает чтение истории карточек, списка подключений и контекста переписки. Сравнение по `since` работает по полям сводки. Другие фильтры и пагинация в этом режиме возвращают 422.

В режиме `decision=undecided` лента входящих считает показатели по тому же набору задач, что и полная лента. Сначала применяет фильтр проекта к архиву, затем выбирает последние 500 закрытий. Для закрытых задач нужны восемь полей, включая время создания. Открытые карточки и поля архива читаются одним запросом. Полностью дочитываются только карточки, у которых ещё проверяется доставка. При явном открытии архива или поиске по карточкам сохраняется полное чтение.

Проекция `outcome` связывает автора с моментом конкретного действия. Для новой задачи берутся автор и время её создания, для решения по сообщению — квитанция разбора. Проекция `task_view` показывает приём задачи по живой аренде. Если запись об авторе или времени отсутствует, соответствующее поле остаётся пустым. Поступление, SLA и попытки обработки доступны при раскрытии строки.

Лента входящих (K4): ручка `get_feed` (`inbox/api.py`) отдаёт `live_feed.feed()` — по строке на входящее с шагами `timeline` (получено, разбор, диспетчер, решение); попытки очереди берёт `attempts_for` (`vera_shared/inbox/attempts.py`), курсор темы — `live_repo.inbox_items_version`. Шаг диспетчера необязателен: пока попыток нет, он показан как «нет».

## Настройки владельца: `console_prefs`

Миграция 100. `GET /console/api/prefs` → `{prefs: {key: value}, versions: {key: updated_at}, cursor}`;
`PUT /console/api/prefs/{key}` с `{value}` (JSON до 16 КБ, `value: null` удаляет; ключ
`^[a-z][a-z0-9_.-]{0,63}$`, запрос только со своего источника). Правка будит тему `prefs` —
другое устройство видит её без перезагрузки. Ключи: `windows` (K2: положение и размер окон),
`area`, `kanban`.

Условная правка (PLT-20): клиент присылает `{value, updated_at}`, где `updated_at` — версия ключа из
`versions` (`prefs_repo.version_text`, ISO до микросекунды), `null` — «настройки ещё не было». Запись проходит,
только если строка всё той же версии (`prefs_repo.put_pref_seen`: `UPDATE/DELETE … WHERE updated_at = …`).
Правка из второй вкладки или с другого устройства по устаревшей версии — `409` с текстом
`prefs.CHANGED_ELSEWHERE`, ничего не записано; клиент перечитывает настройки и повторяет. Повтор того же
значения по текущей версии ничего не пишет. Клиент без поля `updated_at` пишет как раньше (последняя запись
побеждает), `versions` в ответе он не читает. Ключ `windows` поле не смотрит: его правки сливаются по окнам (ниже).

### Окна стола: ключ `windows` (K2)

Значение — `{v: 1, rev, at, wins: {<окно>: {rect: [x, y, ширина, высота], max}}}`, окна —
`office`, `team`, `broker`, `finance`, `vera` (ключи `APPS`; тест сверяет список с `apps.js`).
Сервер (`console/window_prefs.py`) принимает только эту форму: лишнее поле, окно не из списка,
не целое или число за пределами — `422`, ничего не режется молча и ничего не пишется.
`at` — отметка клиента в мс: правка со старой отметкой не принимается, ответ несёт то, что
хранится. `rev` назначает сервер: +1 за каждую принятую запись. Повтор той же раскладки
ничего не пишет и не будит другие устройства.

Запись условная (`prefs_repo.update_pref`, compare-and-set): «прочитал, решил, записал»
выполняется как `UPDATE … WHERE updated_at = <прочитанная версия>`; если другая вкладка
успела раньше, решение принимается заново по свежей строке (до 5 попыток, затем `409`).
Два окна браузера не затирают друг друга: более поздняя по `at` правка побеждает при любом
порядке прихода.

Сброс («Окна → Сбросить размеры») — не удаление, а запись пустой раскладки с новой `rev`
(`PUT null` для ключа `windows` делает то же, `prefs.put_windows`): другие устройства видят его по `rev` как любую
правку. Когда сохранять нечего — ничего не пишется; пульт без сохранённого работает по
умолчанию. Код: `window_prefs.parse` (форма `Windows`/`WindowBox`), `window_prefs.merge`
(что записать поверх сохранённого).

Клиент — `static/js/shell/layout.js` (без DOM, `createLayout({read, write, ...})`): читает
настройку при старте (не прочиталась за 2 с или ошибка — положение по умолчанию), пишет через
0,5 с после последнего движения и при уходе со страницы. «Подтверждено» — только то, что
сервер вернул в ответе: ответ 200 на отвергнутую правку не делает своё положение
подтверждённым (берётся положение сервера), а не отправленные правки не подтверждены никогда.
Не сохранилось — окна возвращаются в последнее подтверждённое положение (не в начальное, если
первая правка прошла), выводится честная подсказка. Тема `prefs` из потока подтягивает решение
другого устройства, в том числе сброс, по `rev` (`layout.remote()`); окно в движении не трогается.

## Приёмка (§13.1) — браузерный тест

`tests/unit/test_console_live_store_browser.py` (job `console-e2e`), обе ширины 375 и 1280:

- первое содержимое доски после перезагрузки (тёплый кеш) ≤ 1 с;
- сигнал темы `tasks` → один запрос `queue/changes?since=`; изменённая и новая карточка видны
  ≤ 2 с; фокус на изменённой карточке и прокрутка не теряются, вне двух карточек и счётчиков
  ни одной мутации DOM, сдвиг макета 0;
- поиск во входящих прячет загруженные строки ≤ 100 мс, не дожидаясь сервера;
- сигнал темы `inbox` без изменений → запрос с `since=<etag>`, ноль мутаций DOM;
- правка строки видна ≤ 2 с; новая строка при прокрученной ленте ждёт под «Новых: N»,
  прокрутка на месте, сдвиг макета 0;
- чужая правка во входящих не сбрасывает выбранный фильтр, набранный поиск (черновик), фокус
  с выделением и прокрутку;
- событие, случившееся во время обрыва потока, видно ≤ 2 с после переподключения.

## Имена в коде (сервер)

- `live_hub.py`: `bump`, `version`, `topic_versions`, `reconnects`, `wait_since`, `listening` —
  счётчики NOTIFY, переподключения LISTEN, состояние LISTEN и ожидание.
- `live_ticker.py`: `Ticker` (`after`, `check`), `Snapshot` (`covers`), `attach`, `detach`, `FULL_S`;
  `live_hub.wake`.
- `live.py`: `_reader` (общее чтение тика по сигналам), `_journal`, `_late_commit` (`TAIL`, `TAIL_EVERY`);
  `live_repo.events_between`.
- `live_topics.py`: `PROBES`, `WAKES`, `woken`, `probe`, `probe_all`; `live_repo.py`: `last_inbox_event_id`,
  `inbox_items_version` (`FEED_ITEMS`), `prefs_version`, `changed_tasks`.
- `queue_changes.py`: `queue_changes` (`MAX_EVENTS`), маршрут `get_queue_changes`, контракт
  `QueueChanges`; `tasks_service.load_items` → `tasks_repo.tasks_by_keys`.
- `prefs.py`: `get_prefs`, `put_pref`, `read_prefs`, тело `PrefValue` (`value`, `updated_at`), `CHANGED_ELSEWHERE`;
  `prefs_repo.py`: `prefs_with_versions`, `version_text`, `put_pref_seen`, `update_pref`, `put_pref`, `delete_pref`;
  модель `ConsolePrefRow` (`vera_shared/db/models_console.py`).

### Questions on the desktop

The owner desktop reads `GET /console/api/desktop/questions` once per refresh.
Refreshes that arrive while one read is in flight wait for it and are served by a
single read after it (`store.reread`). On the server `load_open` and `load_board`
share one running computation of the board between requests that started from the
same journal revision (`dashboard/shared_read.py`, `SharedRead`; the revision is
`live_repo.last_event_id`). The summary `desktop/attention` and the questions are
asked on the same live event, so the board is built once for both. A successful
result is kept for up to 2.5 seconds within the same 2.5-second time window.
A request that has seen a newer journal event starts its own computation immediately;
errors are never cached. Time windows prevent stale lease and waiting-time projections
(`test_shared_read.py`).
The attention summary keeps a successful snapshot for up to 2.5 seconds, keyed
by journal revision and time window. Overview only shares an in-flight read:
presence, timeline and registry changes can occur without a task journal event.
The stuck view reads current task timestamps directly for the same reason. Queue changes
cache only identical cursor/options and still load only changed card keys.
Owner questions share the board projection with attention. These caches live in
one dashboard process and introduce no configuration flags.
`get_owner_questions` serves the `OwnerQuestions` response containing individual
`OwnerQuestion` entries, built by `owner_questions` from the same owner-visible
board projection. This read-only contract is separate from the full task detail.
The existing owner-session guard, board ordering, `asks_owner` filter, open
question status and text masking are the same as before. The endpoint loads
attention as a batch and fetches the matching question rows in one query, rather
than asking for each complete task card (its history, estimates and accounting).
Only an uncertain answer submission needs a separate detail read to verify its
outcome. Confirmed answers are removed immediately. A failed read keeps drafts
and the previous list with the standard stale notice. A confirmed expired 401
keeps the draft under the existing session notice (see console-typed-text.md);
403 clears private questions and shows access denied. A revoked/unknown 401
clears the screen and redirects to sign-in. Task queue delta keys invalidate
related cached details. Displayed cards and the desktop refresh in parallel
with the queue; only displayed details bypass their cache before the delta arrives.
Full/unknown updates retain the broad cache invalidation fallback. The
`invalidateNonTaskReads` helper refreshes widget caches without clearing other task details.
