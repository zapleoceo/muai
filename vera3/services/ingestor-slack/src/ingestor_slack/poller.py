"""Slack poller — раз в N секунд забирает новые сообщения каждого канала.

Курсор — `ts` последнего разобранного сообщения: у Slack это одновременно и
время, и идентификатор сообщения в канале, поэтому хвост не теряется при
всплеске активности (та же грабля, что чинили у gmail с date-granular `after:`).

Треды опрашиваются ОТДЕЛЬНО и это не тонкость, а обязательное условие:
`conversations.history` отдаёт только корневое сообщение треда. Ответы в нём
надо забирать через `conversations.replies`, а тред, чьё корневое сообщение
старше курсора, в истории вообще не появится — сколько бы новых ответов там ни
было. Без наблюдения за тредами обсуждения в Slack были бы невидимы навсегда.

Кэш профилей — `slack_profiles`, разбор сообщений в события — `slack_events`,
чистые решения о курсоре — `slack_cursor`; здесь всё реэкспортируется.
`PermalinkBudget` и `_Session` остаются здесь: тесты подменяют
`poller.PERMALINK_POLL_BUDGET_S` и `poller.SlackClient`.
"""
from __future__ import annotations

import asyncio
import logging
import os

from vera_shared.db.engine import init_engine
from vera_shared.db.models_sources import SlackConversationRow
from vera_shared.ingest import poll_forever
from vera_shared.ingest_policy import (
    is_ignored_slack_channel,
    slack_channel_unreadable,
)
from vera_shared.timeutil import utc_naive_now

from ingestor_slack import auth, store
from ingestor_slack.client import SlackAuthError, SlackClient
from ingestor_slack.mapper import parse_ts
from ingestor_slack.slack_cursor import UNREADABLE_RETRY_H, newest_ts, skip_unreadable
from ingestor_slack.slack_events import (
    PERMALINK_CONCURRENCY,
    PERMALINK_TIMEOUT_S,
    events_from,
)
from ingestor_slack.slack_profiles import Profiles

__all__ = [
    "PERMALINK_CONCURRENCY",
    "PERMALINK_TIMEOUT_S",
    "UNREADABLE_RETRY_H",
    "PermalinkBudget",
    "Profiles",
    "bootstrap_ts",
    "main_loop",
    "newest_ts",
    "parse_ts",
    "poll_channel_safely",
    "poll_conversation",
    "poll_once",
    "poll_threads",
    "skip_unreadable",
]

log = logging.getLogger("slack")

POLL_S = int(os.environ.get("SLACK_POLL_S", "300"))
BOOTSTRAP_DAYS = int(os.environ.get("SLACK_BOOTSTRAP_DAYS", "7"))
MAX_PAGES = int(os.environ.get("SLACK_MAX_PAGES", "20"))
# Сколько тредов проверяем за прогон на канал и как долго держим их под
# наблюдением. Оба потолка — про расход вызовов, а не про полноту: тред просто
# проверяется реже, а не выпадает.
THREADS_PER_RUN = int(os.environ.get("SLACK_THREADS_PER_RUN", "20"))
THREAD_WATCH_DAYS = int(os.environ.get("SLACK_THREAD_WATCH_DAYS", "21"))
PERMALINK_POLL_BUDGET_S = 10
DENY_CHANNELS = frozenset(
    x.strip().lstrip("#").lower()
    for x in os.environ.get("SLACK_DENY_CHANNELS", "").split(",") if x.strip()
)

_events_from = events_from


def bootstrap_ts() -> str:
    return f"{(utc_naive_now().timestamp() - BOOTSTRAP_DAYS * 86400):.6f}"


class PermalinkBudget:
    """Bound all optional URL lookups in one poll cycle, including threads."""

    def __init__(self) -> None:
        self.deadline: float | None = None
        self.failures = 0
        self.disabled = False

    def remaining(self) -> float:
        now = asyncio.get_running_loop().time()
        if self.deadline is None:
            self.deadline = now + PERMALINK_POLL_BUDGET_S
        return max(0.0, self.deadline - now)


async def poll_threads(client: SlackClient, row: SlackConversationRow,
                       me_id: str, account: str, names: Profiles,
                       budget: PermalinkBudget) -> int:
    """Догнать ответы в наблюдаемых тредах канала."""
    saved = 0
    for thread in await store.due_threads(
        row.conversation_id, limit=THREADS_PER_RUN, watch_days=THREAD_WATCH_DAYS,
    ):
        # Сбой разбора или записи одного треда не рвёт остальные: курсор этого
        # треда не двигается, ответы заберутся в следующий прогон.
        try:
            messages, complete = await client.replies(
                row.conversation_id, thread.thread_ts,
                oldest=thread.last_reply_ts, max_pages=MAX_PAGES,
            )
            # Первый элемент ответа — корневое сообщение; оно уже пришло историей.
            replies = [m for m in messages if str(m.get("ts")) != thread.thread_ts]
            fresh = await store.save_events(
                await _events_from(replies, row, me_id, account, names, client, budget),
                profiles=names)
            saved += len(fresh)
            cursor = newest_ts(replies) if complete else None
            await store.save_thread_cursor(
                thread.id, cursor, parse_ts(cursor) if cursor else None)
        except SlackAuthError:
            raise
        except Exception as e:  # noqa: BLE001 — один тред не должен рвать прогон канала
            log.warning("slack/%s: тред %s не забрал: %s", row.name, thread.thread_ts, e)
            continue
    return saved


