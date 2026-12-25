"""Метки сессий: новый расчёт (свои метки, потом проверка только их) отвечает так же,
как старый с тремя полными DISTINCT по комнате, включая предупреждение и reserved."""
from __future__ import annotations

import logging
from collections.abc import Iterable

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.models_room import RoomMessageRow
from vera_shared.room import session_labels
from vera_shared.room.session_labels import _exclusive_labels

ROOM = "main"


async def _old_labels(s: AsyncSession, room: str, agent: str,
                      reserved: Iterable[str] = ()) -> tuple[set[str], int]:
    """Расчёт до ROOM-07 дословно; вторым — число конфликтов из предупреждения (0 — молчит)."""
    claimed = (await s.execute(select(RoomMessageRow.from_session).where(
        RoomMessageRow.room == room, RoomMessageRow.from_agent == agent,
        RoomMessageRow.from_session.is_not(None),
    ).distinct())).scalars().all()
    others = (await s.execute(select(RoomMessageRow.from_session).where(
        RoomMessageRow.room == room, RoomMessageRow.from_agent != agent,
        RoomMessageRow.from_session.is_not(None),
    ).distinct())).scalars().all()
    agents = (await s.execute(select(RoomMessageRow.from_agent).where(
        RoomMessageRow.room == room).distinct())).scalars().all()
    taken = (set(agents) | set(reserved)) - {agent}
    conflicts = set(claimed) & (set(others) | taken)
    return set(claimed) - set(others) - taken, len(conflicts)


# (agent, session[, room]) — сообщения; потом опрашиваемые агенты и reserved.
CASES = {
    "empty_room": ([], ["claude"], ()),
    "no_labels": ([("claude", None), ("codex", None)], ["claude", "codex"], ()),
    "own_labels": ([("claude", "laptop"), ("claude", "laptop"), ("claude", "acer"),
                    ("codex", "server")], ["claude", "codex"], ()),
    "shared_label": ([("claude", "laptop"), ("codex", "laptop"), ("claude", "acer"),
                      ("dot", "laptop")], ["claude", "codex", "dot"], ()),
    "label_is_other_agent": ([("claude", "codex"), ("claude", "acer"), ("codex", None)],
                             ["claude", "codex"], ()),
    "label_is_own_name": ([("claude", "claude"), ("claude", "acer")], ["claude"], ()),
    "own_name_used_by_other": ([("claude", "claude"), ("codex", "claude")],
                               ["claude", "codex"], ()),
    "reserved": ([("claude", "dot"), ("claude", "vera"), ("claude", "laptop")],
                 ["claude"], ("dot", "vera", "watchdog")),
    "reserved_own_name": ([("claude", "claude"), ("claude", "laptop")],
                          ["claude"], ("claude", "codex")),
    "reserved_generator": ([("claude", "dot"), ("claude", "laptop")], ["claude"], "gen"),
    "empty_string_session": ([("claude", ""), ("claude", "laptop"), ("codex", "")],
                             ["claude", "codex"], ()),
    "empty_string_only_mine": ([("claude", ""), ("codex", None)], ["claude", "codex"], ()),
    "mixed_null_and_labels": ([("claude", None), ("claude", "laptop"), ("codex", None),
                               ("codex", "laptop")], ["claude", "codex"], ()),
    "other_room_ignored": ([("claude", "laptop"), ("codex", "laptop", "side"),
                            ("laptop", None, "side")], ["claude"], ()),
    "never_posted_agent": ([("codex", "laptop")], ["claude"], ("claude",)),
    "neighbours_by_order": ([("b", "x"), ("a", "x"), ("c", "y"), ("b", "y"), ("b", "z")],
                            ["a", "b", "c"], ()),
}


async def _fill(s: AsyncSession, messages: list[tuple]) -> None:
    for n, item in enumerate(messages):
        agent, session, room = (*item, ROOM)[:3]
        s.add(RoomMessageRow(room=room, message_id=f"m{n}", from_agent=agent,
                             from_session=session, body="x"))
    await s.flush()


def _reserved(spec):
    return (name for name in ("dot", "vera")) if spec == "gen" else spec


@pytest.mark.asyncio
@pytest.mark.parametrize("case", sorted(CASES))
async def test_new_labels_equal_old(sqlite_db, case, caplog):
    messages, agents, reserved = CASES[case]
    async with sqlite_db() as s:
        await _fill(s, messages)
        for agent in agents:
            want, conflicts = await _old_labels(s, ROOM, agent, _reserved(reserved))
            caplog.clear()
            with caplog.at_level(logging.WARNING, logger=session_labels.__name__):
                got = await _exclusive_labels(s, ROOM, agent, _reserved(reserved))
            assert got == want, (case, agent)
            warned = [r.getMessage() for r in caplog.records]
            if conflicts:
                assert warned == [f"Room session labels conflict in {ROOM} "
                                  f"({conflicts} labels)"], (case, agent)
            else:
                assert warned == [], (case, agent)


@pytest.mark.asyncio
async def test_hundreds_of_labels_take_three_reads(sqlite_db, monkeypatch):
    """У агента 400 меток: ответ прежний, число запросов от числа меток не зависит."""
    calls = []
    messages = [("claude", f"s{i}") for i in range(400)]
    messages += [("codex", "s4"), ("codex", "s399"), ("s7", None)]
    async with sqlite_db() as s:
        await _fill(s, messages)
        want, _ = await _old_labels(s, ROOM, "claude", ("s2",))
        real = s.execute

        async def counted(*args, **kwargs):
            calls.append(args[0])
            return await real(*args, **kwargs)

        monkeypatch.setattr(s, "execute", counted)
        assert await _exclusive_labels(s, ROOM, "claude", ("s2",)) == want
    assert want == {f"s{i}" for i in range(400)} - {"s2", "s4", "s7", "s399"}
    assert len(calls) == 3


@pytest.mark.asyncio
async def test_no_own_labels_reads_once(sqlite_db, monkeypatch):
    """Без своих меток — один запрос, комната дальше не читается."""
    calls = []
    async with sqlite_db() as s:
        await _fill(s, [("codex", "laptop"), ("dot", None)])
        real = s.execute

        async def counted(*args, **kwargs):
            calls.append(args[0])
            return await real(*args, **kwargs)

        monkeypatch.setattr(s, "execute", counted)
        assert await _exclusive_labels(s, ROOM, "claude", ("dot",)) == set()
    assert len(calls) == 1
