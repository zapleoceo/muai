"""Env-configurable tuning constants for the triage worker."""
from __future__ import annotations

import os

from vera_shared import flags
from vera_shared.projects.rules import chat_id_canon_sql

POLL_INTERVAL_S = float(os.environ.get("TRIAGE_POLL_INTERVAL_S", "5"))
BATCH_SIZE = int(os.environ.get("TRIAGE_BATCH_SIZE", "16"))
CONCURRENCY = int(os.environ.get("TRIAGE_CONCURRENCY", "5"))
PACE_BETWEEN_S = float(os.environ.get("TRIAGE_PACE_S", "0.5"))
WORKER_ID = os.environ.get("HOSTNAME", "worker") + ":" + str(os.getpid())
# Сколько секунд триаж может работать прежде чем watchdog считает его мёртвым.
# Должно быть БОЛЬШЕ чем самый медленный LLM-вызов × CONCURRENCY.
STUCK_AFTER_S = int(os.environ.get("TRIAGE_STUCK_AFTER_S", "600"))

# Живое сообщение (не рассылка) этого возраста разбирается раньше остального (claim.is_live).
# Старше суток — уже архив: он идёт вместе со всеми, свежее первым.
LIVE_WINDOW_S = 86400

# Доэмбеддинг событий, оставшихся без вектора (reembed.py).
REEMBED_INTERVAL_S = float(os.environ.get("TRIAGE_REEMBED_INTERVAL_S", "600"))
REEMBED_BATCH = int(os.environ.get("TRIAGE_REEMBED_BATCH", "50"))

# Пересборка pair_stats — взаимодействия пар для «связь как пара» (pair_stats_loop.py).
# Один проход ~10 с на 470 тыс. событий; контакты меняются медленно, шести часов хватает.
PAIR_STATS_INTERVAL_S = float(os.environ.get("TRIAGE_PAIR_STATS_INTERVAL_S", "21600"))
PAIR_STATS_START_DELAY_S = float(os.environ.get("TRIAGE_PAIR_STATS_START_DELAY_S", "300"))

# Связи событий с сущностями (event_entities, links_loop.py): пачки новых событий после
# курсора. 200 событий × 5 пачек за проход покрывает суточный поток (~2 000) за минуты.
LINKS_INTERVAL_S = float(os.environ.get("TRIAGE_LINKS_INTERVAL_S", "60"))
LINKS_START_DELAY_S = float(os.environ.get("TRIAGE_LINKS_START_DELAY_S", "120"))
LINKS_BATCH = int(os.environ.get("TRIAGE_LINKS_BATCH", "200"))
LINKS_MAX_BATCHES = int(os.environ.get("TRIAGE_LINKS_MAX_BATCHES", "5"))

# Роли пар по истории переписки (pair_roles_loop.py): до BATCH пар за проход, раз в 30 минут,
# пары владельца первыми. Выключено по умолчанию — первый проход тратит бюджет брокера на всю
# очередь устоявшихся пар; включать после просмотра dry-run (scripts/infer_pair_roles.py).
PAIR_ROLES_ENABLED = flags.on("TRIAGE_PAIR_ROLES_ENABLED")
PAIR_ROLES_INTERVAL_S = float(os.environ.get("TRIAGE_PAIR_ROLES_INTERVAL_S", "1800"))
PAIR_ROLES_BATCH = int(os.environ.get("TRIAGE_PAIR_ROLES_BATCH", "20"))
PAIR_ROLES_START_DELAY_S = float(os.environ.get("TRIAGE_PAIR_ROLES_START_DELAY_S", "600"))

# Очередь знаний в тени (knowledge_loop.py, KNOWLEDGE_QUEUE=shadow): до BATCH изменений и до BATCH
# событий архива за проход, пауза INTERVAL_S общая на все реплики.
KNOWLEDGE_INTERVAL_S = max(1.0, float(os.environ.get("KNOWLEDGE_QUEUE_INTERVAL_S", "10")))
KNOWLEDGE_BATCH = min(1000, max(1, int(os.environ.get("KNOWLEDGE_QUEUE_BATCH", "200"))))
KNOWLEDGE_START_DELAY_S = float(os.environ.get("KNOWLEDGE_QUEUE_START_DELAY_S", "180"))
# Разбор фактов (facts_loop.py, KNOWLEDGE_FACTS): строк за проход каждой реплики.
KNOWLEDGE_FACTS_BATCH = min(200, max(1, int(os.environ.get("KNOWLEDGE_FACTS_BATCH", "20"))))

