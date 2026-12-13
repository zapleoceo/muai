-- Пульт (docs/vera-studio.md): состояние Студии вместо отдельного staff.db. Только добавляющая.
-- Документы JSON по видам: policy (права сотрудника), plan (процесс и расписание),
-- run (запуск процесса и его события), attempt (одна отправка Брокеру, номер задания).
-- Порядок и выборки — по body->>'at' (ISO-8601 UTC); у попытки один job_id на всю таблицу:
-- одно задание Брокера не может быть засчитано двум попыткам.
CREATE TABLE IF NOT EXISTS console_studio_items (
    kind VARCHAR(32)  NOT NULL,
    id   VARCHAR(128) NOT NULL,
    body JSONB        NOT NULL,
    PRIMARY KEY (kind, id)
);
CREATE INDEX IF NOT EXISTS ix_console_studio_items_time
    ON console_studio_items (kind, (body->>'at'));
CREATE UNIQUE INDEX IF NOT EXISTS ux_console_studio_items_job
    ON console_studio_items ((body->>'job_id'))
    WHERE kind = 'attempt' AND body->>'job_id' IS NOT NULL;
