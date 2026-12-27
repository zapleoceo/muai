"""Slack: обход каналов, курсоры и — главное — треды.

Ответы в тредах НЕ приходят в conversations.history, а тред, чьё корневое
сообщение старше курсора, не появится в истории вовсе. Именно этот класс
потери здесь и проверяется: без наблюдения за тредами обсуждения в Slack были
бы невидимы навсегда.
"""
from __future__ import annotations

import asyncio
import os
import sys
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select

sys.path.insert(0, os.path.join(
    os.path.dirname(__file__), "..", "..", "services", "ingestor-slack", "src"))

os.environ.setdefault("SLACK_USER_TOKEN", "xoxp-test")

from ingestor_slack import poller, store  # noqa: E402

ME = "U0ME"

# Треды держатся под наблюдением ограниченный срок (SLACK_THREAD_WATCH_DAYS),
# поэтому метки времени в тестах отсчитываются от «сейчас», а не зашиты числом:
# зашитые протухли бы вместе с окном.
_NOW = datetime.now(tz=timezone.utc).timestamp()


def _ts(offset_s: float) -> str:
    """`ts` Slack, сдвинутый от текущего момента. Отрицательный — в прошлое."""
    return f"{_NOW + offset_s:.6f}"


class _FakeClient:
    """История по каналам и ветки по тредам, с записью параметров вызовов."""

    def __init__(self, history=None, replies=None, users=None):
        self._history = history or {}
        self._replies = replies or {}
        self._users = users or {}
        self.history_calls: list[dict] = []
        self.reply_calls: list[dict] = []
        self.permalink_calls: list[tuple[str, str]] = []
        self.permalink_error: Exception | None = None

    async def history(self, channel, *, oldest, latest=None, cursor=None):
        self.history_calls.append({"channel": channel, "oldest": oldest})
        messages, complete = self._history.get(channel, ([], True))
        return messages, None if complete else "next"

    async def replies(self, channel, thread_ts, *, oldest, max_pages):
        self.reply_calls.append({"channel": channel, "ts": thread_ts, "oldest": oldest})
        return self._replies.get((channel, thread_ts), ([], True))

    async def user_info(self, user_id):
        return self._users.get(user_id, {"real_name": user_id, "profile": {}})

    async def get_permalink(self, channel, message_ts):
        self.permalink_calls.append((channel, message_ts))
        if self.permalink_error:
            raise self.permalink_error
        return f"https://acme.slack.com/archives/{channel}/p{message_ts.replace('.', '')}"


@pytest.mark.asyncio
async def test_permalink_client_uses_existing_api_call(monkeypatch):
    from ingestor_slack.client import SlackClient

    client = SlackClient("xoxp-test")
    seen = []

    async def fake_call(method, **params):
        seen.append((method, params))
        return {"ok": True, "permalink": "https://acme.slack.com/archives/C1/p1756200000000100"}

    monkeypatch.setattr(client, "_call", fake_call)
    assert await client.get_permalink("C1", "1756200000.000100") == (
        "https://acme.slack.com/archives/C1/p1756200000000100")
    assert seen == [("chat.getPermalink", {
        "channel": "C1", "message_ts": "1756200000.000100"})]


@pytest.mark.asyncio
async def test_slow_permalink_page_keeps_all_messages_and_cancels_lookups(monkeypatch):
    from unittest.mock import AsyncMock

    class SlowClient(_FakeClient):
        active = 0
        cancelled = 0

        async def get_permalink(self, channel, message_ts):
            self.active += 1
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                self.cancelled += 1
                raise
            finally:
                self.active -= 1

    messages = [_msg(f"1756200000.{i:06d}") for i in range(1000)]
    client = SlowClient(history={"Cbulk": (messages, True)})
    row = SimpleNamespace(conversation_id="Cbulk", name="bulk", kind="channel",
                          is_private=False, last_ts="old")
    saved_specs = []

    async def save_events(specs, *, profiles):
        saved_specs.extend(specs)
        return specs

    cursor = AsyncMock()
    monkeypatch.setattr(poller, "PERMALINK_POLL_BUDGET_S", 0.02)
    monkeypatch.setattr(store, "save_events", save_events)
    monkeypatch.setattr(store, "load_gaps", AsyncMock(return_value=[]))
    monkeypatch.setattr(store, "save_cursor", cursor)
    monkeypatch.setattr(poller, "poll_threads", AsyncMock(return_value=0))
    assert await poller.poll_conversation(client, row, ME, "acme/dima",
                                          poller.Profiles(client)) == 1000
    assert len(saved_specs) == 1000
    assert all("permalink" not in spec["metadata_"] for spec in saved_specs)
    assert cursor.await_args.args[1] == messages[-1]["ts"]
    assert client.cancelled > 0
    assert client.active == 0


