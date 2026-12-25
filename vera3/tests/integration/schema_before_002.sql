-- Схема базы до миграции 002 (файла 001 никогда не было). Только для тестов, на прод не катится.
--
-- Первые таблицы Vera 3 создал не SQL, а SQLAlchemy: Base.metadata.create_all из
-- scripts/migrate_gmail_accounts.py. Здесь DDL, который она даёт на моделях коммита перед
-- 51ed1157b (он принёс 002, 003 и 004), 24.06.2026. Таблицы графа ставятся отдельно, из
-- infra/sql/graph_substrate.sql. Файл не меняется: новые таблицы и колонки — миграциями.

CREATE TABLE events (
	id BIGSERIAL NOT NULL,
	source VARCHAR(50) NOT NULL,
	source_event_id VARCHAR(255) NOT NULL,
	account VARCHAR(255),
	category VARCHAR(50) NOT NULL,
	content_text TEXT NOT NULL,
	content_extra JSONB,
	entity_hints JSONB NOT NULL,
	metadata JSONB,
	occurred_at TIMESTAMP WITHOUT TIME ZONE NOT NULL,
	received_at TIMESTAMP WITHOUT TIME ZONE DEFAULT now() NOT NULL,
	embedding_voyage_3 JSONB,
	triage_metadata JSONB,
	importance INTEGER,
	graphiti_episode_uuid VARCHAR(36),
	triage_status VARCHAR(20) NOT NULL,
	triage_error TEXT,
	triage_started_at TIMESTAMP WITHOUT TIME ZONE,
	PRIMARY KEY (id),
	CONSTRAINT uq_event_source_id UNIQUE (source, source_event_id)
);

CREATE INDEX ix_events_source ON events (source);

CREATE INDEX ix_events_occurred_at ON events (occurred_at);

CREATE INDEX ix_events_account ON events (account);

CREATE TABLE gmail_accounts (
	id SERIAL NOT NULL,
	email VARCHAR(255) NOT NULL,
	refresh_token_enc TEXT NOT NULL,
	access_token_enc TEXT,
	access_expiry TIMESTAMP WITHOUT TIME ZONE,
	history_id VARCHAR(50),
	last_polled_at TIMESTAMP WITHOUT TIME ZONE,
	is_active BOOLEAN NOT NULL,
	include_automated BOOLEAN NOT NULL,
	created_at TIMESTAMP WITHOUT TIME ZONE DEFAULT now() NOT NULL,
	PRIMARY KEY (id),
	CONSTRAINT uq_gmail_email UNIQUE (email)
);

CREATE TABLE instagram_sessions (
	id SERIAL NOT NULL,
	username VARCHAR(100) NOT NULL,
	session_json_enc TEXT NOT NULL,
	last_polled_at TIMESTAMP WITHOUT TIME ZONE,
	last_thread_cursor VARCHAR(100),
	is_active BOOLEAN NOT NULL,
	created_at TIMESTAMP WITHOUT TIME ZONE DEFAULT now() NOT NULL,
	PRIMARY KEY (id),
	UNIQUE (username)
);

CREATE TABLE jobs (
	id BIGSERIAL NOT NULL,
	kind VARCHAR(50) NOT NULL,
	status VARCHAR(20) NOT NULL,
	config JSONB NOT NULL,
	progress JSONB NOT NULL,
	error TEXT,
	started_at TIMESTAMP WITHOUT TIME ZONE,
	finished_at TIMESTAMP WITHOUT TIME ZONE,
	created_at TIMESTAMP WITHOUT TIME ZONE DEFAULT now() NOT NULL,
	PRIMARY KEY (id)
);

CREATE TABLE sources (
	id SERIAL NOT NULL,
	name VARCHAR(100) NOT NULL,
	connector_type VARCHAR(50) NOT NULL,
	credentials_encrypted TEXT,
	enabled BOOLEAN NOT NULL,
	config JSONB NOT NULL,
	last_fetched_at TIMESTAMP WITHOUT TIME ZONE,
	last_event_cursor VARCHAR(255),
	created_at TIMESTAMP WITHOUT TIME ZONE DEFAULT now() NOT NULL,
	PRIMARY KEY (id),
	UNIQUE (name)
);

CREATE TABLE telegram_sessions (
	id SERIAL NOT NULL,
	phone VARCHAR(50) NOT NULL,
	session_string_enc TEXT NOT NULL,
	last_polled_at TIMESTAMP WITHOUT TIME ZONE,
	is_active BOOLEAN NOT NULL,
	created_at TIMESTAMP WITHOUT TIME ZONE DEFAULT now() NOT NULL,
	PRIMARY KEY (id),
	UNIQUE (phone)
);

CREATE TABLE tokens (
	id SERIAL NOT NULL,
	provider VARCHAR(50) NOT NULL,
	label VARCHAR(100) NOT NULL,
	token_encrypted TEXT NOT NULL,
	tier VARCHAR(10) NOT NULL,
	capabilities JSONB NOT NULL,
	is_active BOOLEAN NOT NULL,
	daily_limit INTEGER NOT NULL,
	daily_used INTEGER NOT NULL,
	daily_cost_cap_usd FLOAT,
	daily_cost_used_usd FLOAT NOT NULL,
	monthly_cost_cap_usd FLOAT,
	monthly_cost_used_usd FLOAT NOT NULL,
	total_cost_usd FLOAT NOT NULL,
	daily_reset_at DATE,
	cooldown_until TIMESTAMP WITHOUT TIME ZONE,
	error_count INTEGER NOT NULL,
	last_used_at TIMESTAMP WITHOUT TIME ZONE,
	notes TEXT NOT NULL,
	created_at TIMESTAMP WITHOUT TIME ZONE DEFAULT now() NOT NULL,
	PRIMARY KEY (id),
	CONSTRAINT uq_token_provider_label UNIQUE (provider, label)
);

CREATE INDEX ix_tokens_provider_active ON tokens (provider, is_active);

CREATE TABLE usage_log (
	id BIGSERIAL NOT NULL,
	token_id INTEGER,
	provider VARCHAR(50) NOT NULL,
	model VARCHAR(100) NOT NULL,
	capability VARCHAR(30) NOT NULL,
	tokens_in INTEGER NOT NULL,
	tokens_out INTEGER NOT NULL,
	cost_usd FLOAT NOT NULL,
	latency_ms INTEGER,
	success BOOLEAN NOT NULL,
	error_kind VARCHAR(50),
	workflow VARCHAR(50),
	event_id BIGINT,
	created_at TIMESTAMP WITHOUT TIME ZONE DEFAULT now() NOT NULL,
	PRIMARY KEY (id),
	FOREIGN KEY(token_id) REFERENCES tokens (id) ON DELETE SET NULL
);

CREATE INDEX ix_usage_token_date ON usage_log (token_id, created_at);

CREATE INDEX ix_usage_provider_date ON usage_log (provider, created_at);

