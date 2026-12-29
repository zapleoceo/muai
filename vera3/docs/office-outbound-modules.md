# Отправка от имени владельца: устройство кода

Этап 8 разбора больших файлов Пульта (карточка `pult-r8-outbound-split-20261226`). Прежний
`shared/vera_shared/office/outbound.py` (367 строк) разделён на четыре модуля по обязанностям.
Поведение не менялось: кто проверяет и отправляет, срок проверки 24 часа, запрет повтора после
`unknown`, блокировка строки карточки и `pg_advisory_xact_lock`, порядок проверок и записей,
границы транзакций и тексты событий те же. Правила отправки — в [office-outbound.md](office-outbound.md).

## Модули

| Модуль | Назначение | Внешние имена |
|---|---|---|
| `outbound_message.py` | Данные сообщения и отпечаток: шаги журнала, участники, сообщение | `KIND`, `DUET`, `DOT`, `CHECKERS`, `CHECK_LIFE`, `PREPARED`, `CHECKED`, `REFUSED`, `STARTED`, `SENT`, `FAILED`, `UNKNOWN`, `OUTCOMES`, `ZALO`, `WHATSAPP`, `SERVER_SENT`, `MAX_LABEL`, `MAX_NOTE`, `CHANNELS`, `SendRefused`, `Actor`, `Message`, `Card`, `coordinator`, `message_digest`, `request_fingerprint`, `telegram_link` |
| `outbound_journal.py` | Чтение журнала: последний шаг, прежние попытки по хэшу, карточка сообщения | `confirm_code`, `find`, `earlier_uncertain`, `earlier_sent`, `exists` |
| `outbound_owner.py` | Допуск и слова владельца: чья карточка, его «да», одно сообщение за раз | `words_of` |
| `outbound.py` | Шаги отправки, каждый в своей транзакции под блокировкой карточки | `prepare`, `prepare_request` (возвращает проверку, итог и код своей подготовки), `check`, `start`, `finish`, `record_direct` |

Импорты идут в одну сторону: `outbound_message` ← `outbound_journal` ← `outbound_owner` ← `outbound`.
Переходников нет: каждое имя берут из модуля, где оно объявлено, например
`outbound_message.SendRefused`, `outbound_journal.find`, `outbound_owner.words_of`, `outbound.start`.

## Проверка

`tests/unit/test_outbound_modules.py` сверяет набор внешних имён с прежним, следит, чтобы каждое имя
было объявлено в одном модуле, чтобы не было круговых импортов и чтобы вызовы через `outbound` вели только
к шагам отправки. Поведение по-прежнему проверяют `test_outbound_sends.py`, `test_request_terms.py`,
`test_telegram_hub_check.py`, `test_zalo_send.py`, `test_whatsapp_send.py` и на Postgres `tests/integration/test_office_flow_pg.py`.
