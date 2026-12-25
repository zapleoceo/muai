# Переходы карточки Офиса

Статус и аренду карточки меняют только функции `vera_shared/room/transitions.py`:

- `move` переводит карточку и отказывает (`ForbiddenTransition`), если перехода нет в таблице `TRANSITIONS`;
- `return_to_queue` возвращает карточку в очередь: переход в `open`, сброс названных полей и время правки;
- `give_lease` ставит держателя и увеличивает `fencing_token`, `drop_lease` стирает названные поля;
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

Из `done` и `cancelled` переходов нет: для новой работы заводят новую карточку.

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

## Что стирает каждое место

Аренда: `lease_holder`, `lease_until`. Сессия: `holder_session`, `holder_account`. Экземпляр:
`holder_instance`, `holder_epoch`. Передача: `pending_handoff_to`. Точка: `next_checkpoint_at`.

| Место | Аренда | Сессия | Экземпляр | Передача | Точка |
|---|---|---|---|---|---|
| Сторож, `watchdog` | да | нет | нет | да | нет |
| Сторож карточек, `janitor` | да | нет | нет | да | нет |
| Ответ на вопрос, `answer_requeue` | да | нет | нет | да | нет |
| Держатель вернул, `release(open)` | да | нет | нет | да | только при исчерпанном лимите |
| «Продолжить», `owner_continue` | да | нет | нет | нет | нет |
| Старт после recover, `owner_start` | нет | нет | нет | нет | нет |
| Забытый исполнитель, `executor_forgotten` | да | да | да | таких не берёт | да |
| PM, `pm_recovery` | да | да | да | да | да |
| Recover владельца, статус прежний | да | да | нет | да | нет |
| `release(blocked)`, `release(done)`, отмена, квитанция, чужой голос | да | нет | нет | да | нет |

Эту таблицу держит `tests/unit/test_room_reset_fields.py`, таблицу переходов — `tests/unit/test_room_transitions.py`.
