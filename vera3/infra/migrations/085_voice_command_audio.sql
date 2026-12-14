-- 085: voice_command_audio — WAV голосовой просьбы рядом с её поручением.
--
-- Слушатель объявляет клип в POST /v1/voice/command (поле audio: формат,
-- размер, длительность, sha256) и после ответа 200 досылает сами байты в
-- PUT /v1/voice/command/{command_id}/audio. Шлюз сверяет размер и sha256 с
-- объявленными и кладёт клип сюда; исполнитель задачи слушает его в пульте
-- (/voice/commands/{command_id}), чтобы перепроверить распознанный текст.
-- Объявление живёт в voice_command_queue.source -> 'audio' (JSON), колонок там
-- не прибавляется.
--
-- Один клип на поручение (PRIMARY KEY); повтор того же клипа — не ошибка.
-- Предел — 16 MiB на клип, его держит шлюз. Удаление (кнопка владельца в пульте
-- или срок хранения VOICE_CLIP_RETENTION_DAYS, 30 дней) оставляет надгробие:
-- content = NULL, deleted_at, deleted_reason ('owner' | 'retention'); строка
-- остаётся, чтобы повторный PUT слушателя получил 410, а не записал клип заново.
-- Голос владельца — не для чтения агентами: роли vera_ro таблица не выдаётся.
-- Новая пустая таблица; прочее не меняется. Идемпотентна. Применять ДО выкладки кода.

\set ON_ERROR_STOP on

BEGIN;
SET LOCAL lock_timeout = '5s';

CREATE TABLE IF NOT EXISTS voice_command_audio (
    command_id  VARCHAR(64) PRIMARY KEY
                REFERENCES voice_command_queue (command_id),
    content        BYTEA       NULL,
    mime           VARCHAR(32) NOT NULL DEFAULT 'audio/wav',
    bytes          INTEGER     NOT NULL,
    duration_ms    INTEGER     NOT NULL,
    sha256         VARCHAR(64) NOT NULL,
    created_at     TIMESTAMP   NOT NULL DEFAULT now(),
    deleted_at     TIMESTAMP   NULL,
    deleted_reason VARCHAR(16) NULL
                   CHECK (deleted_reason IN ('owner', 'retention')),
    CHECK ((deleted_at IS NULL) = (content IS NOT NULL))
);

-- Чистка по сроку: только живые клипы, по возрасту.
CREATE INDEX IF NOT EXISTS ix_voice_command_audio_live_created
    ON voice_command_audio (created_at) WHERE content IS NOT NULL;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'vera_ro') THEN
        REVOKE ALL ON voice_command_audio FROM vera_ro;
    END IF;
END
$$;

INSERT INTO schema_migrations (version, note)
VALUES ('085_voice_command_audio',
        'клип голосовой просьбы: шлюз принимает WAV, пульт отдаёт и удаляет, срок 30 дней')
ON CONFLICT (version) DO NOTHING;

COMMIT;