@pytest.mark.asyncio
async def test_permalink_errors_open_circuit_for_large_page():
    row = SimpleNamespace(conversation_id="Cbulk", name="bulk", kind="channel",
                          is_private=False)
    client = _FakeClient()
    client.permalink_error = RuntimeError("lookup unavailable")
    messages = [_msg(f"1756200000.{i:06d}") for i in range(1000)]
    specs = await poller._events_from(messages, row, ME, "acme/dima",
                                      poller.Profiles(client), client,
                                      poller.PermalinkBudget())
    assert len(specs) == 1000
    assert len(client.permalink_calls) <= poller.PERMALINK_CONCURRENCY


def _msg(ts, text="сообщение", user="UKOL", **over):
    return {"ts": ts, "user": user, "text": text, **over}


async def _conversation(cid="C1", name="general", kind="channel", cursor=None):
    from vera_shared.db.engine import get_session
    from vera_shared.db.models_sources import SlackConversationRow
    async with get_session() as s:
        s.add(SlackConversationRow(conversation_id=cid, name=name, kind=kind,
                                   is_private=False, last_ts=cursor, is_active=True))
    async with get_session() as s:
        return (await s.execute(
            select(SlackConversationRow)
            .where(SlackConversationRow.conversation_id == cid)
        )).scalar_one()


async def _cursor(cid="C1"):
    from vera_shared.db.engine import get_session
    from vera_shared.db.models_sources import SlackConversationRow
    async with get_session() as s:
        return (await s.execute(
            select(SlackConversationRow.last_ts)
            .where(SlackConversationRow.conversation_id == cid)
        )).scalar_one()


async def _event_count():
    from vera_shared.db.engine import get_session
    from vera_shared.db.models import EventRow
    async with get_session() as s:
        return (await s.execute(
            select(func.count()).select_from(EventRow)
            .where(EventRow.source == "slack")
        )).scalar_one()


async def _event_metadata(source_event_id):
    from vera_shared.db.engine import get_session
    from vera_shared.db.models import EventRow
    async with get_session() as s:
        return (await s.execute(
            select(EventRow.metadata_).where(
                EventRow.source == "slack",
                EventRow.source_event_id == source_event_id,
            )
        )).scalar_one()


async def _watched(cid="C1"):
    from vera_shared.db.engine import get_session
    from vera_shared.db.models_sources import SlackThreadRow
    async with get_session() as s:
        return list((await s.execute(
            select(SlackThreadRow).where(SlackThreadRow.conversation_id == cid)
        )).scalars().all())


async def _run(client, row, names=None):
    names = names or poller.Profiles(client)
    return await poller.poll_conversation(client, row, ME, "acme/dima", names)


