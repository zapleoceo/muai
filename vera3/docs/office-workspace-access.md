# Офис v2 — проверка доступа к проекту самим исполнителем (миграция 077, черновик)

Реальная реализация порта `ProjectAccess` поверх контракта #154
(`office/registry/access_contract.py`). **В прод не подключена**: `PgExecutorDirectory` и
`office_accept` по умолчанию берут `NoVerifiedAccess`, инструменты выключены пустым
`OFFICE_ACCESS_TOOLS`. Включение — отдельное решение владельца (см. «Выкатка»).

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
`office_session_wait.py` (#163) и в прогон брокера — следующими PR.

## Снимок и отзыв

`PgProjectAccess(room)` (`office/registry/pg_project_access.py`) — `ProjectAccess`:
проекты экземпляра и эпохи, чей результат не истёк (`results_of`) и чьи привязки
совпадают с серверной правдой сейчас (`access_truth.binding_holds`): workspace живой и
даёт ту же комнату, проект, репозиторий и принципала; версия допуска та же; исполнитель
текущий (`current_executor`) с той же эпохой и принципалом, его машина — машина
workspace. С `session=` (транзакция `office_accept`) читает в ней под `FOR SHARE`.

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
`results_of`, `forget_workspace_results`. Вспомогательное: `binding_of`, `IssuedProbe`,
`ProbeAnswer`. Время в БД naive UTC.

## Выкатка

Только решением владельца, по шагам: бэкап → `apply_migration.sh
077_office_workspace_access.sql` (после 076) → мёрж → деплой с пустым
`OFFICE_ACCESS_TOOLS` (инструментов нет, `PgProjectAccess` не подключён) → регистрация
workspace через CLI → встраивание `answer_access_probe` в исполнителя (#163) → флаг для
одного токена → подключение `PgProjectAccess("main")` в `office_accept`/тень отдельным PR.
Переменная `OFFICE_ACCESS_TOOLS` в `infra/docker-compose.yml` ещё не прокинута — это
изменение инфраструктуры, отдельным шагом. Откат — redeploy прежнего кода; таблицы
остаются.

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

При согласованной настройке с владельцем ресурса для существующего подключения `dot`

1. Сохраните остальных участников списка `OFFICE_EXECUTOR_TOOLS` и добавьте `dot`.
   Это включает hello, wait, probe_result, state, accept и decline для своих экземпляров.
   В `OFFICE_ACCESS_TOOLS` разрешите `dot` вызывать только две дополнительные операции
   для проверки зарегистрированных рабочих мест. Убедитесь, что у этого имени нет других
   действующих workspace, если проверять следует только Vera. При общем имени подключения
   метка сессии не изолирует полномочия.
2. Проверьте действующие допуск и tier без изменений. Привяжите через
   `access_workspaces_cli register` ровно один согласованный корень Git с параметрами
   `--room main --project vera --repo zapleoceo/muai --principal dot`, отдельным
   workspace_id, фактическим именем машины и абсолютным путём. Исполнитель проверяет
   корень, origin и доступность Git через ls-remote своими учётными данными.
3. В той же сессии подтвердите `room_inbox.agent`, вызовите `room_executor_register`
   с версией модели, прочтите правила (отметка `room_rules_ack` не обязательна). Передайте тот же
   instance в `office_hello` с registration_version=2, account=dot, machine, runtime,
   projects_available=["vera"]. Через `office_wait` получите challenge и ответьте
   `office_probe_result`. Проверьте текущий ready_until.
4. Выполните `answer_access_probe` из рабочего места. В пределах одной эпохи проверьте
   результат `PgExecutorDirectory(access=PgProjectAccess("main"))` в отдельном теневом
   вызове `shadow_router` с действующим правилом и свободным лимитом. Проверьте также
   отсутствие кандидата для другого проекта без рабочего места. Не переключайте боевую
   маршрутизацию. После переподключения нужна новая проверка.
5. Для отката отзовите именно эту запись workspace и восстановите прежние списки.
   Запуск теста `test_office_scoped_probe.py` использует временные Git и SQLite,
   не меняет прод и не отправляет предложения.
