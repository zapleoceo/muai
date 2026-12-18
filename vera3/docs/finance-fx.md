# Курсы валют (`fx_rates`, миграция 096)

Часть F2 «Офис с нуля». Таблица `fx_rates(day, base, quote, rate, source, fetched_at)`; строка = «1 base = rate quote на день day» от одного источника.

| Источник (`source`) | Что даёт | Когда |
|---|---|---|
| `nbu` | USD/UAH, EUR/UAH, официальный курс НБУ на дату | дозаполнение истории (366 дней) |
| `monobank` | USD/UAH, EUR/UAH, середина покупки/продажи | раз в сутки, копится по дню (истории API не отдаёт) |
| `currency-api` | USD/VND, дневной рыночный курс (fawazahmed0/currency-api) | дозаполнение + раз в сутки |
| `bybit` | `<монета>/USDT`, закрытие дневной свечи UTC; монеты — `VERA_FX_CRYPTO` | дозаполнение + раз в сутки |

Правила: курс всегда на дату, соседние даты не подставляются — нет строки, значит разрыв (`gap: true` с причиной). При выборе между источниками побеждает `monobank`, затем `nbu`, `bybit`, `currency-api`; явный выбор — параметр `source`. Кросс-курс считается через USD; `USDT` приравнивается к USD только с пометкой `notes: ["USDT=USD"]`.

Воркер `fx_worker` (в lifespan дашборда): раз в сутки собирает курс Монобанка и дозаполняет пропуски; сбой источника не мешает остальным, повтор через 30 минут.

## API (сессия консоли)

- `GET /console/api/finance/fx?day=YYYY-MM-DD&base=USD&quote=UAH[&source=nbu]` → `{rate, source, rate_date, gap, reason, notes?}`.
- `GET /console/api/finance/fx/coverage` → по каждой дате остатков за 12 месяцев курс к USD с источником либо пропуск: `{checked, covered, gaps:[{day,currency}], by_source}`. Даты остатков берутся из `finance_balances`; после F1 — из `fin_balances` (`fx_service.balance_days`).

UAH за прошлые даты — НБУ, а не Монобанк (подтверждение владельца ожидается); источник виден в каждой строке.

## Код

- Модель `FxRateRow` (`vera_shared/db/models_fx.py`); запись/поиск — `fx_repo` (`upsert`, `lookup`, `coverage`).
- Сборщики `fx_sources`: `nbu`, `monobank`, `usd_vnd`, `bybit`; `fx_service.collect_today` (курс Монобанка на день) и `fx_service.backfill` (пропуски).
- Ручки `fx_api`: `get_rate` (`/fx`), `get_coverage` (`/fx/coverage`).
