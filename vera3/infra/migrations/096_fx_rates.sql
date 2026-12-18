-- 096: курсы валют на дату (Офис с нуля, часть F2, T1 §8.1/§8.2).
-- Только добавляет таблицу. Откат: DROP TABLE fx_rates.
-- Курс 1 base = rate quote на день day, строка подписана источником: monobank | currency-api | bybit.
-- Только текущие курсы (day = сегодня); нет курса — нет строки, подстановок нет.
BEGIN;
SET LOCAL lock_timeout = '5s';

CREATE TABLE IF NOT EXISTS fx_rates (
    day DATE NOT NULL,
    base VARCHAR(16) NOT NULL,
    quote VARCHAR(16) NOT NULL,
    rate NUMERIC(28, 10) NOT NULL CHECK (rate > 0),
    source VARCHAR(24) NOT NULL,
    fetched_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT now(),
    PRIMARY KEY (day, base, quote, source)
);
CREATE INDEX IF NOT EXISTS ix_fx_rates_pair_day ON fx_rates (base, quote, day);

COMMIT;
