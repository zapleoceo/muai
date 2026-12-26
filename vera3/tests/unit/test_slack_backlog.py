"""Slack: длинный бэклог дочитывается по частям, живые треды проверяются чаще давних."""
from __future__ import annotations

from datetime import timedelta

import pytest
from ingestor_slack import poller, store
from ingestor_slack.client import SlackClient
from sqlalchemy import select
from test_slack_poller import _conversation, _cursor, _FakeClient, _msg, _run, _ts
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.db.models_sources import SlackConversationRow, SlackThreadRow
from vera_shared.timeutil import utc_naive_now

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("sqlite_db")]
PAGE = 2


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    monkeypatch.setattr(poller, "_deep_at", {})


class _Paged(_FakeClient):
    """Страницы от новых к старым, как у Slack. `fail_at` — номер запроса, который обрывается."""

    def __init__(self, messages, fail_at=None, replies=None):
        super().__init__(replies=replies)
        self.messages, self.fail_at = messages, fail_at

    async def history(self, channel, *, oldest, latest=None, cursor=None):
        self.history_calls.append({"oldest": oldest, "latest": latest})
        if len(self.history_calls) == self.fail_at:
            raise ConnectionError("обрыв")
        found = sorted((m for m in self.messages if m["ts"] > oldest and (not latest or m["ts"] < latest)),
                       key=lambda m: m["ts"], reverse=True)
        start = int(cursor or 0)
        following = start + PAGE
        return found[start:following], str(following) if following < len(found) else None


async def _row(cid):
    async with get_session() as s:
        return await s.get(SlackConversationRow, cid)


async def _stored():
    async with get_session() as s:
        return sorted(await s.scalars(select(EventRow.source_event_id).where(EventRow.source == "slack")))


def _backlog(pages):
    return [_msg(_ts(-5000 + n)) for n in range(pages * PAGE)]


@pytest.mark.parametrize("first_run", [False, True])
async def test_backlog_of_25_pages_survives_a_break_in_the_middle(monkeypatch, first_run):
    monkeypatch.setattr(poller, "MAX_PAGES", 10)
    await _conversation(cid="B1", cursor=None if first_run else _ts(-7200))
    messages = _backlog(25)
    broken = _Paged(messages, fail_at=6)
    assert await _run(broken, await _row("B1")) == 5 * PAGE
    assert await _cursor("B1") == messages[-1]["ts"]
    assert (await _row("B1")).last_error
    messages.append(_msg(_ts(-20)))                              # новое пришло, пока старое не дочитано
    saved, requests = 0, len(broken.history_calls)
    for _ in range(3):
        client = _Paged(messages)
        saved += await _run(client, await _row("B1"))
        requests += len(client.history_calls)
        assert len(client.history_calls) <= 10
    assert saved == 20 * PAGE + 1                                # ничего не вставлено второй раз
    assert await _stored() == sorted(f"B1:{m['ts']}" for m in messages)
    assert await store.load_gaps("B1") == []
    assert await _cursor("B1") == messages[-1]["ts"] and requests <= 40


async def test_second_burst_keeps_both_gaps(monkeypatch):
    monkeypatch.setattr(poller, "MAX_PAGES", 3)
    await _conversation(cid="B2", cursor=_ts(-7200))
    messages = _backlog(8)
    await _run(_Paged(messages), await _row("B2"))
    messages += [_msg(_ts(-1000 + n)) for n in range(5 * PAGE)]
    await _run(_Paged(messages), await _row("B2"))
    assert len(await store.load_gaps("B2")) == 2
    for _ in range(4):
        await _run(_Paged(messages), await _row("B2"))
    assert await _stored() == sorted(f"B2:{m['ts']}" for m in messages)
    assert await store.load_gaps("B2") == []


async def _threads(cid, live, quiet):
    now = utc_naive_now()
    async with get_session() as s:
        for n in range(live + quiet):
            old = n >= live
            s.add(SlackThreadRow(
                conversation_id=cid, thread_ts=_ts(-(10 + n) * 86400), last_reply_ts=_ts(-(9 + n) * 86400),
                last_activity_at=now - (timedelta(days=9) if old else timedelta(hours=3)),
                # Давние ждут дольше живых: по одному возрасту проверки они шли бы первыми.
                last_polled_at=now - timedelta(minutes=60 if old else 5)))


async def test_reply_in_a_live_thread_arrives_within_two_polls():
    await _conversation(cid="L1", cursor=_ts(-60))
    await _threads("L1", live=30, quiet=170)
    root = _ts(-39 * 86400)                                      # последний из живых
    reply = {("L1", root): ([_msg(root), _msg(_ts(-10), "ответ", user="UANN")], True)}
    clients = [_Paged([], replies=reply) for _ in range(2)]
    assert sum([await _run(c, await _row("L1")) for c in clients]) == 1


async def test_hour_of_polls_costs_no_more_and_old_threads_are_still_read():
    await _conversation(cid="H1", cursor=_ts(-60))
    await _threads("H1", live=30, quiet=60)
    client = _Paged([])
    for _ in range(12):                                          # час при SLACK_POLL_S=300
        await _run(client, await _row("H1"))
    # До правки тот же час: 12 запросов истории и 240 веток.
    assert (len(client.history_calls), len(client.reply_calls)) == (12, 240)
    assert len({call["ts"] for call in client.reply_calls}) == 90


async def test_history_request_carries_both_bounds_and_the_page(monkeypatch):
    client, seen = SlackClient("xoxp-test"), []

    async def call(method, **params):
        seen.append((method, params))
        return {"ok": True, "messages": [{"ts": "1.0"}], "response_metadata": {"next_cursor": "n2"}}

    monkeypatch.setattr(client, "_call", call)
    assert await client.history("C1", oldest="0.5", latest="2.0", cursor="n1") == ([{"ts": "1.0"}], "n2")
    assert seen == [("conversations.history", {"channel": "C1", "oldest": "0.5", "latest": "2.0", "cursor": "n1",
                                               "inclusive": "false", "limit": 1000})]
