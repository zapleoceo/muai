# Финансист: модули предложений и разбора одной операции

Пульт, этап 8 (26.12.2026). Два больших файла Финансиста разделены по обязанностям. Поведение прежнее: SQL, правила
владельца, пороги, сроки, вызовы модели, журнал, отмена и границы транзакций не менялись, платежей и проводок не
добавлено, миграций нет. Функции перенесены целиком, имена прежние. Переходников нет: каждое имя доступно только из
модуля, где оно определено, и подмены в тестах ставятся туда же.

Что делает Финансист и в каком порядке — [financier.md](financier.md).

## Предложения владельцу (был `suggestions.py`, 368 строк)

| Модуль | Назначение | Внешние имена |
|---|---|---|
| `suggestions` | Одно предложение в `financier_suggestions`: создать, проверить, отклонить, снять, прочитать; отказ владельца отвечать | `fingerprint`, `suggest`, `available`, `spoken_for`, `apply`, `Changed`, `content_mark`, `reject`, `ask_owner`, `refuse`, `withdraw`, `open_list`, `open_with`, `count`, `KINDS`, `RULE_PREFIX` |
| `suggestion_groups` | Строки о группе похожих операций: ждёт ли группа владельца, общий ответ владельца и отказы от него | `group_open`, `GroupAnswer`, `answer_key`, `rejections`, `share_answer` |
| `owner_queue` | Одна очередь вопросов владельцу: собирается при чтении, один текущий вопрос (30.12.2026) | `current`, `decline`, `skip`, `NotOwn` |
| `review_memory` | Память о разобранном (`financier_seen`): отметка разбора, счётчик сбоев, возврат в очередь | `remember`, `remember_receipts`, `seen`, `seen_at`, `settled`, `settled_before`, `reviewed_by_code`, `failure_subject`, `forget`, `MAX_ATTEMPTS`, `RETRY_AFTER` |

`suggestion_groups` пишет те же строки, что и `suggestions`, и пользуется его `_insert` (так уже делает
`bank_offers`). `review_memory` от предложений не зависит.

30.12.2026 вопросы владельцу сведены в одну очередь (`owner_queue`, описание в [financier.md](financier.md), «Очередь вопросов
владельцу»). Вопрос больше не строка в базе, поэтому удалены модули, которые такие строки создавали, сводили и сверяли:
общий вопрос на группу, вопросы по тексту банка с чтением журнала частями, сверка вопросов с парами переводов, предложения
по правилу из ответа и их подтверждение, прежний список вопросов и предложений. Набор имён в таблицах ниже — нынешний.

## Разбор одной операции (был `review.py`, 360 строк)

| Модуль | Назначение | Внешние имена |
|---|---|---|
| `review_assess` | Проверки кодом до модели: ничего не пишут | `assess`, `Assessment`, `finance_policy`, `tx_print`, `tx_day`, `PLAN_HORIZON` |
| `review_propose` | Предложения кодом по итогу проверок | `propose`, `PLAN_CONFIDENCE`, `RECEIPT_CONFIDENCE` |
| `review` | Порядок шагов, вызов модели или передача движку, отметка разбора | `review_tx`, `model_event`, `unnamed`, `settle` |

`tx_day` — прежняя `review._tx_day`: имя внешнее, дату операции читают проверки. Тело то же.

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
`suggestion_groups`: там теперь живут `remember`, `share_answer`, `seen_at`,
`settled_before` и `rejections`.
