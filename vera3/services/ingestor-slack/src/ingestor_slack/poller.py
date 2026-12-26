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
from time import monotonic, time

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
from ingestor_slack.slack_cursor import (
    UNREADABLE_RETRY_H,
    listing_floor,
    newer_than,
    newest_ts,
    oldest_ts,
    skip_unreadable,
)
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
# Первый ответ может прийти, когда корень уже прочитан: тогда виден только сам корень с `latest_reply`.
# Каждый опрос перечитывает сутки (та же одна страница), раз в час — весь срок наблюдения.
THREAD_LOOKBACK_S = 86400
THREAD_DEEP_EVERY_S = 3600
_deep_at: dict[str, float] = {}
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
                       budget: PermalinkBudget, latest: dict[str, str] | None = None) -> int:
    """Догнать ответы в наблюдаемых тредах канала. `latest`: последний ответ по корню, если он известен."""
    saved = 0
    for thread in await store.due_threads(
        row.conversation_id, limit=THREADS_PER_RUN, watch_days=THREAD_WATCH_DAYS, latest=latest,
    ):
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
        except SlackAuthError:
            raise
        except Exception as e:  # noqa: BLE001 — один тред не должен рвать прогон канала
            log.warning("slack/%s: тред %s не забрал: %s", row.name, thread.thread_ts,
                        type(e).__name__)
            # Курсор на месте, но тред уходит в конец очереди: иначе двадцать
            # сбойных заняли бы её целиком и остальные не проверялись бы никогда.
            await store.save_thread_cursor(thread.id, None, None)
            continue
        saved += len(fresh)
        cursor = newest_ts(replies) if complete else None
        await store.save_thread_cursor(
            thread.id, cursor, parse_ts(cursor) if cursor else None)
    return saved


async def _watch_roots(row: SlackConversationRow, listed: list[dict]) -> dict[str, str]:
    """Корневые сообщения тредов — под наблюдение, ответы придут отдельно. → последний ответ по корню."""
    latest_replies: dict[str, str] = {}
    for message in listed:
        ts = str(message.get("ts") or "")
        if ts and str(message.get("thread_ts") or "") == ts:
            latest = str(message.get("latest_reply") or "") or None
            await store.watch_thread(row.conversation_id, ts, latest, parse_ts(latest or ts))
            if latest:
                latest_replies[ts] = latest
    return latest_replies


async def poll_conversation(client: SlackClient, row: SlackConversationRow,
                            me_id: str, account: str, names: Profiles,
                            budget: PermalinkBudget | None = None) -> int:
    """Новое сверху до курсора, затем недочитанные промежутки. Каждая страница сразу записана вместе с курсором."""
    budget = budget or PermalinkBudget()
    cid = row.conversation_id
    gaps = await store.load_gaps(cid)
    # Пока есть недочитанное, страницы идут на него: под курсор не заглядываем.
    deep = not gaps and monotonic() >= _deep_at.get(cid, 0.0)
    lookback = THREAD_WATCH_DAYS * 86400 if deep else THREAD_LOOKBACK_S
    bottom = row.last_ts or bootstrap_ts()
    floor = listing_floor(bottom, time(), lookback) if row.last_ts and not gaps else bottom
    saved, pages = 0, MAX_PAGES
    latest_replies: dict[str, str] = {}
    spans: list[tuple[str, str | None]] = [(bottom, None), *((low, high) for low, high in gaps)]
    for index, (low, high) in enumerate(spans):
        later = [list(gap) for gap in spans[index + 1:]]
        edge, page, done = high, None, False
        while pages:
            pages -= 1
            try:
                listed, page = await client.history(
                    cid, oldest=low if index else floor, latest=high, cursor=page)
            except SlackAuthError:
                raise
            except Exception as e:  # noqa: BLE001 — канал мог быть удалён под нами
                # Нечитаемый канал — ожидаемое состояние, а не авария: `Slackbot`
                # отдаётся списком, но истории у него нет никогда. ERROR раз в опрос
                # давал 240 записей в сутки и прятал настоящие сбои.
                say = log.warning if slack_channel_unreadable(str(e)) else log.error
                say("slack/%s: не забрал историю: %s", row.name, e)
                await store.save_cursor(cid, None, str(e)[:500])
                return saved
            messages = [m for m in listed if newer_than(str(m.get("ts") or ""), low)]
            saved += len(await store.save_events(
                await _events_from(messages, row, me_id, account, names, client, budget),
                profiles=names))
            latest_replies |= await _watch_roots(row, listed)
            # История идёт от новых к старым: дошли до прочитанного — промежуток закрыт.
            done = done or not page or len(messages) < len(listed)
            top = newest_ts(messages) if edge is None else None
            edge = oldest_ts(messages) or edge
            unread = [] if done or edge is None else [[low, edge]]
            await store.save_cursor(cid, top, None, unread + later)
            if not page:
                break
        if deep and row.last_ts and index == 0 and done:
            _deep_at[cid] = monotonic() + THREAD_DEEP_EVERY_S
        if not done:
            log.warning("slack/%s: бэклог глубже %d страниц — дочитаю в следующий обход", row.name, MAX_PAGES)
            break

    saved += await poll_threads(client, row, me_id, account, names, budget, latest_replies)
    if saved:
        log.info("slack/%s: %d новых событий", row.name, saved)
    return saved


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
            try:
                await poll_conversation(client, row, session.me_id,
                                        session.account, names, permalink_budget)
            except SlackAuthError:
                raise
            except Exception as e:  # noqa: BLE001 — остальные каналы читаются дальше
                # Только имя ошибки: в тексте ошибки базы лежат сами сообщения.
                log.error("slack/%s: канал не сохранён: %s", row.name, type(e).__name__)
                await store.save_cursor(row.conversation_id, None, type(e).__name__)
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
