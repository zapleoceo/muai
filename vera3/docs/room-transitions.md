# Переходы карточки Офиса

Статус и аренду карточки меняют только функции `vera_shared/room/transitions.py`:

- `move` переводит карточку и отказывает (`ForbiddenTransition`), если перехода нет в таблице `TRANSITIONS`;
- `return_to_queue` возвращает карточку в очередь: переход в `open`, полный сброс держателя и время правки;
- `give_lease` ставит держателя и увеличивает `fencing_token`, `drop_lease` стирает названные поля;
- `left_by` называет держателя для журнала, `resume_lease` возвращает ему ту же аренду;
- `allowed` отвечает, есть ли переход в таблице.

Статусы и их группы лежат в `vera_shared/room/task_status.py`: `LIVE_STATUSES`, `HELD_STATUSES`,
`RELEASE_STATUSES`, `FINAL_STATUSES`. Строку к этому времени уже заблокировал вызывающий. Он же проверяет
права, пишет журнал и решает, что делать с ожиданием. Продление срока живой аренды переходом не считается.

## Кто и куда переводит

| Кто (`By`) | Право | Из | В |
|---|---|---|---|
| `claim` | исполнитель, прошедший ворота новой аренды | `open` | `in_progress` |
| `handoff_accept` | тот, кому карточка предложена | `open` | `in_progress` |
| `late_renewal` | прежний держатель, пока карточку никто не взял | `open` | `in_progress` |
| `holder` | держатель живой аренды: update, state | `open` `in_progress` `blocked` | `in_progress` `blocked` |
| `release` | держатель, отпуская карточку | `open` `in_progress` `blocked` | `open` `blocked` `done` |
| `question` | держатель, задавая вопрос владельцу | `open` `in_progress` `blocked` | `blocked` |
| `answer_ack` | держатель, приняв ответ, когда блока владельца больше нет | `blocked` | `in_progress` |
| `receipt` | dot по квитанции подтверждённого ответа | `open` `in_progress` `blocked` | `done` |
| `cancel` | держатель, создатель свободной карточки, владелец, разбор входящих | `open` `in_progress` `blocked` | `cancelled` |
| `voice_denied` | владелец ответил, что голос не его | `open` `in_progress` `blocked` | `cancelled` |
| `answer_requeue` | ответ на вопрос карточки без живой аренды; голосовая просьба, которую за сутки после ответа владельца никто не взял | `open` `in_progress` `blocked` | `open` |
| `watchdog` | сторож: аренда истекла, прогресса нет | `open` `in_progress` `blocked` | `open` |
| `janitor` | сторож карточек: держатель пропал | `open` `in_progress` `blocked` | `open` |
| `pm_recovery` | PM: помеха доказанно исчезла | `open` `in_progress` `blocked` | `open` |
| `executor_forgotten` | система забыла исполнителя | `open` `in_progress` `blocked` | `open` |
| `owner_continue` | владелец нажал «Продолжить» | `open` `in_progress` `blocked` | `open` |
| `owner_start` | владелец разрешил старт после recover | `open` `in_progress` `blocked` | `open` |
| `ci_red` | проверка CI сданной работы: полный CI красный, предел доработок не исчерпан | `blocked` | `open` |
| `review_remark` | замечание проверяющего к свободной карточке в очереди выпуска, предел доработок не исчерпан и нет блока владельца | `blocked` | `open` |
| `ci_incident_resolved` | приём CI: PR инцидента выложен или закрыт без слияния ([office-mail-intake.md](./office-mail-intake.md)) | `open` `in_progress` `blocked` | `done` |
| `release_brought_back` | DOT, Claude Duet или последний держатель: карточку [рано закрыл автовыпуск](./office-auto-release.md#сервер-закрыл-карточку-рано) | `done` | `open` |
| `rework` | владелец комментарием «Вернуть на доработку» или агент с заметкой [«Возврат на доработку»](agent-room.md#тз-доработка-комментарии-и-связи-карточки-миграция-165) | `done`, `cancelled` | `open` |

Других переходов из `done` и `cancelled` нет: для новой работы заводят новую карточку.

## Почему карточка ждёт

Своей причины у переходов нет. Она одна: поля ожидания `waiting_reason`, `waiting_until`, `waiting_decision_owner`,
вопросы карточки и `depends_on`. Из них сервер собирает `attention_reason` и `waits_for`, их и показывает доска.
`move`, `return_to_queue`, `give_lease` и `drop_lease` эти поля не трогают, поэтому после перехода доска называет ту же
причину. Снимает ожидание вызывающий, когда оно кончилось:

| Место | Ожидание держателя | Ожидание владельца |
|---|---|---|
| Новая аренда, приём передачи, сторож при истёкшем сроке, PM | снято | остаётся |
| `release(open)` | остаётся до своего срока; лимит исполнителя снят | остаётся |
| `release(blocked)`, `release(done)` | снято | остаётся |
| Ответ на вопрос | снято, если ждали его | снято, если ждали его |
| «Продолжить» | снято | снято |
| Забытый исполнитель | снято, если ждали его приёма | остаётся |
| Старт после recover | по выбору владельца | по выбору владельца |
| Сторож карточек, сторож при долгом молчании, recover, вопрос, отмена | остаётся | остаётся |

## Что стирается

Аренда: `lease_holder`, `lease_until`. Сессия: `holder_session`, `holder_account`. Экземпляр:
`holder_instance`, `holder_epoch`. Передача: `pending_handoff_to`. Точка: `next_checkpoint_at`.
Всё вместе — `HOLDER`.

| Место | Что стирает |
|---|---|
| Любой возврат в очередь: сторож, сторож карточек, ответ на вопрос, `release(open)`, «Продолжить», старт после recover, забытый исполнитель, PM | `HOLDER` целиком |
| Recover владельца, статус прежний | `HOLDER` целиком |
| `release(blocked)`, `release(done)`, отмена, квитанция, чужой голос | аренда и передача: в закрытой карточке остаётся, кто её вёл |

`fencing_token` при возврате не меняется, его увеличивает новая аренда, а PM — у отложенной по лимиту карточки.
Поэтому прежний держатель может
продолжить карточку, пока её никто не взял (`late_renewal.regain`). Кто он, говорит запись журнала
`lease_expired`: сторож кладёт в неё сессию, учётную запись, экземпляр и эпоху. Другой экземпляр получает отказ.
В записях до единого сброса экземпляра нет: его берут из последнего захвата той же аренды, а если нет и там,
отказывают и просят взять карточку заново.
Так же продолжается карточка, которую после истечения срока вернул PM или сторож карточек.

Эту таблицу держит `tests/unit/test_room_reset_fields.py`, таблицу переходов — `tests/unit/test_room_transitions.py`.

## Ограничение в базе

`ck_room_tasks_status` допускает только пять статусов. Миграция `infra/migrations/149_room_tasks_status_check.sql`,
откат — `infra/migrations/rollback/149_room_tasks_status_check.down.sql`. Код от неё не зависит. Проверка до наката
и после, оба раза 0: `SELECT count(*) FROM room_tasks WHERE status NOT IN ('open','in_progress','blocked','done','cancelled');`