@pytest.mark.usefixtures("sqlite_db")
class TestHistory:

    @pytest.mark.asyncio
    async def test_cursor_moves_to_newest_message(self):
        row = await _conversation(cursor=_ts(-7200))
        client = _FakeClient(history={"C1": ([_msg(_ts(-100)),
                                             _msg(_ts(-200))], True)})
        assert await _run(client, row) == 2
        assert await _cursor() == _ts(-100)

    @pytest.mark.asyncio
    async def test_incomplete_backlog_keeps_its_unread_gap(self, monkeypatch):
        monkeypatch.setattr(poller, "MAX_PAGES", 1)
        row = await _conversation(cid="C2", cursor=_ts(-7200))
        client = _FakeClient(history={"C2": ([_msg(_ts(-200))], False)})
        await _run(client, row)
        # Курсор на новом сообщении, а недочитанная середина записана рядом.
        assert await _cursor("C2") == _ts(-200)
        assert await store.load_gaps("C2") == [[_ts(-7200), _ts(-200)]]

    @pytest.mark.asyncio
    async def test_repoll_of_same_messages_inserts_nothing(self):
        row = await _conversation(cid="C3", cursor="old")
        msgs = ([_msg(_ts(-200)), _msg(_ts(-100))], True)
        first = await _run(_FakeClient(history={"C3": msgs}), row)
        again = await _run(_FakeClient(history={"C3": msgs}), row)
        assert (first, again) == (2, 0)

    @pytest.mark.asyncio
    async def test_canonical_permalink_is_stored_and_repoll_is_idempotent(self):
        ts = _ts(-200)
        row = await _conversation(cid="C6", cursor="old")
        client = _FakeClient(history={"C6": ([_msg(ts)], True)})
        assert await _run(client, row) == 1
        expected = f"https://acme.slack.com/archives/C6/p{ts.replace('.', '')}"
        assert (await _event_metadata(f"C6:{ts}"))["permalink"] == expected
        assert await _run(client, row) == 0
        assert await _event_count() == 1

    @pytest.mark.asyncio
    async def test_permalink_failure_keeps_event_and_cursor(self):
        ts = _ts(-200)
        row = await _conversation(cid="C7", cursor="old")
        client = _FakeClient(history={"C7": ([_msg(ts)], True)})
        client.permalink_error = RuntimeError("temporary failure")
        assert await _run(client, row) == 1
        assert "permalink" not in await _event_metadata(f"C7:{ts}")
        assert await _cursor("C7") == ts

    @pytest.mark.asyncio
    async def test_first_run_bootstraps_from_a_window_not_from_zero(self):
        row = await _conversation(cid="C4", cursor=None)
        client = _FakeClient(history={"C4": ([], True)})
        await _run(client, row)
        oldest = float(client.history_calls[0]["oldest"])
        assert oldest > 0

    @pytest.mark.asyncio
    async def test_bot_messages_never_become_events(self):
        row = await _conversation(cid="C5", cursor="old")
        client = _FakeClient(history={"C5": (
            [_msg(_ts(-200), "deploy ok", bot_id="B1"),
             _msg(_ts(-100), "живой текст")], True)})
        assert await _run(client, row) == 1


