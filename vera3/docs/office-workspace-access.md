# Офис v2 — проверка доступа к проекту самим исполнителем (миграция 077, черновик)

Реализация порта `ProjectAccess` поверх контракта #154
(`office/registry/access_contract.py`). Канареечный `office_accept` читает подтверждение
из комнаты задачи. Восстановление непринятой доставки использует ту же проверку
в `PgExecutorDirectory`. Доступ к инструментам пробы задаёт `OFFICE_ACCESS_TOOLS`.

## Кто доказывает доступ

Dot (room #8826, #8939): проверка под учётными данными *отдельного* проверяющего доступ
исполнителя не доказывает. Поэтому отвечает **сам исполнитель** — процесс, который будет
работать в конкретном workspace (для канарейки A — фоновая команда сессии
`office_session_wait.py`, PR #163; для D — прогон брокера в своём workspace). Его
идентичность — его же room-токен (принципал) и handle экземпляра из
`room_instance_hello` (экземпляр и эпоха). Ключей, секретов и HMAC нет; права
исполнителя никому не передаются. Зеркал, монтирования `.git` и копий репозитория на
сервере нет.

Владелец решает, какие проекты и пути разрешены: запись workspace на сервере
(`office_access_workspaces`): `workspace_id` → комната, проект, репозиторий `owner/name`,
принципал, машина, абсолютный путь checkout.

## Протокол

1. Исполнитель зовёт `office_access_probe(instance, workspace_id, project, room)`.
   `PgAccessProbes.issue` (`office/registry/access_probes.py`) проверяет handle
   (`StaleInstance` → `stale_instance`), что исполнитель экземпляра текущий
   (`HelloRequired` → `hello_required`), что workspace живой и закреплён за этим
   принципалом, этой комнатой, этим проектом и машиной исполнителя (иначе
   `access_rejected:out_of_scope`), что допуск проекта есть (иначе `stale_binding`).
   Привязку `AccessBinding` (room, project, repo, principal, workspace, instance, epoch,
   grant version) сервер заполняет **сам** и выдаёт одноразовый nonce на 60 с
   (`CHALLENGE_TTL`); в ответе — nonce, привязка и путь workspace. В БД — только sha256
   nonce (`nonce_digest`), ожидающих не больше `MAX_PENDING` (`sweep_probes`).
2. Исполнитель в своём рабочем каталоге своими учётными данными проверяет
   (`scripts/workspace_checks.py`, `check_workspace`): `git rev-parse --show-toplevel`
   равен пути из ответа сервера; `git remote get-url origin`, сведённый к `owner/name`
   (`normalized_repo`: только `github.com`, https/ssh/scp), равен репозиторию привязки;
   `git ls-remote origin HEAD` проходит. git — списком аргументов, без shell, с таймаутом,
   `GIT_TERMINAL_PROMPT=0`, `core.fsmonitor=false`, `protocol.ext.allow=never`. Наружу —
   только итог, `head` и `remote_head` (справка, не доказательство).
3. При успехе — `office_access_result(instance, nonce, binding, ttl_s, head, remote_head)`.
   `PgAccessProbes.answer`: проба берётся под `FOR UPDATE` и помечается использованной
   отдельным коммитом **до** проверок — повтор, даже после отказа, это `unknown_nonce`.
   Просроченная проба (серверный TTL 60 с прошёл) тоже расходуется этим коммитом и
   отвергается с `expired`, а не `unknown_nonce`; повтор того же nonce — `unknown_nonce`,
   результат не сохраняется. Неизвестный nonce — `unknown_nonce`, как и раньше.
   Время результата ставит сервер (`verified_at` = сейчас, `expires_at` = сейчас +
   `ttl_s`), поэтому расхождение часов машины не мешает. Дальше — проверки контракта
   (`check_attestation_shape`, общая с `AttestedAccess`): `foreign_room`,
   `binding_mismatch` (привязка не та, что выдана), `bad_time`, `expired`, `ttl_too_long`
   (> 1 ч); затем `untrusted_verifier` — отвечает не тот принципал, экземпляр или эпоха,
   за которыми закреплена проба; `out_of_scope` — workspace отозван или не покрывает
   привязку (`workspace_covers`); `stale_binding` — серверная правда уже другая
   (`binding_holds`). `bad_signature` в этом протоколе не возникает: подпись заменена
   аутентифицированным экземпляром. Принятый результат заменяет прежний для
   (room, instance, project) (`upsert_result`).
4. Обновление — раньше истечения (например, раз в 30 мин при `ttl_s` 45 мин).

Помощник исполнителя на стандартной библиотеке — `scripts/office_access_probe.py`
(`answer_access_probe`): шаги 1–3 одной функцией, наружу только код исхода (`ok`,
код проверки вроде `wrong_remote`, `server_binding_mismatch`, `access_rejected:<причина>`,
`stale_instance`, `hello_required`, `tools_disabled`, `tool_refused`). Встраивание в
`office_session_wait.py` (#163) — следующими PR. Исполнители брокера отвечают на пробу через
`workspace-check` брокера: [office-broker-executors.md](./office-broker-executors.md).

## Снимок и отзыв

`PgProjectAccess(room)` (`office/registry/pg_project_access.py`) — `ProjectAccess`:
проекты экземпляра и эпохи, чей результат не истёк (`results_of`) и чьи привязки
совпадают с серверной правдой сейчас (`access_truth.binding_holds`): workspace живой и
даёт ту же комнату, проект, репозиторий и принципала; версия допуска та же; исполнитель
текущий (`current_executor`) с той же эпохой и принципалом, его машина — машина
workspace. С `session=` (транзакция `office_accept`) читает в ней под `FOR SHARE`.
Снимок для выбора спрашивает всех сразу: `proven(epochs, now)` (порт `ProvenProjects`) берёт
неистёкшие результаты комнаты вместе с проверкой тех же привязок одним запросом
(`access_repo.proven_results`: join с workspace, текущим исполнителем и наибольшей версией
допуска) — вместо трёх запросов `binding_holds` на каждый результат. `live_results` —
те же результаты без проверки привязок. Индекс `ix_office_access_results_live`
(room, expires_at) — миграция 141.

Отзыв:
- **workspace** — `revoke_workspace` (`access_workspaces_cli revoke`): `revoked_at`,
  пробы и результаты workspace удаляются (`forget_workspace_results`);
- **допуск** — новая версия в `office_project_grants`;
- **экземпляр** — resume поднимает эпоху;
- **машина** — `office_hello` с другой машиной;
- **срок** — `expires_at`.

Атомарность с `office_accept` (#8917): регистрация и отзыв workspace берут
`hold_policy(s, exclusive=True)` до записи и ждут commit идущего accept, который держит её
разделяемой. Смена машины исполнителя (`office_hello`) сериализована с accept блокировкой
строки исполнителя (`executor_for_update` в обоих); новая версия допуска — той же
блокировкой политики в `policy_repo`.

## Владелец: workspace

`access_workspaces_service.py` (`WorkspaceGrant`, `WorkspaceView`, `register_workspace`,
`revoke_workspace`, `list_workspaces`) и консоль `access_workspaces_cli`:

```
docker exec vera3-bot-telegram python -m vera_shared.office.registry.access_workspaces_cli \
    register --workspace ws-acer-vera --project vera --repo zapleoceo/muai \
    --principal claude --machine acer --path D:/Projects/Vera-office --by dima --reason "…"
docker exec vera3-bot-telegram python -m vera_shared.office.registry.access_workspaces_cli show
docker exec vera3-bot-telegram python -m vera_shared.office.registry.access_workspaces_cli \
    revoke --workspace ws-acer-vera --by dima --reason "…"
```

Запись неизменяема: смена = отзыв + новая запись с новым `workspace_id`. Один проект
комнаты — один репозиторий среди живых записей. `--machine` — то же имя, что исполнитель
шлёт в `office_hello` (`platform.node()` по умолчанию).

## MCP

`vera_mcp/office_access_tools.py`: `office_access_probe`, `office_access_result`
(`ACCESS_TOOLS`), регистрируются в room-сервере только при непустом
`OFFICE_ACCESS_TOOLS` (`allowed_principals`, `enabled`); иной принципал получает
`tools_disabled` (`AccessToolsDisabled`). Привязка с провода разбирается строго
(`binding_from_wire`: ровно поля `AccessBinding`, строки и целые) — иначе
`binding_mismatch`. Отказ `AttestationRejected` уходит только кодом
`access_rejected:<причина>` (`ACCESS_REFUSALS` в `tool_errors.py`, `refusal_text`);
неизвестная причина — `access_rejected:unknown`; текст исключения наружу не идёт.

## Хранение (миграция 077)

`077_office_workspace_access.sql`, ORM `models_office_access.py`:
`office_access_workspaces` (`OfficeAccessWorkspaceRow`), `office_access_probes`
(`OfficeAccessProbeRow`), `office_access_results` (`OfficeAccessResultRow`). SQL —
`access_repo.py`: `workspace`, `workspace_for_update`, `all_workspaces`,
`current_executor`, `grant_version`, `probe_for_update`, `sweep_probes`, `upsert_result`,
`results_of`, `forget_workspace_results`, `live_workspace_id`, `forget_project_result`. Вспомогательное: `binding_of`, `IssuedProbe`,
`ProbeAnswer`. Время в БД naive UTC.

## Выкатка

Миграция 077 идёт после 076. Для согласованного рабочего каталога регистрируется
workspace через CLI. `OFFICE_ACCESS_TOOLS` включает пробы для выбранного принципала,
который прошёл регистрацию и проверку живости. Исполнитель запускает
`answer_access_probe` из своей сессии и получает срок действующего подтверждения.
Дальше проект канарейки выбирается через `OFFICE_DISPATCH_CANARY`. Итоговая проверка
пилота фиксирует офер, аренду после `office_accept` и квитанцию доставки той же
карточки. Права на рабочую папку задаёт существующая запись владельца и допуск проекта.
Папка на машине `server` требует доказательства только от исполнителей `broker-*`. Сессии на ноутбуке
для своего проекта хватает допуска, пока у проекта нет папки на компьютере (`pm_access.can_execute`).

## Остаточный риск и открытые вопросы

- **Тот же пользователь ОС.** Исполнитель (сессия Claude) работает под тем же
  пользователем Windows, что и всё остальное на машине: процесс с этим токеном и handle
  может ответить на пробу, не находясь в workspace. Протокол привязывает ответ к
  экземпляру и проверяет путь, но не изолирует процессы. Варианты: отдельный
  пользователь ОС для исполнителей + хранение токена через DPAPI, или принять для
  канарейки. Решено: для канарейки A принято (см. следующий пункт).
- **Канарейка A: один пользователь Windows на Acer.** Раннер и владелец работают под
  одной учётной записью Windows; для канарейки A это принятое ограничение, отдельный
  пользователь ОС — после неё.
- **Любая правка допуска отзывает все результаты проекта.** Каждая новая версия допуска
  (`append_grant`), даже сохраняющая того же исполнителя, меняет `grant_version` в
  привязке пробы, и все сохранённые результаты по проекту перестают совпадать с
  серверной правдой (`binding_holds`). После каждой правки допуска каждый исполнитель
  должен пройти пробу заново. Так задумано контрактом («любое изменение отзывает»),
  сейчас не меняется.
- **Имя машины** — заявка клиента в `office_hello`; доверие к нему такое же, как к
  токену принципала.
- **`ls-remote` проверяет доступ к удалённому репозиторию** учётными данными исполнителя,
  но не то, что рабочее дерево совпадает с удалённым: `head` и `remote_head` хранятся
  справкой и не сравниваются.
- **Хосты.** Только `github.com`; SSH-алиасы хоста (`git@github-work:…`) отвергаются.

## Тесты

`tests/unit/test_office_workspace_access.py` — выдача из серверной правды и каждая
причина отказа сквозь `PgProjectAccess`, одноразовость пробы, отвечает только тот же
экземпляр. `tests/unit/test_office_workspace_revocation.py` — отзыв workspace, версия
допуска, resume, смена машины, передача workspace другому принципалу, срок, замена
результата, чтение в транзакции вызывающего, конфликты регистрации.
`tests/unit/test_office_workspace_checks.py` — проверки на настоящем git (временный
репозиторий и голый origin). `tests/unit/test_office_access_probe_runner.py` — настоящий
`answer_access_probe` против настоящего `MCPServer` поверх SQLite, в том числе с
настоящим git. `tests/unit/test_office_access_tools.py` — флаг, коды, разбор привязки.
`tests/integration/test_office_workspace_access_pg.py` — 077 идемпотентна, три
одновременных ответа на одну пробу принимаются один раз, отзыв ждёт разделяемую
блокировку политики. Общая синтетика — `tests/office_access_kit.py`.

### Проверка отдельного рабочего места для Vera

Compose передаёт `OFFICE_ACCESS_TOOLS` только сервису `mcp`, по умолчанию список пуст.
Оба списка действуют на имя подключения во всех его сессиях, без фильтра по проекту.
Включение одного списка не добавляет запись в другой. Доступ к репозиторию, права
памяти, маршрутизация и рассылка предложений остаются в прежнем состоянии.

Для одной сессии с общим principal не добавляйте его в общие списки. Узкий режим
OFFICE_PROBE_BINDING разрешает только office_hello и office_access_probe / office_access_result.
Штатная проверка привязывается к одной уже зарегистрированной эпохе. Подменить её меткой нельзя.
Пример конфигурации ниже использует вымышленный идентификатор и сам по себе не активирует проверку.

1. В доверенной сессии вызовите room_executor_register с фактической версией модели и
   session=Acer_Vera. Если она уже зарегистрирована, используйте текущую регистрацию без resume.
   Сверьте публичные instance_id и epoch с локальным клиентом и сервером по доверенному каналу.
   Не выбирайте экземпляр по метке или названию машины. Handle остаётся у клиента, не помещайте
   его в конфигурацию, журналы, сообщения или аргументы командной строки.
2. Проверьте действующий допуск main/vera и запись владельца через access_workspaces_cli.
   Регистрация рабочего места выполняется отдельно владельцем ресурса. Проверка не выдаёт допуск.
   Сравнение пути с серверной записью посимвольное, включая разделители. В переменную только
   сервиса mcp передаётся один JSON-объект ProbeBinding. По умолчанию значение пустое.

```json
{"principal":"dot","instance_id":"li_0000000000000000","epoch":1,"session":"Acer_Vera","room":"main","project":"vera","machine":"ACERDZ","repo":"zapleoceo/muai","path":"D:/Projects/Vera-office","workspace_id":"ws-acer-vera"}
```

3. Строгий разбор configured отвергает неполный объект. Не совмещайте principal с общими
   OFFICE_EXECUTOR_TOOLS и OFFICE_ACCESS_TOOLS. При таком конфликте MCP отказывает в запуске.
   Перед каждым вызовом checked проверяет аутентификацию, действующий секрет handle, серверную
   эпоху и привязанную сессию, профиль модели, workspace и текущий допуск проекта.
4. В процессе исполнителя из корня Git вызовите функцию из scripts/office_access_probe.py
   с текущим MCP-транспортом и уже сохранённым в этой сессии handle.

```python
outcome = probe_registered_workspace(call, instance, "ws-acer-vera", "vera",
                                     principal="dot", session="Acer_Vera", runtime="codex")
```

   Используйте реальный runtime. Клиент проверяет корень Git, origin и удалённый HEAD.
   Сервер требует оба SHA и штатный одноразовый challenge. Это подтверждение аутентифицированного
   процесса, аппаратная аттестация машины не выполняется. Доступ к handle должен оставаться
   изолированным. При отсутствии доверенной привязки оставьте настройку пустой.

5. Проверьте наличие результата только под указанной привязкой и отсутствие статуса ready.
   Обычные команды once и run для этого режима не подходят. office_wait, office_probe_result,
   office_accept и office_decline не включаются. Канарейка и маршрутизация не меняются.
   После resume старая эпоха утрачивает доступ, для новой нужна повторная сверка.
   Для отключения уберите привязку из конфигурации mcp. Отзыв рабочего места владельцем
   сразу удаляет его пробы и результаты. Проверки в test_office_probe_binding.py используют
   локальную БД и синтетические подключения.
