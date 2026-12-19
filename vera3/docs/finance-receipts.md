# Чеки и операции (часть D3, шаг 1, без vision)

Связывает суммы из `event_money` (письма и вложения Gmail, Telegram; миграция 098) с проводками
`fin_postings` (F1). Код — `vera_shared.finance.receipts`, запуск — `scripts/finance_receipt_match.py`.
Картинки и мемы (vision) — шаг 2, после AIbroker #262.

## Правило

Сумма и валюта совпадают обязательно (знак операции не важен), событие в окне ±3 суток от
операции (`WINDOW_DAYS`). Оценка `score` (0…1): 0,4 за сумму и валюту + до 0,25 за близость по
времени + 0,15 за сумму из вложения или документа (`attachment`, `media`; упоминание в тексте — 0,05)
+ 0,2, если слова контрагента операции есть в тексте события. `decide` по операции (ключи `operation_ids`, типы `Tx`/`Cand`):

- **автосвязь** — только при подтверждённом контуре счёта (`fin_accounts.owner = self`) И независимом
  идентификаторе операции, который есть с обеих сторон (`operation_ids`, проверка `id_matches`: банковские
  `reference`, `receiptId`, `invoiceId`, `rrn` от 8 знаков из `fin_transactions.raw` встречается в
  тексте события), и если чек ещё не связан с другой операцией: `fin_tx_links`
  `kind='receipt'`, `decided_by='d3:auto'`, `confidence=1`. Защита от повторного использования
  чека — запись одним оператором `INSERT … WHERE NOT EXISTS (receipt для этого события) ON CONFLICT
  DO NOTHING`, набор занятых чеков в прогоне и частичный уникальный индекс `ux_fin_tx_links_one_receipt`
  (миграция 110: `fin_tx_links(event_id) WHERE kind = 'receipt'`) — при параллельных прогонах и гонке с
  ручным подтверждением выигрывает ровно одна связь, проигравшая автосвязь становится предложением
  (`Report.taken`), а подтверждение владельца возвращает `False`; две одинаковые операции с одним чеком дают только предложения;
- **предложение** — любое другое совпадение с оценкой ≥ 0,55 (в том числе сумма + валюта + дата
  + вложение без контрагента и без идентификатора): до трёх записей `kind='receipt_candidate'`,
  `decided_by='d3:review'`, автослияния нет; `review_list` отдаёт их владельцу с уровнем
  уверенности (`confidence`);
- **слабо** — ниже 0,55: не пишется.

Чек без операции — `unmatched_receipts` (суммы из вложений и документов без связи `receipt`);
отдельная метка в базу не пишется.

## Решение владельца и откат

`decide_review(tx_id, event_id, accept)` — принять: `receipt`/`owner`, остальные предложения по этой
операции снимаются; отклонить: `receipt_rejected`/`owner:rejected` (пара помнится и не
предлагается снова). Решения владельца автомат не трогает: `run` пропускает операции с `owner*` и
`d3:auto`, а запись идёт с `ON CONFLICT DO NOTHING`. `rollback` удаляет только `d3:auto` и `d3:review`;
таблицы и данные других частей не затрагиваются. Миграция 110 — только индекс (откат `rollback/110_fin_tx_links_one_receipt.down.sql` снимает его и не трогает строки); таблица `fin_tx_links` создана в 094.

## Флаг

Запись выключена: `run(apply=True)` без `D3_RECEIPTS=on` поднимает `PermissionError`; `enabled`
читает переменную. Пробный прогон (`--dry-run`) только читает. На проде 19.12 (чтение): 57 пар
на 30 операций, из них 5 — из вложений.

```bash
python scripts/finance_receipt_match.py --dry-run --limit 100
D3_RECEIPTS=on python scripts/finance_receipt_match.py --apply
D3_RECEIPTS=on python scripts/finance_receipt_match.py --rollback
```

Типы: `Tx` (операция), `Cand` (событие-кандидат), `Decision` (итог по операции), `Report` (счётчики прогона).
Личные медиа WhatsApp (43 картинки) — шаг 2: `media_worker.wa_media_run --vision` после решения по списку источников.
