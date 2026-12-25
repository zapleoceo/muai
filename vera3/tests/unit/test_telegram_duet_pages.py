"""Synthetic live iterators. Count yielded elements independently of output rows."""
from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from ingestor_telegram import duet_dialogs, duet_pages
from ingestor_telegram.duet_pages import DialogPages
from telethon import functions, types
from vera_shared.db.duet_grants import DuetGrant
from vera_shared.db.duet_usage import Denied

pytestmark = pytest.mark.asyncio
GRANT = DuetGrant("test", ("telegram:search",), datetime(2030, 1, 1, tzinfo=UTC), "family")
MESSAGES = [(1, 7), (9, 1), (1, 7), (9, 2), (9, 3), (9, 4), (2, 7), (1, 8), (1, 7), (2, 9)]


class _Client:
    def __init__(self, ids=(1, 2), messages=MESSAGES):
        self.ids = ids
        self.messages = messages
        self.removed = set()
        self.dialog_reads = self.message_reads = self.starts = 0

    async def iter_dialogs(self):
        self.starts += 1
        for i in self.ids:
            self.dialog_reads += 1
            yield SimpleNamespace(id=i, input_entity=types.InputPeerUser(i, 0),
                                  name="Rare" if i in {1, 950, 999} else "ordinary")

    async def iter_messages(self, peer, *, search, limit):
        assert search == "probe" and limit is None
        for chat, mid in self.messages:
            self.message_reads += 1
            yield SimpleNamespace(chat_id=chat, id=mid, sender_id=1, raw_text="sample",
                                  out=False, media=None, date=GRANT.expires)

    async def __call__(self, request):
        assert isinstance(request, functions.messages.GetPeerDialogsRequest)
        ids = {p.peer.user_id for p in request.peers}
        assert ids <= set(self.ids)
        return SimpleNamespace(chats=[], dialogs=[
            SimpleNamespace(peer=types.PeerUser(i), top_message=1) for i in ids - self.removed])


@pytest.mark.parametrize("steps", range(1, 12))
async def test_global_two_phase_scan(monkeypatch, steps):
    monkeypatch.setattr(duet_pages, "_STEPS", steps)
    client = _Client()
    pages = DialogPages(client)
    rows, reads, sizes = [], [], []
    cursor = None
    for _ in range(20):
        before = client.dialog_reads + client.message_reads
        result = await duet_dialogs.search(pages, 1, GRANT, "probe", None, 2, cursor)
        reads.append(client.dialog_reads + client.message_reads - before)
        sizes.append(len(result["messages"]))
        rows.extend((m["chat_id"], m["id"]) for m in result["messages"])
        cursor = result["next_cursor"]
        assert reads[-1] <= steps and result["partial"] == bool(cursor)
        if not cursor:
            break
    assert result["status"] == "exhausted" and not result["snapshot"]
    assert rows == [(1, 7), (2, 7), (1, 8), (2, 9)]
    assert client.starts == 1 and sum(reads) == 12
    if steps == 3:
        assert reads == [2, 3, 3, 2, 2] and sizes == [0, 1, 0, 2, 1]


async def test_sparse_chats_and_legacy_after(caplog):
    client = _Client(range(1, 1001))
    pages = DialogPages(client)
    cursor = None
    ids = []
    caplog.set_level("INFO", logger=duet_pages.__name__)
    for n in range(6):
        result = await duet_dialogs.dialogs(pages, 1, GRANT, 2, None, "rAre", cursor)
        ids.extend(d["chat_id"] for d in result["dialogs"])
        cursor = result["next_cursor"]
        assert client.dialog_reads == min(1000, (n + 1) * 200)
        if n == 1:
            assert result["dialogs"] == [] and cursor and result["partial"]
    assert not cursor and ids == [1, 950, 999] and client.starts == 1
    assert "dialogs=200 messages=0" in caplog.text
    assert "rAre" not in caplog.text and "Rare" not in caplog.text
    missing = await duet_dialogs.dialogs(DialogPages(_Client()), 1, GRANT, 2, 99, None, None)
    assert missing["status"] == "restart" and not missing["dialogs"]


