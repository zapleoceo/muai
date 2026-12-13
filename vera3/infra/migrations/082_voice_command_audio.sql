-- 082: voice_command_audio — WAV голосовой просьбы рядом с её поручением.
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
-- Срока хранения нет (решение владельца); предел — 16 MiB на клип, его держит шлюз.
-- Голос владельца — не для чтения агентами: роли vera_ro таблица не выдаётся.
-- Новая пустая таблица; прочее не меняется. Идемпотентна. Применять ДО выкладки кода.

\set ON_ERROR_STOP on

BEGIN;
SET LOCAL lock_timeout = '5s';

CREATE TABLE IF NOT EXISTS voice_command_audio (
    command_id  VARCHAR(64) PRIMARY KEY
                REFERENCES voice_command_queue (command_id),
    content     BYTEA       NOT NULL,
    mime        VARCHAR(32) NOT NULL DEFAULT 'audio/wav',
    bytes       INTEGER     NOT NULL,
    duration_ms INTEGER     NOT NULL,
    sha256      VARCHAR(64) NOT NULL,
    created_at  TIMESTAMP   NOT NULL DEFAULT now()
);

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'vera_ro') THEN
        REVOKE ALL ON voice_command_audio FROM vera_ro;
    END IF;
END
$$;

INSERT INTO schema_migrations (version, note)
VALUES ('082_voice_command_audio',
        'клип голосовой просьбы: шлюз принимает WAV, пульт отдаёт владельцу')
ON CONFLICT (version) DO NOTHING;

COMMIT;
