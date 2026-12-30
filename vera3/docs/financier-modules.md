# Финансист: модули предложений и разбора одной операции

Пульт, этап 8 (26.12.2026). Два больших файла Финансиста разделены по обязанностям. Поведение прежнее: SQL, правила
владельца, пороги, сроки, вызовы модели, журнал, отмена и границы транзакций не менялись, платежей и проводок не
добавлено, миграций нет. Функции перенесены целиком, имена прежние. Переходников нет: каждое имя доступно только из
модуля, где оно определено, и подмены в тестах ставятся туда же.

Что делает Финансист и в каком порядке — [financier.md](financier.md).

## Предложения владельцу (был `suggestions.py`, 368 строк)

| Модуль | Назначение | Внешние имена |
|---|---|---|
| `suggestions` | Одно предложение в `financier_suggestions`: создать, проверить, отклонить, снять, прочитать | `fingerprint`, `suggest`, `available`, `spoken_for`, `apply`, `Changed`, `content_mark`, `reject`, `ask_owner`, `withdraw`, `rule_offer`, `open_list`, `open_with`, `count`, `KINDS`, `RULE_PREFIX` |
| `suggestion_groups` | Строки о группе похожих операций: открыт ли общий вопрос, расширение его состава, общий ответ владельца и отказы от него | `group_open`, `widen_group`, `GroupAnswer`, `answer_key`, `rejections`, `share_answer` |
| `review_memory` | Память о разобранном (`financier_seen`): отметка разбора, счётчик сбоев, возврат в очередь | `remember`, `remember_receipts`, `seen`, `seen_at`, `settled`, `settled_before`, `reviewed_by_code`, `failure_subject`, `forget`, `pause`, `resting`, `failing`, `rest_sql`, `rest_params` |

`suggestion_groups` пишет те же строки, что и `suggestions`, и пользуется его `_insert` (так уже делали
`bank_offers`, `pair_questions`, `text_questions` и `hidden_offers`). `review_memory` от предложений не зависит.

## Разбор одной операции (был `review.py`, 360 строк)

| Модуль | Назначение | Внешние имена |
|---|---|---|
| `review_assess` | Проверки кодом до модели: ничего не пишут | `assess`, `Assessment`, `finance_policy`, `tx_print`, `tx_day`, `PLAN_HORIZON` |
| `review_propose` | Предложения кодом по итогу проверок | `propose`, `PLAN_CONFIDENCE`, `RECEIPT_CONFIDENCE` |
| `review` | Порядок шагов, передача разбора роли движка, вход в группу, отметка разбора | `review_tx`, `model_event`, `join_group`, `settle` |

`tx_day` — прежняя `review._tx_day`: дату операции читают и проверки, и вопрос после отмены записи по правилу
(`review_propose._ask_undone`), поэтому имя стало внешним. Тело то же.

`review` зовёт соседей через модуль (`review_assess.assess`, `review_propose.propose`, `review_memory.seen`), а не
через импорт имени. Поэтому подмена `review_assess.plan_item_for` или `review_memory.remember_receipts` срабатывает и в
`review_tx`, и в роли движка (`engine_role`).

## Проверка

`tests/unit/test_financier_suggestions_split.py`: набор внешних функций и классов каждого модуля и их параметры, общее
число имён прежнее, ни один модуль не отдаёт чужих имён, файлы не длиннее 200 строк, обращений к перенесённым именам через
прежний модуль нет нигде в `services`, `shared`, `scripts` и `tests`, подмена в новом месте доходит до `review_tx`.
Прежние тесты Финансиста, в том числе на PostgreSQL, не ослаблены: в них заменены только импорт и обращение.
Проверка ловит и подмену `setattr(x.suggestions, "rejections", …)` по имени, которого в прежнем модуле больше нет.

Подмены часов и сессии перечисляют модули явно. Часы очереди (`clock` в `test_financier_backlog.py`) ставятся и в
`review_memory`, `review_propose`, `suggestion_groups`, `get_session` в тестах на PostgreSQL — и в `review_memory`,
`suggestion_groups`: там теперь живут `remember`, `close_single`-шаг разбора, `share_answer`, `seen_at`,
`settled_before` и `rejections`.

## Один движок (30.12.2026)

Прежний цикл модели удалён, остался движок департамента. Модулей в `financier/` стало 53 вместо 55.

| Что удалено | Где теперь то, что осталось нужным |
|---|---|
| модуль прежнего цикла с контрольными точками заданий Брокера | не нужен: запрос, номер задания и ответ хранит движок департамента |
| модуль передачи разбора между двумя движками | `gate`: `Engine` (`decide`, `put`), `engine`, `waiting`, `Deferred`, имена событий |
| цикл модели и её ответ в `agent` | `agent` только собирает запрос и читает ответ; ходы ведёт `engine_role` |
| дозы и пределы: число разборов за проход, три попытки, восемь шагов, пачки 50, 200, 20 и 12 | `passes.BATCH`, `backlog.BATCH` — граница одного чтения; пауза после сбоя в `review_memory` |
| цикл и выбор движка в `service`, переключатель движка в `flag` | `service.cycle`, `service.context`; `flag.enabled`, `flag.backlog_enabled` |

Обходы журнала, которые остались раздельными, и почему:

- `passes.daily_pass` идёт по курсору за 48 часов, `backlog.backlog_pass` по кругу по поводам из `backlog_queue`,
  `transfer_scan.advance` ищет пары и платежи, названные банком. У них разные курсоры и разные поводы; общий у них
  только шаг разбора одной операции (`review.review_tx`), и он один.
- `event_review` разбирает финансовое событие без проводки, `review` — проводку. Вход, решение и запись у них разные;
  ход модели у обоих ведёт одна роль (`engine_role`).
- Решение «нужна ли модель» у дневного прохода (`gate.by_group`) и у очереди старых (`Engine.decide`) различается
  первым шагом: очередь сначала решает кодом (`gate.by_code`). Слить их без смены поведения нельзя.

