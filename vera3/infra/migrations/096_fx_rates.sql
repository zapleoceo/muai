-- 096: текущие курсы валют (Офис с нуля, часть F2, T1 §8.1/§8.2).
-- Только добавляет таблицу. Откат: DROP TABLE fx_rates.
-- Курс 1 base = rate quote от одного источника: monobank | currency-api | bybit.
-- quoted_at — время котировки по данным источника, fetched_at — когда мы её забрали.
-- Хранится последний курс пары от источника; истории нет (решение владельца).
BEGIN;
SET LOCAL lock_timeout = '5s';

CREATE TABLE IF NOT EXISTS fx_rates (
    base VARCHAR(16) NOT NULL,
    quote VARCHAR(16) NOT NULL,
    source VARCHAR(24) NOT NULL,
    rate NUMERIC(28, 10) NOT NULL CHECK (rate > 0),
    quoted_at TIMESTAMP WITHOUT TIME ZONE NOT NULL,
    fetched_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT now(),
    PRIMARY KEY (base, quote, source)
);

COMMIT;
