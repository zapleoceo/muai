# Чеки и операции (часть D3, шаг 1, без vision)

Связывает суммы из `event_money` (письма и вложения Gmail, Telegram; миграция 098) с проводками
`fin_postings` (F1). Код — `vera_shared.finance.receipts`, запуск — `scripts/finance_receipt_match.py`.
Картинки и мемы (vision) — шаг 2, после AIbroker #262.

## Правило

Сумма и валюта совпадают обязательно (знак операции не важен), событие в окне ±3 суток от
операции (`WINDOW_DAYS`). Оценка `score` (0…1): 0,4 за сумму и валюту + до 0,25 за близость по
времени + 0,15 за сумму из вложения или документа (`attachment`, `media`; упоминание в тексте — 0,05)
+ 0,2, если слова контрагента операции есть в тексте события. `decide` по операции:

- **уверенно** — лучший кандидат ≥ 0,8, сумма взята из вложения или документа и отрыв от второго
  ≥ 0,15: связь `fin_tx_links` с `kind='receipt'`, `decided_by='d3:auto'`;
- **сомнительно** — оценка ≥ 0,55, но условия выше не выполнены (упоминание только в тексте, два
  близких кандидата): до трёх предложений `kind='receipt_candidate'`, `decided_by='d3:review'`,
  автослияния нет; `review_list` отдаёт их владельцу с уровнем уверенности (`confidence`);
- **слабо** — ниже 0,55: не пишется.

Чек без операции — `unmatched_receipts` (суммы из вложений и документов без связи `receipt`);
отдельная метка в базу не пишется.

## Решение владельца и откат

`decide_review(tx_id, event_id, accept)` — принять: `receipt`/`owner`, остальные предложения по этой
операции снимаются; отклонить: `receipt_rejected`/`owner:rejected` (пара помнится и не
предлагается снова). Решения владельца автомат не трогает: `run` пропускает операции с `owner*` и
`d3:auto`, а запись идёт с `ON CONFLICT DO NOTHING`. `rollback` удаляет только `d3:auto` и `d3:review`;
таблицы и данные других частей не затрагиваются. Миграции нет: `fin_tx_links` создана в 094.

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