@pytest.mark.usefixtures("sqlite_db")
class TestThreads:

    @pytest.mark.asyncio
    async def test_thread_parent_from_history_is_taken_under_watch(self):
        row = await _conversation(cid="T1", cursor="old")
        parent = _msg(_ts(-200), "обсудим?",
                      thread_ts=_ts(-200), reply_count=2,
                      latest_reply=_ts(-50))
        client = _FakeClient(history={"T1": ([parent], True)})
        await _run(client, row)
        watched = await _watched("T1")
        assert [t.thread_ts for t in watched] == [_ts(-200)]

    @pytest.mark.asyncio
    async def test_replies_are_ingested_and_parent_not_duplicated(self):
        row = await _conversation(cid="T2", cursor="old")
        parent_ts = _ts(-200)
        parent = _msg(parent_ts, "обсудим?", thread_ts=parent_ts, reply_count=1,
                      latest_reply=_ts(-50))
        client = _FakeClient(
            history={"T2": ([parent], True)},
            replies={("T2", parent_ts): (
                [parent, _msg(_ts(-50), "давай", user="UANN")], True)},
        )
        saved = await _run(client, row)
        # Корневое сообщение — одно событие, ответ — второе. Корень из
        # conversations.replies не должен задваивать событие из истории.
        assert saved == 2
        assert await _event_count() == 2

    @pytest.mark.asyncio
    async def test_reply_to_thread_older_than_cursor_is_still_fetched(self):
        """Ровно та ловушка, ради которой существует slack_threads.

        Корневое сообщение старше курсора — в conversations.history оно не
        придёт. Ответ на него мы обязаны забрать через наблюдаемый тред.
        """
        row = await _conversation(cid="T3", cursor=_ts(-150))
        old_parent_ts = _ts(-4000)
        # Тред уже под наблюдением с прошлого прогона, ответов ещё не видели.
        await store.watch_thread("T3", old_parent_ts, None,
                                 poller.parse_ts(old_parent_ts))
        client = _FakeClient(
            history={"T3": ([], True)},          # история пуста — корень стар
            replies={("T3", old_parent_ts): (
                [_msg(old_parent_ts, "старый вопрос"),
                 _msg(_ts(-10), "новый ответ", user="UANN")], True)},
        )
        saved = await _run(client, row)
        assert saved == 1
        assert client.reply_calls == [
            {"channel": "T3", "ts": old_parent_ts, "oldest": None}]
        # Курсор треда сдвинулся на разобранный ответ.
        assert (await _watched("T3"))[0].last_reply_ts == _ts(-10)

    @pytest.mark.asyncio
    async def test_incomplete_thread_keeps_its_cursor(self):
        row = await _conversation(cid="T4", cursor="old")
        parent_ts = _ts(-4000)
        await store.watch_thread("T4", parent_ts, None, poller.parse_ts(parent_ts))
        client = _FakeClient(
            history={"T4": ([], True)},
            replies={("T4", parent_ts): ([_msg(_ts(-10), "ответ")], False)},
        )
        await _run(client, row)
        assert (await _watched("T4"))[0].last_reply_ts is None

    @pytest.mark.asyncio
    async def test_threads_per_run_is_capped(self, monkeypatch):
        """Следить за каждым тредом каждые пять минут — сотни лишних вызовов.
        Ограничение сдвигает проверку по времени, но не теряет тред."""
        monkeypatch.setattr(poller, "THREADS_PER_RUN", 2)
        row = await _conversation(cid="T5", cursor="old")
        for i in range(5):
            ts = _ts(-3000 - i)
            await store.watch_thread("T5", ts, None, poller.parse_ts(ts))
        client = _FakeClient(history={"T5": ([], True)})
        await _run(client, row)
        assert len(client.reply_calls) == 2

    @pytest.mark.asyncio
    async def test_thread_is_read_only_when_it_has_a_newer_reply(self, monkeypatch):
        """Прочитанный тред не тратит ни вызов, ни место в прогоне. Новый ответ в нём не теряется."""
        monkeypatch.setattr(poller, "THREADS_PER_RUN", 1)
        row = await _conversation(cid="T6", cursor="old")
        quiet, busy = _ts(-3000), _ts(-2000)

        def client(quiet_reply, busy_reply):
            roots = [_msg(ts, thread_ts=ts, latest_reply=reply)
                     for ts, reply in ((quiet, quiet_reply), (busy, busy_reply))]
            return _FakeClient(history={"T6": (roots, True)}, replies={
                ("T6", root["ts"]): ([root, _msg(root["latest_reply"], user="UANN")], True) for root in roots})

        first = [client(_ts(-900), _ts(-800)) for _ in range(3)]
        for one in first:
            await _run(one, row)
        assert sorted(c["ts"] for one in first for c in one.reply_calls) == sorted([quiet, busy])
        later = client(_ts(-900), _ts(-10))
        assert await _run(later, row) == 1
        assert [c["ts"] for c in later.reply_calls] == [busy]


class _LiveClient(_FakeClient):
    """История отдаёт только сообщения новее `oldest`, как настоящая."""

    async def history(self, channel, *, oldest, latest=None, cursor=None):
        messages, following = await super().history(channel, oldest=oldest)
        return [m for m in messages if m["ts"] > oldest], following