async def poll_conversation(client: SlackClient, row: SlackConversationRow,
                            me_id: str, account: str, names: Profiles,
                            budget: PermalinkBudget | None = None) -> int:
    budget = budget or PermalinkBudget()
    try:
        messages, complete = await client.history(
            row.conversation_id, oldest=row.last_ts or bootstrap_ts(),
            max_pages=MAX_PAGES,
        )
    except SlackAuthError:
        raise
    except Exception as e:  # noqa: BLE001 — канал мог быть удалён под нами
        # Нечитаемый канал — ожидаемое состояние, а не авария: `Slackbot`
        # отдаётся списком, но истории у него нет никогда. ERROR раз в опрос
        # давал 240 записей в сутки и прятал настоящие сбои.
        say = log.warning if slack_channel_unreadable(str(e)) else log.error
        say("slack/%s: не забрал историю: %s", row.name, e)
        await store.save_cursor(row.conversation_id, None, str(e)[:500])
        return 0

    saved = len(await store.save_events(
        await _events_from(messages, row, me_id, account, names, client, budget),
        profiles=names))

    # Корневые сообщения тредов — под наблюдение, ответы придут отдельно.
    for message in messages:
        ts = str(message.get("ts") or "")
        if ts and str(message.get("thread_ts") or "") == ts:
            await store.watch_thread(row.conversation_id, ts,
                                     str(message.get("latest_reply") or "") or None,
                                     parse_ts(ts))

    if not complete:
        log.warning("slack/%s: бэклог глубже %d страниц — курсор не двигаю",
                    row.name, MAX_PAGES)
    await store.save_cursor(row.conversation_id,
                            newest_ts(messages) if complete else None, None)

    saved += await poll_threads(client, row, me_id, account, names, budget)
    if saved:
        log.info("slack/%s: %d новых событий", row.name, saved)
    return saved


async def poll_channel_safely(client: SlackClient, row: SlackConversationRow,
                              me_id: str, account: str, names: Profiles,
                              budget: PermalinkBudget) -> int:
    """Опрос канала, сбой которого не обрывает обход остальных.

    Раньше исключение из разбора или записи (не из чтения истории) выходило
    из цикла `poll_once`, и каналы после сломанного не опрашивались до
    следующего прогона — при постоянной ошибке никогда. Курсор сломанного
    канала не двигается: сообщения заберутся, когда ошибка уйдёт. Отказ в
    доступе по-прежнему поднимается — он общий на весь воркспейс.
    """
    try:
        return await poll_conversation(client, row, me_id, account, names, budget)
    except SlackAuthError:
        raise
    except Exception as e:  # noqa: BLE001 — один канал не должен рвать обход
        log.error("slack/%s: канал пропущен до следующего прогона: %s",
                  row.name, type(e).__name__)
        try:
            await store.save_cursor(row.conversation_id, None,
                                    f"poll_failed: {type(e).__name__}"[:500])
        except Exception as mark:  # noqa: BLE001 — отметка вторична, обход важнее
            log.warning("slack/%s: ошибку канала не записал: %s",
                        row.name, type(mark).__name__)
        return 0


class _Session:
    """Клиент, «кто я» и кэш имён. Пересобирается после отказа в доступе."""

    def __init__(self) -> None:
        self.client: SlackClient | None = None
        self.me_id = ""
        self.account = ""
        self.names: Profiles | None = None
        self.auth_row: int | None = None

    async def connect(self) -> tuple[SlackClient, Profiles]:
        if self.client is None or self.names is None:
            token, self.auth_row = await auth.load_token()
            self.client = SlackClient(token)
            me = await self.client.whoami()
            self.me_id = str(me.get("user_id") or "")
            self.account = f"{me.get('team') or 'slack'}/{me.get('user') or 'me'}"
            self.names = Profiles(self.client)
            await auth.mark_ok(self.auth_row)
            log.info("Slack: %s (%s), токен %s, опрос каждые %sс",
                     self.account, self.me_id,
                     "из дашборда" if self.auth_row else "из окружения", POLL_S)
        return self.client, self.names

    def reset(self) -> None:
        self.client = None
        self.names = None


async def poll_once(session: _Session) -> None:
    """Один прогон: список каналов, отсев, опрос каждого оставшегося.

    Модульная функция, а не замыкание внутри main_loop: отсев — единственное,
    что стоит между воркспейсом и 240 ERROR в сутки, и он обязан проверяться
    тестом, а замыкание для теста недостижимо.
    """
    try:
        client, names = await session.connect()
        raw = await client.list_conversations()
        await names.resolve({str(c.get("user") or "") for c in raw if c.get("is_im")})
        permalink_budget = PermalinkBudget()
        for row in await store.upsert_conversations(raw, names.known):
            # Личку денай-лист не касается: он про шумные служебные каналы.
            if row.kind != "im" and is_ignored_slack_channel(row.name, DENY_CHANNELS):
                continue
            if skip_unreadable(row.last_error, row.last_polled_at, utc_naive_now()):
                continue
            await poll_channel_safely(client, row, session.me_id,
                                      session.account, names, permalink_budget)
            await asyncio.sleep(1)
    except SlackAuthError as e:
        # Токен отозван или прав не хватает — гасим строку, чтобы дашборд
        # показывал «переподключить», а не «подключено» при мёртвом токене.
        await auth.mark_dead(session.auth_row, str(e))
        session.reset()
        raise


async def main_loop() -> None:
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    await init_engine()
    session = _Session()
    await poll_forever(name="slack", poll_once=lambda: poll_once(session),
                       interval_s=POLL_S, auth_error=SlackAuthError, log=log)


if __name__ == "__main__":
    asyncio.run(main_loop())