# ─── Групповой батчинг ───────────────────────────────────────────────────────
# Rate limiter (backfill_max_per_hour) считает LLM-ВЫЗОВЫ, не события. Группы
# (супергруппы + легаси Chat) — короткие сообщения (медиана ~260 симв.),
# батчим по TRIAGE_GROUP_BATCH_SIZE в ОДИН вызов → в N раз больше событий на
# тот же call-budget. Каналы (длиннее, медиана ~370, p99 ~2200) и личные чаты
# — НЕ батчим: канал — искажает контекст пачкой разнородных постов, личка —
# каждое сообщение Димы разбирается отдельно с полным вниманием модели.
TRIAGE_GROUP_BATCH_SIZE = int(os.environ.get("TRIAGE_GROUP_BATCH_SIZE", "10"))
# Safety valve: даже если чат числится "group", один аномально длинный текст
# не должен раздувать один LLM-вызов — сборка батча останавливается раньше
# TRIAGE_GROUP_BATCH_SIZE, если суммарный текст превысил это число символов.
TRIAGE_GROUP_BATCH_MAX_CHARS = int(os.environ.get("TRIAGE_GROUP_BATCH_MAX_CHARS", "6000"))

#: Потолок одного сообщения в групповой пачке. Голова и хвост, а не начало:
#: итог длинного сообщения (сумма, срок, просьба) обычно стоит в конце.
BATCH_EVENT_CHARS = 4_000
#: Размер одной пачки писем рассылки. Первый шаг очереди agent.triage — Groq, у бесплатного ключа
#: 8000 токенов в минуту вместе с запасом на ответ. Больший запрос получает 429 всегда и остужает
#: ключ, нужный живым сообщениям. На проде 18-24.12.2026 у Groq выходило не меньше 1.94 знака на
#: токен, считаем по 2: 8000 × 2 = 16000 знаков, минус 1000 на запас ответа (500 токенов) и 2200 на
#: инструкции. Каждое письмо занимает ещё 800: ответ на него (350 токенов) и заголовок.
BULK_BATCH_CHARS = 12_800
BULK_EVENT_OVERHEAD_CHARS = 800

# ─── Порог rel-extract ───────────────────────────────────────────────────────
# Каждое прошедшее событие = отдельный LLM-вызов capability='structured' плюс
# до десятка сессий к БД на резолв сущностей — самая дорогая фоновая работа
# триажа. Порог должен отсекать шум.
#
# Шкала importance — 0-100 (brain_triage/schemas.py, prompts.py). Порог стоял
# на 3 и пропускал ~весь поток, хотя комментарий рядом обещал «только
# high-signal события»: похоже, писался в расчёте на шкалу 1-5. 60 — это
# «модель считает событие заметно важнее среднего»; ниже начинается бытовая
# переписка, из которой rel-extract и так почти ничего не достаёт.
#
# Ставить 0 = прежнее поведение (строить граф по всему подряд).
REL_EXTRACT_MIN_IMPORTANCE = int(os.environ.get("TRIAGE_REL_MIN_IMPORTANCE", "60"))

# Потолок ОДНОВРЕМЕННЫХ rel-extract на реплику. Задачи фоновые и не
# ожидаются, поэтому без потолка их число ограничено только тем, как быстро
# крутится process_pending: цикл повторяется каждые ~1-3 с при наличии
# работы, а одна задача живёт до BROKER_JOB_DEADLINE_S (120 с). Пул реплики —
# 10 соединений (pool_size 3 + overflow 7), и он же обслуживает claim, запись
# статусов, watchdog и retry-цикл. Три — чтобы фоновая работа не могла
# выесть пул у переднего плана.
REL_EXTRACT_CONCURRENCY = int(os.environ.get("TRIAGE_REL_CONCURRENCY", "3"))
# Свой предохранитель поверх брокерского: у переднего плана wait_for есть
# (concurrency.py), у фонового пути не было вовсе.
REL_EXTRACT_TIMEOUT_S = float(os.environ.get("TRIAGE_REL_TIMEOUT_S", "180"))

# Каноникализация chat_id (снимает -100-префикс супергрупп) для матча с
# project_membership. alias 'e' — таблица events в project_override.py.
CHAT_CANON = chat_id_canon_sql("e")