@pytest.mark.usefixtures("sqlite_db")
class TestFirstReplyAfterTheRootWasRead:

    @pytest.mark.asyncio
    @pytest.mark.parametrize("age_s", [3600, 10 * 86400])
    async def test_first_reply_is_found(self, age_s, monkeypatch):
        """Корень прочитан без ответов и под наблюдение не попал. Первый ответ пришёл позже."""
        monkeypatch.setattr(poller, "_deep_at", {})
        cid, root = f"F{age_s}", _ts(-age_s)
        row = await _conversation(cid=cid, cursor=root)          # курсор стоит на корне
        client = _LiveClient(history={cid: ([_msg(root, "кто сделает?")], True)})
        assert await _run(client, row) == 0 and await _watched(cid) == []
        reply = _ts(-10)
        client = _LiveClient(
            history={cid: ([_msg(root, "кто сделает?", thread_ts=root, latest_reply=reply)], True)},
            replies={(cid, root): ([_msg(root), _msg(reply, "я", user="UANN")], True)})
        monkeypatch.setattr(poller, "_deep_at", {})              # прошёл час
        assert await _run(client, row) == 1
        assert await _cursor(cid) == root                        # корень не стал новым событием

    @pytest.mark.asyncio
    async def test_deep_listing_is_hourly_and_never_holds_the_cursor(self, monkeypatch):
        monkeypatch.setattr(poller, "_deep_at", {})
        monkeypatch.setattr(poller, "MAX_PAGES", 1)
        cursor = _ts(-60)
        row = await _conversation(cid="F1", cursor=cursor)
        # Глубокое чтение упёрлось в потолок страниц, но до курсора дошло.
        client = _FakeClient(history={"F1": ([_msg(_ts(-10)), _msg(_ts(-900))], False)})
        assert await _run(client, row) == 1
        assert await _cursor("F1") == _ts(-10)
        await _run(client, row)
        depth = [round((_NOW - float(call["oldest"])) / 86400) for call in client.history_calls]
        assert depth == [poller.THREAD_WATCH_DAYS, 1]


@pytest.mark.usefixtures("sqlite_db")
class TestConversationList:

    @pytest.mark.asyncio
    async def test_left_channel_is_deactivated_not_deleted(self):
        from vera_shared.db.engine import get_session
        from vera_shared.db.models_sources import SlackConversationRow
        await store.upsert_conversations(
            [{"id": "C9", "name": "живой"}, {"id": "C8", "name": "покинут"}], {})
        active = await store.upsert_conversations([{"id": "C9", "name": "живой"}], {})
        assert [r.conversation_id for r in active] == ["C9"]
        async with get_session() as s:
            gone = (await s.execute(
                select(SlackConversationRow)
                .where(SlackConversationRow.conversation_id == "C8")
            )).scalar_one()
        assert gone.is_active is False

    @pytest.mark.asyncio
    async def test_dm_takes_the_peers_name(self):
        """У лички своего имени нет — иначе в дашборде был бы столбец «D1»."""
        rows = await store.upsert_conversations(
            [{"id": "D1", "is_im": True, "user": "UKOL"}], {"UKOL": "Коля Петров"})
        assert (rows[0].name, rows[0].kind) == ("Коля Петров", "im")
        assert rows[0].is_private is True

    @pytest.mark.asyncio
    async def test_mpim_is_private_group(self):
        rows = await store.upsert_conversations(
            [{"id": "G1", "is_mpim": True, "name": "mpdm-a--b--c-1"}], {})
        assert (rows[0].kind, rows[0].is_private) == ("mpim", True)


