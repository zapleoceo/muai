"""Переключатели хаба, моделей, памяти и реакций."""
from __future__ import annotations

from vera_shared.flags.spec import Flag

_HUB = ("mcp-hub",)
_BOT = ("bot-telegram",)
#: службы с DATABASE_URL
_DB = ("gateway", "mcp", "mcp-hub", "brain-triage", "brain-search", "bot-telegram", "ingestor-gmail", "ingestor-telegram",
       "ingestor-slack", "media-worker", "dashboard", "dispatcher", "finance")
_BY_CAPABILITY = "вызовы идут по capability, названные на проде очереди она не зовёт"

FLAGS = (
    Flag("AGENT_QUEUES", "text", "off", "Очереди агентов Брокера: `on` — все, иначе имена через запятую",
         ("gateway", "mcp", "brain-triage", "brain-search"),
         gaps=dict.fromkeys(("dashboard", "dispatcher", "bot-telegram", "finance", "media-worker"), _BY_CAPABILITY)),
    Flag("MEMORY_MODELS", "toggle", "off", "Модели памяти", ("gateway", "mcp", "brain-search")),
    Flag("MEMORY_AGENT_QUEUE", "text", "agent.memory", "Очередь моделей памяти", ("gateway", "mcp", "brain-search")),
    Flag("KNOWLEDGE_QUEUE", "mode", "off", "Очередь знаний в тени", ("brain-triage",), ("off", "shadow")),
    Flag("KNOWLEDGE_FACTS", "mode", "off", "Разбор фактов: только правила или правила и модель; нужны дата и очередь знаний",
         ("brain-triage",), ("off", "rules", "model")),
    Flag("KNOWLEDGE_FACTS_SINCE", "text", "", "Дата начала разбора фактов, UTC; пусто — не разбирать", ("brain-triage",)),
    Flag("TRIAGE_PAIR_ROLES_ENABLED", "toggle", "off", "Роли пар по истории переписки", ("brain-triage",)),
    Flag("CONTEXT_CACHE", "toggle", "off", "Кэш контекста поиска", ("brain-search",)),
    Flag("AVATAR_BACKFILL_ENABLED", "toggle", "on", "Докачка аватаров Telegram", ("ingestor-telegram",)),
    Flag("PULT_LOOPS", "mode", "inproc", "Где идут фоновые циклы Пульта: в процессе экранов или в vera3-pult-worker", ("dashboard",),
         ("inproc", "service")),
    Flag("INSTAGRAM_DIRECT", "toggle", "off", "Приём личного Instagram Direct в события, раз в 10 минут", ("dashboard",)),
    Flag("CONSOLE_STUDIO_SCHEDULER", "toggle", "off", "Процессы Студии по расписанию", ("dashboard",)),
    Flag("TELEGRAM_REACT_ENABLED", "toggle", "off", "Реакция Веры на входящие Telegram", ("bot-telegram", "ingestor-telegram")),
    Flag("BEER_AI_DAILY_EDITION", "toggle", "off", "Ежедневный выпуск BEER AI в 11:00 ICT; включать вместе с новым расписанием",
         ("dashboard", "ingestor-telegram")),
    Flag("BEER_AI_STANDING_POST", "toggle", "off", "Выпуск BEER AI уходит в канал без кнопки владельца, один раз за выпуск",
         ("ingestor-telegram",)),
    Flag("TELEGRAM_REACT_NOTIFY_PER_HOUR", "number", "60", "Уведомлений о входящих в час", _BOT),
    Flag("TELEGRAM_REACT_DRAFT_PER_HOUR", "number", "20", "Черновиков ответа в час", _BOT),
    Flag("TELEGRAM_REACT_MAX_AGE_MINUTES", "number", "60", "Сообщения старше не вызывают реакции, минут", _BOT),
    Flag("HUB_TASK_SESSIONS", "toggle", "off", "Хаб выдаёт права на время аренды карточки", _HUB, strict=True),
    Flag("HUB_TASK_ASSIGNMENTS", "text", "", "Назначения инструментов по билетам сессий Хаба", _HUB),
    Flag("HUB_CATALOG_MODE", "toggle", "off", "Хаб показывает каталог вместо всех инструментов", _HUB),
    Flag("HUB_RESPONSE_CACHE", "toggle", "off", "Кэш ответов хаба", _HUB),
    Flag("HUB_SOURCE_STATS", "toggle", "off", "Статистика полезности источников хаба", _HUB),
    Flag("HUB_INTERNAL_HOSTS", "text", "mcp", "Внутренние адреса, куда хабу можно ходить", _HUB),
    Flag("HUB_OAUTH_ACTORS", "text", "claude-duet,dot,claude-cloud,codex-cloud", "Кому владелец может выдать хаб", ("mcp", "mcp-hub")),
    Flag("HUB_DELEGATE_CLIENTS", "text", "hub", "Клиенты, которые передают имя агента хаба", ("mcp",)),
    Flag("DB_STATEMENT_TIMEOUT_S", "number", "30", "Срок запроса к Postgres, секунд; 0 — без срока", _DB),
    Flag("DB_LOCK_TIMEOUT_S", "number", "10", "Срок ожидания замка Postgres, секунд; 0 — без срока", _DB),
    Flag("DB_IDLE_IN_TRANSACTION_TIMEOUT_S", "number", "60", "Срок открытой транзакции без запросов, секунд; 0 — без срока", _DB),
)
