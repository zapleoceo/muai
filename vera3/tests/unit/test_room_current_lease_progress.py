"""Current acceptance starts a silence window without discarding history or batch state."""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.room.attention import IN_PROGRESS, STALE_PROGRESS, attention
from vera_shared.room.task_attention import attention_map
from vera_shared.room.work_start import BATCH

NOW = datetime(2026, 12, 30, 8)
H = timedelta(hours=1)


@pytest.mark.parametrize("checkpoint", [None, NOW - H, NOW, NOW + H])
def test_acceptance_preserves_result_and_supersedes_old_checkpoint(
    checkpoint: datetime | None,
) -> None:
    previous = NOW - timedelta(days=6)
    row = SimpleNamespace(
        status="in_progress",
        lease_holder="codex",
        lease_until=NOW + 5 * H,
        last_progress_at=previous,
        last_progress_text="previous result",
        next_checkpoint_at=checkpoint,
        waiting_until=None,
        updated_at=NOW,
    )
    fresh = attention(row, NOW + timedelta(seconds=28), claimed_at=NOW)
    assert (fresh.state, fresh.since) == (IN_PROGRESS, NOW)
    assert (fresh.last_result_at, fresh.last_result_text) == (
        previous,
        "previous result",
    )
    deadline = checkpoint if checkpoint and checkpoint > NOW else NOW + 2 * H
    assert (
        attention(row, deadline - timedelta(seconds=1), claimed_at=NOW).state
        == IN_PROGRESS
    )
    overdue = attention(row, deadline, claimed_at=NOW)
    assert (overdue.state, overdue.since) == (STALE_PROGRESS, deadline)
    row.last_progress_at = NOW + 2 * H
    updated = attention(row, NOW + 3 * H, claimed_at=NOW)
    assert (updated.state, updated.since) == (IN_PROGRESS, NOW + 2 * H)


@pytest.mark.asyncio
@pytest.mark.parametrize("batched", [False, True])
async def test_handoff_resets_silence_but_rebind_and_renewal_do_not(
    sqlite_db: Any, batched: bool,
) -> None:
    key = ("main", "fresh")
    async with get_session() as db:
        row = RoomTaskRow(
            room=key[0],
            task_id=key[1],
            created_by="dot",
            status="in_progress",
            lease_holder="codex",
            lease_until=NOW + 8 * H,
            last_progress_at=NOW - timedelta(days=6),
            last_progress_text="previous result",
        )
        db.add(row)
        db.add(
            RoomTaskEventRow(
                room=key[0],
                task_id=key[1],
                kind="claimed",
                agent="codex",
                at=NOW,
                data={BATCH: "batch-1"} if batched else {},
            )
        )
        await db.flush()
        fresh = (await attention_map(db, [row], NOW + timedelta(seconds=28)))[key]
        assert (fresh.state, fresh.since, fresh.batched) == (IN_PROGRESS, NOW, batched)
        for kind, mode in (
            ("heartbeat", "heartbeat"),
            ("rebind", "rebind"),
            ("rebind", "renewed"),
        ):
            db.add(
                RoomTaskEventRow(
                    room=key[0],
                    task_id=key[1],
                    kind=kind,
                    agent="codex",
                    at=NOW + 2 * H,
                    data={"mode": mode},
                )
            )
        await db.flush()
        overdue = (await attention_map(db, [row], NOW + 3 * H))[key]
        assert (overdue.state, overdue.label_ru) == (
            STALE_PROGRESS,
            "нет обновления 3 ч",
        )
        db.add(
            RoomTaskEventRow(
                room=key[0],
                task_id=key[1],
                kind="handoff_accept",
                agent="claude",
                at=NOW + 3 * H,
            )
        )
        row.lease_holder = "claude"
        await db.flush()
        accepted = (
            await attention_map(db, [row], NOW + 3 * H + timedelta(seconds=28))
        )[key]
        assert (accepted.state, accepted.since, accepted.batched) == (
            IN_PROGRESS,
            NOW + 3 * H,
            batched,
        )
        assert (accepted.last_result_at, accepted.last_result_text) == (
            row.last_progress_at,
            "previous result",
        )
