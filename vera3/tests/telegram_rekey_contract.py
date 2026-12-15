"""Run the same expectations on SQLite and PostgreSQL."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import select
from vera_shared.chat_activity import forget, own_message_count
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.db.telegram_rekey import normalize
from vera_shared.telegram_peer import chat_filter


def sample(raw, msg, kind, *, key=None, account="userbot"):
    return EventRow(
        source="telegram",
        source_event_id=key or f"tg:{raw}:{msg}",
        account=account,
        content_text="keep this",
        occurred_at=datetime(2026, 9, 3),
        metadata_={
            "chat_id": raw,
            "msg_id": msg,
            "chat_type": kind,
            "extra": {"untouched": True},
            "direction": "sent",
        },
    )


async def read_rows():
    async with get_session() as s:
        data = (await s.scalars(select(EventRow).order_by(EventRow.id))).all()
        return [(r.id, r.source_event_id, r.metadata_, r.content_text) for r in data]


async def check_rekey_dry_run_paging_and_replay():
    async with get_session() as s:
        s.add_all(
            [
                sample(18, 1, "chat"),
                sample(18, 2, "channel"),
                sample(18, 3, "user"),
                sample(-18, 4, ""),
                sample(18, 5, "other"),
                sample(18, 6, "chat", key="bad"),
                sample(18, 7, "chat", account="bot"),
            ]
        )
    before = await read_rows()
    trial = await normalize(batch=2)
    assert trial == {
        "would_update": 2,
        "private": 1,
        "marked": 1,
        "unknown": 1,
        "inconsistent": 1,
    }
    assert await read_rows() == before
    assert (await normalize(batch=1, write=True))["updated"] == 2
    after = await read_rows()
    for n, new_id in enumerate([-18, -1000000000018]):
        eid, _, meta, name = before[n]
        assert after[n] == (
            eid,
            f"tg:{new_id}:{n + 1}",
            {**meta, "chat_id": new_id},
            name,
        )
    assert after[2:] == before[2:]
    assert (await normalize(write=True))["updated"] == 0
    assert await read_rows() == after


async def check_existing_backfill_never_overwritten():
    async with get_session() as s:
        s.add_all([sample(19, 3, "channel"), sample(-1000000000019, 3, "channel")])
    before = await read_rows()
    assert (await normalize(write=True))["conflict"] == 1
    assert await read_rows() == before
    forget()
    assert await own_message_count(-1000000000019) == 1
    forget()


async def check_equal_raw_ids_do_not_mix_before_or_after():
    from sqlalchemy import text

    async with get_session() as s:
        s.add_all(
            [
                sample(21, 1, "user"),
                sample(21, 2, "chat"),
                sample(21, 3, "channel"),
                sample(-21, 4, ""),
                sample(-1000000000021, 5, ""),
                sample(21, 6, "other"),
                sample(21, 7, None),
            ]
        )
    for run in range(2):
        if run:
            await normalize(write=True, batch=2)
        forget()
        for cid, expected in [(21, [1]), (-21, [2, 4]), (-1000000000021, [3, 5])]:
            assert await own_message_count(cid) == len(expected)
            sql, binds = chat_filter(cid)
            async with get_session() as s:
                ids = (
                    await s.scalars(
                        text("SELECT metadata->>'msg_id' FROM events WHERE " + sql),
                        binds,
                    )
                ).all()
            assert sorted(map(int, ids)) == expected
    forget()


async def check_mixed_media_counts_only_the_correct_room():
    from vera_shared import media_backlog

    photo = sample(32, 3, "channel")
    photo.metadata_.update(media_kind="photo", direction="received", chat_kind="group")
    async with get_session() as s:
        s.add_all([sample(32, 1, "user"), photo, sample(-1000000000032, 2, "channel")])
    forget()
    media_backlog.forget()
    assert await media_backlog.unrecognized_left(2) == 0
    media_backlog.forget()
    assert await media_backlog.unrecognized_left(1) == 1
    media_backlog.forget()
    forget()


async def check_reports_keep_types_and_count_conflicting_backfill_once():
    from brain_search.reports import _project_peer, build_monthly_report

    async with get_session() as s:
        s.add_all(
            [
                sample(56, 1, "channel"),
                sample(-1000000000056, 1, "channel"),
                sample(56, 2, "user"),
                sample(-1000000000056, 3, "channel"),
            ]
        )
    assert await _project_peer("56") == "-1000000000056"
    assert await _project_peer("1000000000056") == "-1000000000056"
    assert (await build_monthly_report("-1000000000056", "group", None))[
        "total_messages"
    ] == 2
    async with get_session() as s:
        s.add(sample(56, 4, "chat"))
    assert await _project_peer("56") is None
    assert await _project_peer("-56") == "-56"
    assert (await build_monthly_report("-56", "group", None))["total_messages"] == 1
