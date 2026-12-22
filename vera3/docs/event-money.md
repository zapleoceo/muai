# Денежные факты событий и текст вложений (V2 «Офиса с нуля»)

Зачем: `/context/transaction` должен находить событие по сумме и дате без перебора
текста, а чеки в PDF, выписки и картинки — быть видны поиску Веры. Миграция 098,
таблица `event_money`; ORM — `EventMoneyRow` (`db/models_money.py`).

## Таблица `event_money` (098)

Одна строка = одна сумма с валютой: `event_id` (FK на `events`, каскад), `amount`
NUMERIC(20,2), `currency`, `occurred_at` (копия времени события — окно дат идёт по индексу
`ix_event_money_amount_time (amount, occurred_at)`), `origin` — откуда сумма:
`text` (тело), `attachment` (вложение Gmail или документ WhatsApp), `media` (распознанная
картинка), `excerpt` — отрывок ±80 знаков через `redact_view`. Уникально
`(event_id, amount, currency, origin)`. Только личные события: правило то же, что у
`/context/transaction` — проект `personal` + точные пары `VERA_FINANCE_SOURCES`.
Откат: `DROP TABLE event_money` (производные данные, пересобираются бэкфиллом).

## Код

- `vera_shared.money.facts` — `extract_facts(content_text)` → `Fact` (сумма, валюта, origin,
  отрывок). Разбор суммы общий с Финансами (`money.amounts`). Origin определяют маркеры в
  тексте: `--- attachment: имя ---`, `--- recognized photo ---`.
- `vera_shared.money.fact_store.save_facts` — запись с `ON CONFLICT DO NOTHING`.
- `vera_shared.money.backfill.run` — дозаполнение за N месяцев; `Report`, `after_id`
  для продолжения, пауза между пачками.
- `vera_shared.attachment_text` — `attachment_text(name, mime, bytes)` (PDF через pypdf,
  текст/CSV/HTML), `is_readable` (решение до скачивания), `attachment_block`.
- `vera_shared.backfill_lock.exclusive_backfill` — общий advisory-lock дозаполнителей писем:
  `gmail_thread_backfill` (V1), `gmail_attachment_backfill` и `event_money_backfill` не
  идут одновременно (`BackfillBusy`, код выхода 2).
- Gmail: `ingestor_gmail.attachments` (`Part`, `attachment_parts`, `attachment_blocks`,
  `apply_blocks`), `gmail_api.fetch_attachment`, `attachment_backfill.run`. Живой поллер
  дописывает текст вложений сам и ставит `metadata.attachments_done`.
- WhatsApp: `media_worker.whatsapp` (`download`, `read_media`, `run`) берёт файл у
  ingestor-whatsapp через сокет (`WA_SOCKET`, том `wa_control` в media-worker), документы
  читает `attachment_text`, картинки — vision через Брокер. Метка `metadata.media_text`
  (`ok` | `none` | `unavailable`) делает прогон повторяемым; протухший файл не перетягивается.
- `brain_search.context.tx_repo.rows_with_amount` берёт кандидатов из `event_money` по индексу
  и добирает регуляркой по тексту (суммы без валюты, свежие события до ночного прогона).
  Без таблицы работает прежняя регулярка.

## Накат на проде

Порядок: (1) резервная копия базы с проверкой, (2) миграция 098
(`scripts/apply_migration.sh infra/migrations/098_event_money.sql`), (3) выкат образов,
(4) прогоны ниже по одному (общий лок). Подробно — `deploy-ops.md`, раздел «Денежные факты».
Живые события получают суммы ночным прогоном `event_money_backfill.py --apply --since-days 2`
(проект события проставляет триаж, поэтому в момент приёма его ещё нет).

## Границы (решение по ревью DOT, 19.12)

- **Живой сбор вложений Gmail выключен по умолчанию.** Включается `GMAIL_ATTACHMENT_TEXT=on`
  в окружении `ingestor-gmail` и действует только для личных ящиков — пар `("gmail", ящик)` из
  `VERA_FINANCE_SOURCES` (`attachments.live_enabled`). Рабочие ящики не читаются ни живым
  сбором, ни дозаполнением. Перечень ящиков = содержимое этой переменной на проде; он
  приводится в карточке перед включением.
- Дозаполнение вложений и сумм берёт только события `project = personal`, не скрытые
  (`triage_status <> hidden`), из тех же пар. Спам, корзина и черновики не читаются.
- Лишний текст не хранится: до 5 вложений на письмо, до 20 тыс. знаков на вложение и 40 тыс. на
  письмо; картинки Gmail, архивы и офисные форматы не читаются; не читаемое вложение не пишет ничего.
- **WhatsApp:** файл скачивается у ingestor-whatsapp только по ссылке из события (ключи медиа в
  Вере не хранятся), документы читаются локально в media-worker, **картинки уходят на vision в
  Брокер** (внешняя модель; байты картинки не сохраняются). В Вере остаётся только текст,
  дописанный к `content_text`, метка `media_text` и суммы в `event_money`. Только личные
  аккаунты WhatsApp из `VERA_FINANCE_SOURCES`; чаты работы не берутся. Картинки уходят на vision только с явным `--vision`; обычный `--apply` обрабатывает одни документы.
- Парсинг фактов проводок не создаёт: `save_facts` пишет только в `event_money`
  (проверено тестом по таблицам `fin_*`). Связь суммы с операцией Финансов — отдельная часть (F5).
- Проверка бэкфиллов: `--dry-run --limit N` ничего не пишет (вложения Gmail читаются, но не
  сохраняются; WhatsApp ничего не скачивает и не вызывает vision).
- Условия допуска (источник, проект personal, не скрыто, аккаунт из списка, нет метки) проверяются
  трижды: при отборе, непосредственно перед скачиванием/передачей (`media_worker.whatsapp.eligible`)
  прямо перед отправкой картинки внешней модели (исключение `Changed` — провайдер не вызывается) и в самом условии записи (`_ELIGIBLE` в UPDATE), как и в дозаполнении Gmail. Сменившееся между
  шагами событие пропускается (`skipped_changed`) и не меняется.
- NUL-байты (`\x00`) вырезаются из текста вложений в `attachment_text`: Postgres не принимает их в тексте
  (первый прогон бэкфилла 19.12 упал на таком PDF, ничего не записав для этого письма).