class TestAuthResilience:
    """Падение без токена = crash-loop под restart:unless-stopped. Так уже
    было с ingestor-instagram, пока сессия неактивна — RestartCount рос без
    предела. Слушать ошибку и ждать обязан цикл, а не контейнер."""

    @pytest.mark.asyncio
    async def test_auth_error_resets_the_session_and_propagates(self, monkeypatch):
        from ingestor_slack import auth as auth_mod
        from ingestor_slack.client import SlackAuthError

        session = poller._Session()

        async def token():
            return "xoxp-live", None

        def boom(_token):
            raise SlackAuthError("token_revoked")

        monkeypatch.setattr(auth_mod, "load_token", token)
        monkeypatch.setattr(poller, "SlackClient", boom)
        with pytest.raises(SlackAuthError):
            await session.connect()
        assert session.client is None
        assert session.names is None

    @pytest.mark.asyncio
    async def test_connect_is_cached_between_runs(self, monkeypatch):
        from ingestor_slack import auth as auth_mod

        session = poller._Session()
        marked: list[int | None] = []

        async def token():
            return "xoxp-live", 7

        async def mark_ok(row_id):
            marked.append(row_id)

        class _C:
            calls = 0

            def __init__(self, _token):
                type(self).calls += 1

            async def whoami(self):
                return {"user_id": ME, "team": "acme", "user": "dima"}

        monkeypatch.setattr(auth_mod, "load_token", token)
        monkeypatch.setattr(auth_mod, "mark_ok", mark_ok)
        monkeypatch.setattr(poller, "SlackClient", _C)
        first, _ = await session.connect()
        second, _ = await session.connect()
        assert first is second and _C.calls == 1
        assert session.account == "acme/dima"
        # Успех записывается один раз, а не на каждый прогон.
        assert marked == [7]

    @pytest.mark.asyncio
    async def test_token_from_dashboard_is_used_over_environment(self, monkeypatch):
        """Подключил через UI — обход обязан пойти новым токеном, а не старым
        из .env, иначе подключение выглядит сделанным и не работает."""
        from ingestor_slack import auth as auth_mod

        monkeypatch.setenv("SLACK_USER_TOKEN", "xoxp-from-env")
        session = poller._Session()
        seen: list[str] = []
        dashboard_token = "xoxp-" + "synthetic" + str(123456)

        async def token():
            return dashboard_token, 3

        async def mark_ok(_row):
            return None

        class _C:
            def __init__(self, token):
                seen.append(token)

            async def whoami(self):
                return {"user_id": ME, "team": "acme", "user": "dima"}

        monkeypatch.setattr(auth_mod, "load_token", token)
        monkeypatch.setattr(auth_mod, "mark_ok", mark_ok)
        monkeypatch.setattr(poller, "SlackClient", _C)
        await session.connect()
        assert seen == [dashboard_token]


# ─── нечитаемые каналы ─────────────────────────────────────────────────────


def test_slack_unreadable_marks_permanent_refusals():
    from vera_shared.ingest_policy import slack_channel_unreadable
    for err in ("conversations.history: channel_not_found",
                "conversations.history: not_in_channel",
                "Channel IS_ARCHIVED"):
        assert slack_channel_unreadable(err), err


def test_slack_unreadable_ignores_transient_refusals():
    from vera_shared.ingest_policy import slack_channel_unreadable
    for err in (None, "", "ratelimited", "conversations.history: fatal_error",
                "Connection reset by peer"):
        assert not slack_channel_unreadable(err), err


def test_unreadable_channel_is_skipped_until_the_probe_window_passes():
    """Slackbot читается никогда: опрос раз в 6 минут давал 240 ERROR в сутки.
    Пробуем раз в UNREADABLE_RETRY_H — вдруг канал вернули."""
    from datetime import datetime, timedelta

    from ingestor_slack.poller import UNREADABLE_RETRY_H, skip_unreadable
    now = datetime(2026, 9, 12, 12, 0)
    err = "conversations.history: channel_not_found"
    assert skip_unreadable(err, now - timedelta(minutes=6), now) is True
    assert skip_unreadable(err, now - timedelta(hours=UNREADABLE_RETRY_H + 1), now) is False
    # здоровый канал не пропускаем никогда
    assert skip_unreadable(None, now - timedelta(minutes=1), now) is False
    # ни разу не опрошенный — пробуем
    assert skip_unreadable(err, None, now) is False


