# Курсы валют (`fx_rates`, миграция 096)

Часть F2 «Офис с нуля»: только текущие курсы, истории нет (решение владельца). Таблица `fx_rates(day, base, quote, rate, source, fetched_at)`: «1 base = rate quote», день — сегодняшний, строка подписана источником и временем обновления.

| Источник (`source`) | Что даёт |
|---|---|
| `monobank` | USD/UAH, EUR/UAH, середина покупки и продажи |
| `currency-api` | USD/VND, рыночный курс (fawazahmed0/currency-api) |
| `bybit` | `<монета>/USDT`, последняя цена спота; монеты — `VERA_FX_CRYPTO` |

Воркер `fx_worker` (в lifespan дашборда) раз в час вызывает `fx_service.collect`; сбой источника не мешает остальным, повтор через 10 минут. Запись в `fx_repo.upsert` обновляет курс и время за день.

`GET /console/api/finance/fx?base=USD&quote=UAH` (`fx_api.get_rate`) → `{rate, source, fetched_at, gap, reason, notes?}`. Прямой, обратный курс либо через USD; USDT приравнен к USD с пометкой `USDT=USD`. Нет курса — `gap: true`, подстановок нет. Модель — `FxRateRow`; сборщики — `fx_sources.monobank`, `usd_vnd`, `bybit`.
