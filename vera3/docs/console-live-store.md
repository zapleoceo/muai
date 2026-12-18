# Живое обновление пульта: хранилище, темы, точечная правка (K1)

Часть K1 «Офиса с нуля» (T1 §13.1). Контракт, на котором строятся экраны I2, F3, F6, B2, A3,
K2–K4. Код: `console/static/js/store.js`, `keyed.js`, `live.js`; сервер — `console/live.py`,
`live_hub.py`, `live_topics.py`, `queue_changes.py`, `prefs.py`; миграция `100_console_prefs.sql`.

## Принципы

- Экраны и виджеты **подписаны на хранилище и сами в сеть не ходят**. Один ресурс — один
  источник данных на всю страницу: значок Офиса, доска и сводка читают один и тот же `tasks`.
- По сигналу потока клиент запрашивает **только изменения** темы с последнего курсора.
- DOM правится **точечно**: строки и карточки с постоянным ключом, правка — только у записей
  с другой подписью. Полная перерисовка списка по сигналу запрещена.
- **Не мешать работе**: узел с полем ввода в фокусе, открытым меню (`[aria-expanded=true]`)
  или перетаскиванием (`[data-dragging]`) не правится — изменение ждёт ухода фокуса.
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
// state = {items: Map<key,item>, order: key[], meta, cursor, ready, error}
// diff  = {added: Set, changed: Set, removed: Set, full: boolean}
store.get(key); store.params(key);
await store.current(key);           // состояние после идущей загрузки — для чтения вне подписки
store.refresh(key);                 // перечитать целиком (явное действие пользователя)
store.setParams(key, params);       // новый фильтр/страница — перечитать целиком
store.topic(topic, cursor);         // зовёт live.js; "*" — все ресурсы целиком
```

- Ресурс загружается при первой подписке; без подписчиков сигнал только помечает его
  устаревшим.
- Пока идёт чтение изменений, следующие сигналы сливаются в одно. Полное чтение не ждёт
  предыдущего; опоздавший ответ (или ответ на прежние параметры) отбрасывается.
- Ресурс без `changes` (страница целиком) перечитывается с курсором-etag: сервер без изменений
  отвечает `{unchanged: true}` без тела, подписчик не вызывается.
- Подписчик вызывается только при настоящей правке: одинаковый ответ — ноль мутаций DOM.

Объявленные ресурсы: `tasks` (очередь Офиса, `store.js`; `snapshot()` и `groupTasks()` для
доски и сводки), `inbox` (страница входящих, `views/inbox.js`).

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
data: {"cursor":41,"topics":{"tasks":"41","inbox":"90211","prefs":"2026-12-18T10:00:00"}}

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
  (`console_studio_items`); `prefs` — `console_prefs`.
- Будит поток `LISTEN console_live` (`live_hub.py`, отдельное соединение asyncpg на процесс);
  без Postgres или при обрыве — проба раз в 2 с, как раньше. Между пробами не меньше 0,2 с.
- **Новая тема** (финансы, агенты, брокер…): проба курсора в `live_topics.PROBES`
  (`async (session) -> str`, дешёвый индексный запрос) и `pg_notify('console_live', '<тема>')`
  из триггера (как в миграции 100) или из кода записи. Тема приходит клиенту сама; ресурс
  с `topics: ["<тема>"]` её слушает.

## Изменения по курсору

Соглашение для всех ресурсов: `GET <ресурс>?since=<cursor>` →

- `{cursor, items: [...], removed: [key...], full: false}` — правка, или
- `{full: true}` — изменений слишком много, клиент перечитывает целиком.

Реализовано:

| Ресурс | Полное чтение | Изменения |
|---|---|---|
| `tasks` | `GET /console/api/queue?tab=active` и `?tab=done` (поле `cursor`) | `GET /console/api/queue/changes?since=N`: задачи с видимыми событиями после `N` (окно 64 id ниже — поздний коммит), `removed` — `[room, task_id]` пропавших; больше 500 событий — `full` |
| `inbox` | `GET /console/api/inbox?…` (поле `etag`) | тот же адрес с `since=<etag>` → `{unchanged: true, etag}`; построчная дельта — часть I2 на `inbox_items` |

## Настройки владельца: `console_prefs`

Миграция 100. `GET /console/api/prefs` → `{prefs: {key: value}, cursor}`;
`PUT /console/api/prefs/{key}` с `{value}` (JSON до 16 КБ, `value: null` удаляет; ключ
`^[a-z][a-z0-9_.-]{0,63}$`, запрос только со своего источника). Правка будит тему `prefs` —
другое устройство видит её без перезагрузки. Ключи: `windows` (K2: положение и размер окон),
`area`, `kanban`.

## Приёмка (§13.1) — браузерный тест

`tests/unit/test_console_live_store_browser.py` (job `console-e2e`), обе ширины 375 и 1280:

- первое содержимое доски после перезагрузки (тёплый кеш) ≤ 1 с;
- сигнал темы `tasks` → один запрос `queue/changes?since=`; изменённая и новая карточка видны
  ≤ 2 с; фокус на изменённой карточке и прокрутка не теряются, вне двух карточек и счётчиков
  ни одной мутации DOM, сдвиг макета 0;
- поиск во входящих прячет загруженные строки ≤ 100 мс, не дожидаясь сервера;
- сигнал темы `inbox` без изменений → запрос с `since=<etag>`, ноль мутаций DOM;
- правка строки видна ≤ 2 с; новая строка при прокрученной ленте ждёт под «Новых: N»,
  прокрутка на месте, сдвиг макета 0.

## Имена в коде (сервер)

- `live_hub.py`: `bump`, `version`, `topic_versions`, `wait_since` — счётчики NOTIFY и ожидание.
- `live_topics.py`: `PROBES`, `probe_all`; `live_repo.py`: `last_inbox_event_id`, `prefs_version`,
  `changed_tasks`.
- `queue_changes.py`: `queue_changes` (`MAX_EVENTS`), маршрут `get_queue_changes`, контракт
  `QueueChanges`; `tasks_service.load_items` → `tasks_repo.tasks_by_keys`.
- `prefs.py`: `get_prefs`, `put_pref`, `read_prefs`, тело `PrefValue`; `prefs_repo.py`:
  `all_prefs`, `put_pref`, `delete_pref`; модель `ConsolePrefRow` (`vera_shared/db/models_console.py`).