@pytest.mark.asyncio
async def test_poll_once_skips_the_unreadable_channel_and_polls_the_rest():
    """Проводка, а не только предикат: именно этот `continue` стоит между
    воркспейсом и 240 ERROR в сутки, и он не должен тихо потеряться при
    следующем рефакторинге цикла."""
    from datetime import datetime, timedelta
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, patch

    from ingestor_slack import poller

    fresh = datetime(2026, 9, 12, 12, 0)
    rows = [
        SimpleNamespace(conversation_id="D1", name="Slackbot", kind="im",
                        last_error="conversations.history: channel_not_found",
                        last_polled_at=fresh - timedelta(minutes=5)),
        SimpleNamespace(conversation_id="C2", name="general", kind="channel",
                        last_error=None, last_polled_at=fresh),
        SimpleNamespace(conversation_id="C3", name="old", kind="channel",
                        last_error="conversations.history: channel_not_found",
                        last_polled_at=fresh - timedelta(hours=48)),
    ]
    session = SimpleNamespace(
        me_id="U1", account="w/me",
        connect=AsyncMock(return_value=(
            SimpleNamespace(list_conversations=AsyncMock(return_value=[])),
            SimpleNamespace(resolve=AsyncMock(), known={}))),
        auth_row=None, reset=lambda: None)

    polled = AsyncMock(return_value=0)
    with patch.object(poller.store, "upsert_conversations", AsyncMock(return_value=rows)), \
         patch.object(poller, "poll_conversation", polled), \
         patch.object(poller, "utc_naive_now", lambda: fresh), \
         patch.object(poller.asyncio, "sleep", AsyncMock()):
        await poller.poll_once(session)

    names = [c.args[1].name for c in polled.await_args_list]
    assert names == ["general", "old"], "Slackbot должен быть пропущен, «old» — перепробован"


@pytest.mark.asyncio
@pytest.mark.usefixtures("sqlite_db")
async def test_broken_channel_does_not_stop_the_others_and_keeps_its_cursor(monkeypatch):
    """Запись по одному каналу падает: остальные читаются, его курсор на месте."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from ingestor_slack import poller, store
    from sqlalchemy import select
    from vera_shared.db.engine import get_session
    from vera_shared.db.models_sources import SlackConversationRow

    channels = [{"id": f"C{i}", "name": f"ch{i}"} for i in (1, 2, 3)]
    client = SimpleNamespace(
        list_conversations=AsyncMock(return_value=channels),
        history=AsyncMock(side_effect=lambda cid, **_kw: ([_msg(_ts(-60), text=cid)], None)))
    names = SimpleNamespace(resolve=AsyncMock(), known={}, profile=lambda _id: {})
    session = SimpleNamespace(me_id="U1", account="w/me", auth_row=None, reset=lambda: None,
                              connect=AsyncMock(return_value=(client, names)))
    real = store.save_events

    async def save(specs, **kw):
        if "C2" in specs[0]["content_text"]:
            raise RuntimeError("текст сообщения из базы")
        return await real(specs, **kw)

    monkeypatch.setattr(store, "save_events", save)
    monkeypatch.setattr(store, "sync_author_entities", AsyncMock())
    monkeypatch.setattr(poller.asyncio, "sleep", AsyncMock())
    await poller.poll_once(session)

    async with get_session() as s:
        rows = {r.conversation_id: r for r in await s.scalars(select(SlackConversationRow))}
    assert rows["C1"].last_ts and rows["C3"].last_ts
    assert rows["C2"].last_ts is None and rows["C2"].last_error == "RuntimeError"


@pytest.mark.asyncio
async def test_failed_thread_goes_to_the_end_of_the_queue(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from ingestor_slack import poller

    threads = [SimpleNamespace(id=i, thread_ts=f"{i}.0", last_reply_ts=None) for i in (1, 2)]
    monkeypatch.setattr(poller.store, "due_threads", AsyncMock(return_value=threads))
    monkeypatch.setattr(poller.store, "save_events", AsyncMock(side_effect=[RuntimeError, []]))
    cursor = AsyncMock()
    monkeypatch.setattr(poller.store, "save_thread_cursor", cursor)
    monkeypatch.setattr(poller, "_events_from", AsyncMock(return_value=[]))
    client = SimpleNamespace(replies=AsyncMock(return_value=([{"ts": "9.0"}], True)))
    await poller.poll_threads(client, SimpleNamespace(conversation_id="C1", name="x"), "U1", "a", None, None)
    assert [c.args[:2] for c in cursor.await_args_list] == [(1, None), (2, "9.0")]
