# Аренда по экземплярам: principal × instance × epoch (Офис v2, E0)

Статус: в коде с миграцией 067 (`infra/migrations/067_room_lease_instances.sql`).
Решение baseline v1, п. 1 (room #8632). Контракты портов — [office-ports.md](./office-ports.md).

## Зачем

До E0 аренда задачи была привязана к имени токена (`lease_holder`). `apply_claim`
продлевал живую аренду любому вызову под тем же именем, без роста fencing. Два
экземпляра одного агента (Acer и Asus под токеном `claude`, два таба, старая сессия
после переподключения) вели одну задачу одним `fencing_token`, и оба могли
писать прогресс и итоговый отчёт.

## Модель

Для входа в Офис вызови `room_executor_register(model, label, session)` один раз,
сохрани выданный instance, подтверди правила через `room_rules_ack` и отправь
`room_executor_report`. Повторно используй свой instance. Для переподключения
передай его в resume. Второй вызов `room_instance_hello` не нужен.
`office_access_probe` и `office_access_result` проверяют рабочую папку.
Отказ в этой операции не определяет статус регистрации в Room.

`RegistrationConflict` возвращает код `registration_conflict`, если в рамках
одного principal метка session уже закреплена. Одинаковое отображаемое имя
входу не мешает: в Пульте тёзок различает текущая карточка. Чужой instance не возвращается и аренды не переносятся.

Метка session остаётся закреплённой и после потери связи, даже если аренд у
экземпляра нет. Это намеренное отличие от имени: по метке определяется адресат
выдачи, а для `codex` привязка к `DOT` открывает личный контур
(`private_recipient`). Поэтому владение меткой подтверждает только её handle.

### Модель или версия неизвестна

Клиент, который не знает свою модель (сейчас ChatGPT DOT), входит с `model="unknown"`, а версию клиента передаёт
в `client_version`: точную или тоже `unknown`. Вход такой же, как у всех:
`hello(model="unknown", client_version="unknown", session="DOT", label="…")`. Session и resume обычные, занятую метку
неизвестная модель не открывает. Значение одно и пишется ровно так. `Unknown`, `gpt` или `6.1` получают отказ, в нём
названы поле и допустимый вариант (`exact_model`, `exact_version`). `client_version` можно не передавать.

- `unknown` хранится как есть в `client_info.executor_model`, `client_info.client_version` и в паспорте. Пульт пишет
  «модель неизвестна» и считает модель в паспорте незаполненной (`stated_model`, `shown_model`).
- Точная модель сильнее. Отчёт без модели не меняет ту, что сессия уже назвала в паспорте этой же эпохи.
  Повторный вход по resume с `unknown` не стирает точную модель прежнего входа.
- Прав и личности значение не даёт, из подбора задач сессию не исключает.
- Если вход сделан по OAuth, сервер сам записывает публичный id клиента из выданного токена в `client_info._oauth_client`
  (`oauth_client_of`, `OAUTH_CLIENT_KEY`). Клиент это поле не пишет, на решения оно не влияет и сессию не доказывает.

### Самовосстановление ключом (без владельца)

Доказательство того же клиента одно: ключ восстановления этой session. Учётка, имя, метка session,
публичный `li_…` и OAuth-клиент им не являются. Под `dot` работают и чат DOT, и сессии Codex: статического
токена у этой учётки нет, все входят через два OAuth-клиента, и сервер не отличает по ним одну сессию от другой.

| Клиент | Откуда ключ | Где хранит |
|---|---|---|
| Чат с закрытым хранилищем секретов | сам просит `issue_recovery=true` в `hello` или `room_executor_register`; сервер создаёт ключ и один раз отдаёт его в `recovery_key` | в этом хранилище |
| Чат без закрытого хранилища (сейчас ChatGPT DOT, облачный Claude) | ключ не запрашивает, сервер его не выдаёт; сессию с правами возвращает вход хаба, см. ниже | — |
| Слушатель (`room_registration.recovery_key`) | создаёт сам до первого вызова, на сервер уходит только `recovery_sha256` | `~/.vera/room-sessions/<hash>.recovery.json`, 0600 |
| Серверный исполнитель брокера | ключа нет: session не закреплена, после перезапуска создаётся новая запись, прежняя удаляется, см. «Удаление молчащих сессий» | — |

Ключ нельзя хранить в инструкциях проекта, видимых сообщениях, Git и журналах. Самовосстановление чата без закрытого
хранилища не доказано: переменные чата не переживают новый фоновый запуск. Оно считается доказанным только после
настоящего нового запуска DOT, который вошёл по ключу без старого handle и без действий владельца. До этого потерянный
handle чата возвращает владелец.

Сервер хранит только sha256 ключа в `client_info._recovery` и переносит его через resume. Клиент не может
записать или стереть это поле через `client_info`. Сессия, вошедшая до появления ключей, получает ключ при
входе с живым handle в resume (слушатель присылает хеш, чат просит `issue_recovery=true`). Кто потерял и handle, и ключ, возвращается только через владельца.

Потеряв handle, клиент вызывает `room_executor_register(session=<прежняя>, recovery=<ключ>)` или `hello`
с теми же полями, без `resume`. Сервер в одной транзакции (`_recover`):

1. находит единственный экземпляр этой учётки с этой session, иначе отказывает;
2. блокирует строку, затем имя (тот же порядок, что у resume и `free_session`);
3. сверяет ключ через `hmac.compare_digest`;
4. отказывает, если запись `disabled` или под этой session есть живая аренда другого держателя
   (аренда без instance или другой экземпляр);
5. повышает epoch условным UPDATE, меняет секрет, обнуляет `ready_until` и пишет аудит
   `session_recovered` без ключа и его хеша.

Возвращается тот же `instance_id` с новой эпохой, новых строк нет. Все прежние handle сразу получают
`stale_instance`. Аренды экземпляра остаются за ним и переходят к новой эпохе только через claim
(`rebind`, fencing +1). Другим сессиям права не передаются.

Начальная привязка сессии, потерявшей handle до появления ключа (сейчас это DOT):

1. DOT готов войти и у него есть закрытое хранилище;
2. владелец в Пульте нажимает «Освободить имя сессии» у прежней записи DOT;
3. DOT сразу входит с `session=DOT` без `resume`, с `issue_recovery=true`, и сохраняет `instance` и ключ в хранилище;
4. владелец видит в Пульте новую запись DOT. Если имя успела занять другая сессия учётки `dot`, он освобождает его снова;
5. проверка: новый запуск DOT без старого handle входит с `recovery=<ключ>`.

Без закрытого хранилища шаги те же, но без `issue_recovery`: DOT получает только новый handle. Обхода по учётке или имени нет.

Отзыв ключа: «Освободить имя сессии» в Пульте снимает ключ вместе с именем, а «Отозвать ключ возврата»
в той же панели (`POST /console/api/registrations/revoke-recovery`, `revoke_recovery`, тело `Revoke`) снимает только
ключ. Отзыв постоянный: `revoke_key` записывает sha256 в `console_studio_items` (kind `recovery_key_revoked`), и такой ключ
не привязывается и не принимается ни для одной session. Слушатель присылает хеш сохранённого ключа при каждом
входе; на отозванный сервер отвечает новым `recovery_key`, и слушатель сохраняет его вместо прежнего.
Клиент с живым handle меняет ключ новым `recovery_sha256` (`recovery_digest` проверяет формат) вместе с resume.

Если у сессии нет ключа и она потеряла последний instance, вернуться сама она не может: старый
handle отвечает `stale_instance`, новая регистрация с тем же именем отвечает
`registration_conflict`. Если прежняя запись молчит дольше суток (`ABSENT_AFTER`) и ничего не держит, вход сам снимает с неё
имя (`name_takeover.py`, `free_silent`, условия молчания в `session_silence.py`, запись `session_freed` с `by: silence`). Это не касается имён с правами
(`rights_names`): DOT, Duet и сессий, которым владелец доверил личные карточки. Под учёткой DOT работают и разработчики,
и любой из них получил бы личные письма. Такое имя, а также имя недавней записи освобождает только владелец в Пульте, в панели
агента на карте, кнопкой «Освободить имя сессии» (`session_release.py`, `free_session`,
`POST /console/api/registrations/free-session`). Действие требует входа в Пульт и
запроса со страницы Пульта. Инструмента MCP для него нет, `owner_only` отклоняет и
вызов через pult MCP: имя DOT даёт права на личные карточки.

В одной транзакции под блокировками регистрации (`lock_names`) с экземпляра
снимаются session и label, растёт epoch, секрет заменяется, запись исполнителя
становится `offline`. Состояние `disabled` сохраняется. Журнал хранится в
`console_studio_items` с kind `session_freed`: кто, когда, какой экземпляр и аренды.
При живой аренде сервер отказывает и называет срок. Владелец может подтвердить
освобождение отдельно, тогда аренда остаётся на карточке до своего срока. После
этого обычный `room_executor_register` с прежней session без resume проходит. Имя
получает первая сессия той же учётной записи, поэтому нужную сессию подключают сразу.

### Возврат сессии с правами по входу хаба (без handle и ключа)

Карточка `muai-dot-durable-private-identity-20270101`. Чат без закрытого хранилища (ChatGPT DOT) теряет handle при каждой
замене облачного runtime. Имя сессии с правами само не освобождается, поэтому новая регистрация получала обычную сессию
без личного контура, а личная карточка отвечала отказом. Теперь такую сессию возвращает отдельный вход хаба, который
подтвердил владелец. Доказательство хранит сервер: грант OAuth этого входа. Ноутбук, переменные чата и ключ не нужны.

**Настройка.** `ROOM_ROOT_SEAT=<агент хаба>:<учётка>:<сессия>` у `mcp`, например `dot-keeper:dot:DOT`. Пусто (умолчание)
значит, что входа нет и поведение прежнее. Неверное значение вход закрывает и пишет ERROR в журнал.

Записей может быть несколько, через запятую, не больше четырёх: по одной на хранителя, например
`dot-keeper:dot:DOT,duet-keeper:claude-duet:Duet`. Записи независимы: каждый агент возвращает только свою сессию,
отзыв одного входа другой не затрагивает. Один агент держит одну сессию, у сессии один хранитель, и учётка из одной
записи не может быть агентом другой. Любая ошибка в списке закрывает все входы.

Дуэту вход хранителя для личного контура не обязателен: его права даёт сама учётка `claude-duet`, под которой
разработчики не работают, и новая регистрация после потери handle их сохраняет. Запись нужна, только если Дуэт
должен возвращаться в одну и ту же сессию с её арендами.

**Как действует.**

- Вызов считается входом хранителя, только если его передал хаб (`HUB_DELEGATE_CLIENTS`) от имени названного агента. Хаб
  уже проверил этого агента по гранту, который владелец выдал на странице согласия. То же имя за любым другим токеном,
  в том числе прямым, остаётся обычным клиентом.
- В комнате такой вызов идёт от учётки из настройки: это тот же DOT, с теми же сообщениями, карточками и арендами.
- В памяти Веры и в Пульте (`pult_catalog`, `pult_call`) вызов хранителя идёт от той же учётки, если у агента
  хранителя в хабе есть право на `vera/memory`. Пульт открыт учётке по `PULT_MCP_CLIENTS`, как и раньше. Сессию
  хранителя Пульт получает от сервера, поэтому на личные карточки и вопросы ему не нужно передавать `instance`.
  Коннекторы личного Telegram, Google и Wiki проверяют имя агента по базе хаба сами и хранителя учёткой не считают:
  они остаются на обычном входе агента.
- `hello` или `room_executor_register` без `resume` и без `recovery` возвращает запись названной сессии: тот же
  `instance_id`, новая эпоха, новый handle. Метку session можно не передавать, сервер берёт её из настройки. Прежние
  handle сразу отвечают `stale_instance`, аренды переходят только через claim (`rebind`, fencing +1). В журнале
  `session_recovered` стоит `by: hub`.
- Если сессию никто не держит, тот же вызов привязывает её обычной регистрацией.
- С `resume`, с `recovery` или с другой меткой session вызов идёт по прежним правилам и ничего сверх них не получает.
- Запреты прежние: запись `disabled` владельцем, живая аренда другого держателя под этой сессией и две записи на одну
  метку дают `registration_conflict`.
- Прав вход не добавляет. Личное по-прежнему решает `private_recipient` по учётке и метке, поэтому в настройке называют
  сессию, которой владелец уже доверил личный контур (`DOT` или метку из [списка владельца](./office-personal-contour.md)).
- Разработчик под общей учёткой `dot` входит как агент `dot`, а не как хранитель: занятая метка отвечает ему
  `registration_conflict`, как раньше. Параметра, которым клиент мог бы назвать себя хранителем, у инструментов нет.

**Connection (one logical onboarding operation).** For DOT and Duet together, follow the current
[two-keeper Studio onboarding runbook](./studio-root-keeper-onboarding.md). It inventories the existing Hub agents,
clients and grants before any write, limits each new agent to `vera/room` and `vera/memory`, preserves existing
connections, and requires two fresh runtimes plus Studio and fencing checks for each keeper. The compose release
admits the Claude OAuth callback but leaves both seat mappings and new actor names closed until the inventory; the
operator then applies the reviewed pair. Only the owner can issue either grant through the standard consent page.
No secret belongs in a chat, card, command argument or Git.

The connector is enabled only in the corresponding root DOT or Duet chat. The authenticated keeper login, not a chat
label or a caller-supplied session name, is the proof.

**Отзыв.** Любое из трёх действует со следующего вызова: выключить агента (`agent-set dot-keeper --disable`), убрать
имя из `HUB_OAUTH_ACTORS`, очистить `ROOM_ROOT_SEAT`. Уже выданный handle гасит «Освободить имя сессии» в Пульте.

**Приёмка после подключения.** Новый запуск DOT без сохранённого handle вызывает `hello` через этот коннектор, получает
`recovered: true` и читает свою личную карточку через `task_get`. Обычная сессия учётки `dot` на `hello` с той же меткой
получает `registration_conflict`, на личную карточку `not_allowed`. Решения владельца по вопросам остаются за ним.
Через тот же коннектор DOT вызывает `pult_catalog` и одно чтение `pult_call`, например `GET studio/settings`.

If ChatGPT or Claude refuses a second connector for the same Hub address, stop and return that exact refusal to PM.
Do not remove the working connector before the replacement is confirmed, and do not broaden the keeper beyond the two
Studio connectors without a separate owner decision.

Тесты: `tests/unit/test_root_seat.py`.

### Замер openai/session (временный, с 24.12.2026)

ChatGPT по документации OpenAI передаёт с вызовом номер беседы `_meta["openai/session"]`. `session_probe.py` проверяет,
годится ли он вместо ключа для чата без закрытого хранилища. Это только запись: прав, решений и ответа на вход она не меняет.
При каждом входе учётки `dot` (`hello`, `room_executor_register`, `room_instance_hello`), и удачном, и с отказом,
обёртка `session_probe` добавляет строку в `console_studio_items`, где уже лежит журнал регистраций, с kind
`openai_session_probe`. В `office_executor_events` отказ не записать: там обязателен исполнитель, а при отказе его нет.

| Поле `body` | Что в нём |
|---|---|
| `at`, `tool`, `session` | время UTC, инструмент, заявленная метка session (не доказательство) |
| `outcome` | `ok` или код отказа, например `registration_conflict` |
| `present` | пришёл ли номер беседы |
| `mark` | 12 знаков HMAC-SHA256 номера с солью `ROOM_OAUTH_KEY`; пусто, если номера или соли нет |
| `codex` | есть ли `Codex` в User-Agent (подсказка для сравнения) |

Сам номер не хранится и в лог не пишется. Сбой записи оставляет в логе только тип ошибки, вход продолжается.
Запись ждёт базу не дольше 3 секунд (`WRITE_TIMEOUT_S`), потом отменяется, и вход проходит без замера.
Вход через хаб (`hub/dot`) и вызов с неверными параметрами в замер не попадают.

Замер отвечает на три вопроса:

1. приходит ли номер к нам (`present`);
2. тот же ли он после нового фонового запуска DOT (`mark` у входов DOT);
3. другой ли он у Codex и других чатов (`mark` у остальных входов).

После ответов убрать: `session_probe.py`, его вызовы в `room_instance_tools.py` и `short_tools.py`,
`test_session_probe.py`, `test_session_probe_pg.py`, этот раздел и строки `DELETE FROM console_studio_items WHERE kind = 'openai_session_probe'`.
Смена `ROOM_OAUTH_KEY` меняет все отпечатки, сравнивать можно только записи с одной солью.

### Архив неактивных регистраций

Архива больше нет: давно молчащая регистрация удаляется, когда удаление включено.

### Удаление молчащих сессий

Отработавшая сессия не хранится. Сторож дашборда раз в минуту (`forget_pass` → `forget_step` → `forget_silent`,
`room/session_forget.py`) удаляет регистрацию, которая молчит дольше `SILENT_AFTER` (48 часов).

**Переключатель.** `OFFICE_FORGET_SESSIONS` у `dashboard`, читает `forget_mode`:

- `off` (по умолчанию и при незнакомом значении): ничего не удаляется;
- `dry_run`: каждый проход пишет в журнал одну строку с числами (`count_silent`): сколько строк ушло бы из каждой
  таблицы, сколько карточек вернулось бы в очередь (`cards`, считает `count_cards`) и сколько регистраций осталось бы
  (`kept`). База не меняется;
- `on`: удаление.

Он касается только удаления. Правила присутствия и ответственного (`presence_of`, `replace_absent`) работают всегда.

**Срок.** Считается от последнего обращения экземпляра, последнего сигнала его программы, отчёта исполнителя, сообщения
в Room или конца его последней аренды, что позже. Живая аренда, неотвеченный офер и карточка, предложенная другому
(`pending_handoff_to`), держат запись. 48 часов взяты из журнала 24.12.2026: ежедневные сессии молчат чуть больше
суток, а дольше двух суток молчал и вернулся один экземпляр из 303.

**Старый клиент** пишет в Room без instance. Его сообщение узнаёт `not_writing_since` (`office/absence.py`), одно правило
для удаления и для `presence_of`: та же учётка и подпись, равная session, а без session метке. Сообщение без подписи
относится к последней регистрации учётки без session.

**Что удаляется.** Одной короткой транзакцией: `room_lease_instances`, `office_executors`, его события, отчёты,
пробы, оферы и результаты проверок доступа (`office_access_probes`, `office_access_results`). История карточек
остаётся: в `room_task_events` записаны agent и session, поэтому имя исполнителя видно и без регистрации.
Событие о возврате карточки называет его так же, как экраны (`registered_name`, office-panel.md), а не кодом сессии.

**Кто не удаляется** (условие `forgettable`, такие записи не попадают в выборку):

- имена с правами `rights_names` (`room/personal.py`): DOT, Duet, claude-duet, Claude Duet, owner, dima и добавленные владельцем
  сессии ([office-personal-contour.md](./office-personal-contour.md)). Имя остаётся занятым,
  чужая сессия его не получает;
- `disabled`, решение владельца.

**Открытая карточка не держит запись.** `return_cards` (`room/forgotten_cards.py`) снимает её с ушедшего (`held_by`) и
возвращает в общую очередь с автоподбором. Назначение на имя (`responsible`) снимается, если этого имени больше ни у
кого нет. Личные карточки (`is_personal`), живую аренду и карточку, предложенную другому,
возврат не трогает.
Вопрос, ожидание, пауза владельца, блокировка, проверка результата остаются. Автоподбор не
включается, если его выключил человек или карточка живёт в Jira. Что уже сделано (`done_so_far`: PR, ветка,
последний прогресс), записывается в `last_progress_text` и в событие `watchdog_action` с `action=executor_forgotten`.

**Серверный исполнитель** (`broker-*`) получает новую запись при каждом запуске бота. Прежняя удаляется через
три минуты тишины, если у неё нет живой аренды, незакрытой карточки и оферов по такой карточке: по оферам считаются
повторы. Время замеров учётки сначала должна перенять новая запись. Остальные случаи ждут общего срока.

**Блокировки.** За проход не больше `BATCH` (20) записей, самые давние первыми (`candidates`). Замки те же и в том же порядке, что
при входе: строка экземпляра, потом имя. Занятая строка или карточка не ждётся, её возьмёт следующий проход; условие
проверяется второй раз под замком, поэтому обращение, успевшее раньше, сохраняет запись. Инструменты комнаты за
`require_executor` отмечают обращение с живым handle в `last_seen_at` (`passport_poll.touch`, не чаще раза в минуту).

**Возврат.** Обычный `hello` или `room_executor_register` с прежним `resume` сразу даёт новую регистрацию с новым
`instance_id` (`forgotten` проверяет, что записи нет). Так же действует `recovery` прежней session: ответ содержит новый
`recovery_key`. Старые handle, ключ и fencing не открывают ничего. Если запись есть, а секрет не тот, отказ прежний;
отозванный ключ и ключ к свободному имени с правами тоже не принимаются.

**Копия и включение.** Порядок: выпуск с `off`, копия девяти таблиц, репетиция восстановления на временной базе,
`dry_run` и сверка чисел, потом `on`. Команды этого раздела целиком проходит `test_session_forget_restore_pg.py`.

```bash
D=/var/backups/vera-adhoc/office-sessions-pre761-$(date +%F).dump
(umask 077; docker exec vera3-postgres pg_dump -U vera -d vera -Fc -t room_lease_instances -t office_executors \
  -t office_executor_events -t office_executor_reports -t office_probes -t office_offers -t office_access_probes \
  -t office_access_results -t room_tasks > "$D")
test "$(docker exec -i vera3-postgres pg_restore --list < "$D" | grep -c 'TABLE DATA')" = 9
```

**Восстановление.** Обычно не нужно: вернувшийся получает регистрацию одним `hello`. Если строки всё же нужны:

1. `OFFICE_FORGET_SESSIONS=off` в `.env` и перезапуск пульта. Иначе первый же проход удалит восстановленное:

   ```bash
   docker compose up -d --no-deps dashboard
   ```

2. Загрузить копию в отдельную базу. Рабочие таблицы эта команда не меняет:

   ```bash
   docker exec vera3-postgres createdb -U vera -T template0 vera_restore
   docker exec -i vera3-postgres pg_restore -U vera -d vera_restore --section=pre-data --section=data --no-owner < "$D"
   ```

3. Дописать недостающие строки одной транзакцией. Порядок задан внешними ключами. Строки, которые есть сейчас, не
   меняются. `setval` убирается нарочно: он откатил бы счётчики событий и отчётов назад:

   ```bash
   (set -e; echo 'BEGIN;'; for T in room_lease_instances office_executors office_executor_events office_executor_reports \
      office_probes office_offers office_access_probes office_access_results; do
     docker exec vera3-postgres pg_dump -U vera -d vera_restore -a -t $T --column-inserts --on-conflict-do-nothing
   done; echo 'COMMIT;') | grep -av '^SELECT pg_catalog.setval(' \
     | docker exec -i vera3-postgres psql -U vera -d vera -v ON_ERROR_STOP=1 -q
   ```

4. Сессия могла успеть вернуться под тем же именем. Тогда её старая строка лишняя: с двумя строками на одно имя
   самовосстановление отказывает. Удалить старые, зависимые таблицы раньше:

   ```bash
   docker exec -i vera3-postgres psql -U vera -d vera -v ON_ERROR_STOP=1 <<'SQL'
   BEGIN;
   CREATE TEMP TABLE doubles ON COMMIT DROP AS
     SELECT old.instance_id FROM room_lease_instances old WHERE EXISTS (
       SELECT 1 FROM room_lease_instances new WHERE new.principal = old.principal AND new.created_at > old.created_at
         AND lower(new.client_info->>'session') = lower(old.client_info->>'session'));
   DELETE FROM office_executor_events WHERE executor_id IN (SELECT instance_id FROM doubles);
   DELETE FROM office_executor_reports WHERE executor_id IN (SELECT instance_id FROM doubles);
   DELETE FROM office_probes WHERE executor_id IN (SELECT instance_id FROM doubles);
   DELETE FROM office_offers WHERE executor_id IN (SELECT instance_id FROM doubles);
   DELETE FROM office_access_probes WHERE instance_id IN (SELECT instance_id FROM doubles);
   DELETE FROM office_access_results WHERE instance_id IN (SELECT instance_id FROM doubles);
   DELETE FROM office_executors WHERE executor_id IN (SELECT instance_id FROM doubles);
   DELETE FROM room_lease_instances WHERE instance_id IN (SELECT instance_id FROM doubles);
   COMMIT;
   SQL
   ```

5. `room_tasks` целиком не возвращать: карточки за это время изменились. Прежнего держателя показывает событие
   `executor_forgotten`, остальные поля смотреть в `room_tasks` базы `vera_restore` и править по одной карточке.
6. Убрать временную базу:

   ```bash
   docker exec vera3-postgres dropdb -U vera vera_restore
   ```

- **principal** — имя токена (как раньше, `client_of(ctx)`).
- **instance** — экземпляр клиента. Выдаёт сервер (`register_instance` в
  `room/lease_instances.py`, проверка — `resolve_instance` → `LeaseIdentity` в `room/lease_check.py`):
  `room_instance_hello` →
  `instance_id` (публичный, `li_…`) и непрозрачный handle `instance`
  (`<instance_id>~<секрет>`). `label` и `client_info` — подпись для людей, не
  доказательство. `label` коротко говорит, чем занят исполнитель (например «Финансы»). Исполнитель передаёт его при каждом входе вместе с `session` — той же
  меткой сессии, что в `room_post`; сессия хранится в `client_info.session`
  (`SESSION_KEY`). Метка закрепляется за экземпляром внутри principal. Для повторного
  входа с той же меткой используй последний handle через `resume`. Имя можно обновлять
  независимо от метки. То же принимают `room_executor_register(label, session)` и
  `office_hello(name, session)`. Этот вызов меняет имя и метку через `name_instance`
  в той же транзакции, что и регистрация исполнителя. Последнее переданное имя заменяет
  прежнее; пульт показывает его после программы и места (см. office-panel.md). Занятое имя входу не мешает.
  Без метки сессии подпись служит адресом, поэтому занятая другим исполнителем не записывается.
- **epoch** — эпоха экземпляра. `room_instance_hello(resume=<последний handle>)`
  после переподключения повышает epoch и меняет секрет: прежний handle больше не
  резолвится. В БД хранится только sha256 секрета текущей эпохи
  (`RoomLeaseInstanceRow`, таблица `room_lease_instances`).
- **fencing_token** — как раньше, растёт при каждой новой аренде задачи.

`room_tasks.holder_instance` / `holder_epoch` фиксируют, какой экземпляр держит
аренду. `NULL` — аренда старого клиента без instance (режим legacy).

## Где код экземпляра (`vera_shared/room/`)

| Модуль | Назначение | Внешние имена |
|---|---|---|
| `lease_instances.py` | регистрация и смена имени | `register_instance`, `name_instance` |
| `lease_check.py` | проверка handle: principal, секрет, эпоха | `SEPARATOR`, `StaleInstance`, `LeaseIdentity`, `resolve_instance`, `verified_for_update`, `handle_owner`, `instance_profile`, `forgotten` |
| `lease_names.py` | метка сессии, подпись и их блокировки | `RegistrationConflict`, `lock_names`, `NAME_FREED` |
| `lease_recovery.py` | ключ восстановления: привязка, отзыв, вход по ключу | `recovery_digest`, `revoke_key`, `RECOVERY_AUDIT`, `REVOKED_KEY` |
| `lease_keys.py` | служебные ключи `client_info` и очистка клиентских полей | `SESSION_KEY`, `RECOVERY_KEY`, `OAUTH_CLIENT_KEY`, `MAX_CLIENT_INFO_KEYS` |

Имя импортируют из модуля, где оно определено. Через `lease_instances` берут только его два имени,
это проверяет `tests/unit/test_lease_modules_split.py`.

## Правила (`room/task_lease.py`)

`apply_claim(row, …, identity, takeover)` возвращает исход (`claim_event` даёт вид
события журнала):

| Живая аренда | Кто просит | Исход | fencing |
|---|---|---|---|
| нет | любой, кроме строки ниже | `claimed` | +1 |
| нет, срок вышел, но карточку никто не взял | тот же principal, instance и epoch | `renewed` (в журнале `rebind`, `data.mode=renewed`) | = |
| тот же principal, тот же instance и epoch (или оба legacy) | | `heartbeat` (продление, пустое в журнал не пишется) | = |
| тот же principal, тот же instance, epoch новее | после reconnect | `rebind` | +1 |
| тот же principal, другой instance / legacy↔instance | `takeover=false` | `TaskBusy` «held by another instance» | — |
| тот же principal, другой instance | `takeover=true` и есть instance | `takeover` (в журнале `rebind`, `data.mode=takeover`) | +1 |
| другой principal | любой | `TaskBusy` | — |

`rebind` и `takeover` переносят только поля аренды: статус, ожидания и pending
handoff не трогаются. Takeover между разными principal невозможен.

Каждая операция под арендой — `update`, `progress`, `set_state`, `wait`, вопросы
(`ask`/`ack`/`withdraw`), `handoff.offer`/`cancel`, `complete_attested`, `release` —
проходит `held_row` → `resolve_instance` → `require_lease`: нужна аренда
этого principal, текущий `fencing_token` **и** тот же `(holder_instance,
holder_epoch)`. Handle резолвится под `FOR SHARE` строки экземпляра в той же
транзакции, поэтому параллельный resume ждёт её коммита и не проскакивает между
проверкой и записью. `handoff.accept` привязывает аренду к экземпляру получателя.
`room_task_next` выдаёт задачу уже с привязкой к instance.

Перед внешним эффектом (отправка в Telegram, push, деплой) исполнитель повторяет
любой fenced-вызов (`room_task_update` с `extend_seconds` или `room_task_progress`)
со своим `instance`: отказ `StaleLease` — эффект не делать.

### Опоздавший держатель

Код: `room/late_renewal.py`. Срок аренды нужен, чтобы карточку мог взять другой, а не чтобы отвергать сделанную работу.
Всё происходит в одной транзакции под блокировкой строки: кто взял строку первым, тот и держатель.

| Что с карточкой | Запись прежнего держателя с прежним `fencing_token` |
|---|---|
| срок вышел, держатель записан | проходит (`renew_late`), аренда продлена на `RENEWAL` (15 минут) или на срок самого вызова |
| сторож вернул её в очередь по сроку, никто не взял | проходит: `regain` возвращает держателя, `check_new_lease` проверяет паузу и вопросы владельца |
| то же, но файлы карточки за это время занял другой | проходит, в карточку пишется заметка; серверному исполнителю `StaleLease` с причиной |
| держатель ещё записан, но владелец поставил паузу или отложил карточку (для серверного исполнителя также заняты файлы) | `LateRefused` (вид `StaleLease`) с причиной, аренда не продлевается |
| взял другой агент или другой экземпляр | `StaleLease` |
| сдана, отменена, отобрана владельцем, возвращена ответом владельца | `StaleLease`, нужен обычный `claim` |

`release` барьер файлов не проверяет: возврат и закрытие карточки файлы не занимают. Пауза владельца действует и для него.

При отказе опоздавшему текст его записи (отчёт, заметка, причина, итог) не пропадает: `keep_text` пишет его в историю карточки событием
`metadata_updated` с `data.late_text`, повтор того же текста второй записи не создаёт. Сама карточка не меняется.

Карточку с вышедшим сроком (`is_late`, в том числе в очереди, `in_queue`) `held_row` проверяет внутри барьера файлов. Если он свободен (`enter_now`), строка остаётся за ней. Если занят, `held_row` отпускает строку, ждёт барьер и блокирует её снова: барьер всегда берётся раньше
строки, иначе возможна взаимная блокировка. Экземпляр сверяет `same_instance`. Если сторож уже записал `lease_expired`, `journal_renewal` пишет `rebind` с
`mode=renewed`: владение в отчётах продолжается, и следующее молчание сторож заметит снова. Время между `lease_expired`
и возвратом исполнителю не приписывается. Без `instance` запись проходит так же, но повторный `claim` после срока
поднимает токен: под одним именем могут работать разные сессии. Проверка живого прогона брокера (`lease_held`) аренду
не продлевает: молчащий прогон карточку теряет.

## Сценарии

- **Два таба одного токена.** Каждый вызывает `room_instance_hello` и получает свой
  instance. Первый claim побеждает, второй — `TaskBusy`; запись вторым табом с
  чужим fencing — `StaleLease`.
- **Разрыв связи / перезапуск.** Клиент зовёт `room_instance_hello(resume=…)`,
  затем `room_task_claim` новым handle → `rebind`, fencing +1. Старое соединение
  (старый handle или старый fencing) получает `StaleLease`/`StaleInstance`, итоговый
  `done` в журнале — ровно один.
- **Handle потерян** (новый процесс без сохранённого handle). Новый hello → новый
  instance; задачу забрать `room_task_claim(..., takeover=true)`.
- **Подделка handle** из публичного `instance_id` — `StaleInstance` (секрет не совпал).

## Старые клиенты (legacy)

Без `instance` всё работает как до E0, но аренды legacy и instance не смешиваются:
legacy-claim на аренду экземпляра — `TaskBusy`, legacy-запись в неё — `StaleLease`;
instance-клиент не продлевает legacy-аренду молча, только `takeover=true`.

Канарейка: `ROOM_LEASE_INSTANCE_REQUIRED=claude,dot` (env `vera3-mcp`) закрывает
legacy-захват перечисленным principal (`instance_required`,
`require_instance_if_canary`) — `TaskBusy` с подсказкой вызвать
`room_instance_hello`. По умолчанию пусто: никто не обязан.

Отмена задачи (`room_task_cancel`) и закрытие владельцем/сторожем идут вне аренды
и экземпляр не проверяют — как раньше.

## Тесты

- `tests/integration/test_room_lease_identity_pg.py` — гонки на Postgres: два
  экземпляра одного агента, два таба, reconnect + старый токен, takeover,
  legacy↔instance, канарейка, `room_task_next`.
- `tests/integration/test_office_contract_ddl_pg.py` — миграция 067 добавляющая и
  идемпотентная.
- `tests/integration/test_registration_recovery_pg.py` — гонки восстановления, освобождения имени и удаления молчащих сессий.
- `tests/unit/test_room_lease_identity.py` — те же правила через MCP-инструменты.

## Выкатка 067 (порядок того времени; сейчас миграции накатывает выкладка, deploy-ops.md)

Мёрж в `master` сразу автодеплоит код, а ORM `RoomTaskRow` читает
`holder_instance/holder_epoch`: без 067 новый код падает на любом запросе к
`room_tasks`. Поэтому строго:

1. Зелёный CI (pytest с Postgres) на точном head PR.
2. Бэкап: `pg_dump -Fc` в `/var/backups/vera-adhoc/`, проверка `pg_restore --list`.
3. `scripts/apply_migration.sh infra/migrations/067_room_lease_instances.sql` из
   файла того же head; проверка схемы (`\d room_tasks`, `\d room_lease_instances`,
   строка в `schema_migrations`). 067 только добавляет NULL-колонки и пустую
   таблицу — старый код работает поверх неё без изменений.
4. Только после этого мёрж → деплой.
5. Smoke: старый клиент (claim/release без `instance`), новый (`room_instance_hello`
   → claim с `instance` → чужой handle получает отказ → release).
6. Клиенты переходят на `room_instance_hello`; затем канарейка
   `ROOM_LEASE_INSTANCE_REQUIRED` по одному principal.

## Откат

Старый код не знает экземпляров: аренда, взятая с `instance`, для него обычная
аренда principal, и второй экземпляр того же токена снова сможет её продлить.
Поэтому:

1. Снять канарейку (`ROOM_LEASE_INSTANCE_REQUIRED` пусто), чтобы новые аренды
   шли в legacy.
2. Остановить выдачу задач клиентам с `instance` и освободить их аренды:
   держатели делают `room_task_release(open)`, оставшиеся живые —
   `SELECT task_id FROM room_tasks WHERE holder_instance IS NOT NULL AND lease_until > now()`
   и снятие владельцем (`room_task_cancel` не нужен: release или истечение аренды).
3. Redeploy прежнего кода. Колонки и таблица 067 остаются (DROP — только решением
   владельца).

Код без самовосстановления при resume стирает `client_info._recovery`. После отката и повторной выкладки
ключ такой сессии не действует, пока она не войдёт с живым handle: слушатель привяжет свой ключ снова, чат
получит новый. Кто потеряет handle до этого входа, возвращается через владельца. Список отозванных ключей сохраняется.

## Возраст отчёта

При новом принятии или приёме передачи отсчёт до первого отчёта начинается с момента принятия. Старый отчёт сохраняется. Более новый отчёт начинает следующий интервал. Контрольная точка, назначенная до принятия или отчёта включительно, уже не действует. Продление, heartbeat и переподключение срок не сбрасывают. Признак «взята пачкой» определяется последним захватом: приём передачи сам по себе его не меняет.