async def test_late_dialog_and_many_foreign_messages():
    client = _Client(range(1, 1001), [(1001, 1)] * 300 + [(1, 3), (999, 3)])
    pages = DialogPages(client)
    cursor = None
    for _ in range(7):
        result = await duet_dialogs.search(pages, 1, GRANT, "probe", 999, 2, cursor)
        cursor = result["next_cursor"]
    assert [(m["chat_id"], m["id"]) for m in result["messages"]] == [(999, 3)]
    assert client.starts == 1 and (client.dialog_reads, client.message_reads) == (999, 302)


async def test_binding_replay_eviction_and_expiry(monkeypatch):
    monkeypatch.setattr(duet_pages, "_MAX_SCANS", 1)
    pages = DialogPages(_Client())

    async def search(cursor=None, owner=1, grant=GRANT, query="probe", chat=None):
        return await duet_dialogs.search(pages, owner, grant, query, chat, 1, cursor)

    for change in ({"owner": 2}, {"grant": replace(GRANT, family_id="new")},
                   {"grant": replace(GRANT, client_id="other")}, {"query": "other"}, {"chat": 1}):
        cursor = (await search())["next_cursor"]
        result = await search(cursor, **change)
        assert result["status"] == "restart" and not result["messages"]
    cursor = (await search())["next_cursor"]
    first, second = await asyncio.gather(search(cursor), search(cursor))
    assert {first["status"], second["status"]} == {"partial", "restart"}
    old = (await search())["next_cursor"]
    cursor = (await search())["next_cursor"]
    assert (await search(old))["status"] == "restart"
    with pytest.raises(Denied, match="invalid_arguments"):
        await duet_dialogs.dialogs(pages, 1, GRANT, 1, 1, "probe", cursor)
    assert (await duet_dialogs.dialogs(pages, 1, GRANT, 1, None, "probe", cursor))["status"] == "restart"
    monkeypatch.setattr(duet_pages, "_TTL", 0.02)
    cursor = (await search())["next_cursor"]
    await asyncio.sleep(0.04)
    assert not pages._saved and (await search(cursor))["status"] == "restart"


async def test_stale_access_reordered_source_and_limits_fail_closed(monkeypatch):
    client = _Client()
    pages = DialogPages(client)
    cursor = (await duet_dialogs.search(pages, 1, GRANT, "probe", None, 1, None))["next_cursor"]
    client.removed.add(2)
    result = await duet_dialogs.search(pages, 1, GRANT, "probe", None, 1, cursor)
    assert result["status"] == "restart" and not result["messages"]
    client.ids = [1, 2, 1]
    result = await duet_dialogs.dialogs(pages, 1, GRANT, 4, None, "Rare", None)
    assert result["status"] == "restart" and not result["dialogs"]
    monkeypatch.setattr(duet_pages, "_MAX_KEYS", 1)
    assert (await duet_dialogs.search(pages, 1, GRANT, "probe", None, 1, None))["status"] == "restart"


async def test_stalled_source_restarts_without_reusing_cursor(monkeypatch):
    async def stalled():
        yield SimpleNamespace(id=1, input_entity=types.InputPeerUser(1, 0), name="Rare")
        await asyncio.sleep(5)

    client = _Client()
    client.iter_dialogs = stalled
    monkeypatch.setattr(duet_pages, "_HARD_SECONDS", 0.02)
    pages = DialogPages(client)
    result = await duet_dialogs.dialogs(pages, 1, GRANT, 2, None, "Rare", None)
    assert result["status"] == "restart" and not result["dialogs"] and not pages._saved


async def test_a_channel_the_owner_left_is_not_a_dialog():
    async def client(request):
        return SimpleNamespace(
            chats=[types.Channel(5, "left", types.ChatPhotoEmpty(), None, left=True),
                   types.ChannelForbidden(6, 0, "closed"),
                   types.Channel(7, "current", types.ChatPhotoEmpty(), None),
                   types.ChatForbidden(8, "removed, still listed")],
            dialogs=[SimpleNamespace(peer=p, top_message=1) for p in (
                types.PeerChannel(5), types.PeerChannel(6), types.PeerChannel(7), types.PeerChat(8))])

    assert await duet_pages.current_dialogs(client, []) == {-1000000000007, -8}
