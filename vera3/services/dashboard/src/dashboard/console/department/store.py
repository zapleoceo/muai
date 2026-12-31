"""Department rows (migration 127) as the dicts the engine works with. Joins the open `st.atomic()`."""
from __future__ import annotations

from collections import defaultdict
from datetime import UTC, datetime
from typing import Any

from fastapi import HTTPException
from sqlalchemy import func, null, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.models_department import (
    DepartmentCallRow,
    DepartmentCursorRow,
    DepartmentMemoryRow,
    DepartmentPrefetchRow,
    DepartmentRunRow,
    DepartmentStepRow,
)

from dashboard.console.studio_team import state as st

Row = dict[str, Any]
Run, Step, Call = DepartmentRunRow, DepartmentStepRow, DepartmentCallRow
RANK = 2  # the usual urgency of a Room card
_PLAIN = ("id", "source", "kind", "external_id", "agent", "duty", "state", "priority", "rank", "digest",
          "data", "actions")
_RESULT = ("answer", "error")
_TIMES = {"created": "created_at", "at": "updated_at", "started_at": "started_at"}
_OWN_ROWS = ("trace", "jobs")
_CURSOR = ("last", "high", "after", "wait")


def _iso(value: datetime) -> str:
    return value.replace(tzinfo=UTC).isoformat()


def _naive(value: str) -> datetime:
    return datetime.fromisoformat(value).astimezone(UTC).replace(tzinfo=None)


async def _write(s: AsyncSession, table: Any, values: Row) -> None:
    # An explicit SQL NULL: a JSON column would store the word null.
    values = {k: null() if v is None else v for k, v in values.items()}
    insert = pg_insert if s.get_bind().dialect.name == "postgresql" else sqlite_insert
    statement = insert(table).values(**values)
    keys = [c.name for c in table.__table__.primary_key]
    await s.execute(statement.on_conflict_do_update(
        index_elements=keys, set_={k: statement.excluded[k] for k in values if k not in keys}))


async def _assemble(s: AsyncSession, runs: list[DepartmentRunRow]) -> list[Row]:
    ids = [run.id for run in runs]
    trace: dict[str, list[Row]] = defaultdict(list)
    jobs: dict[str, list[int]] = defaultdict(list)
    for step in (await s.execute(select(Step.run_id, Step.at, Step.stage, Step.message)
                                 .where(Step.run_id.in_(ids)).order_by(Step.run_id, Step.n))):
        trace[step.run_id].append({"at": _iso(step.at), "stage": step.stage, "message": step.message})
    for call in (await s.execute(select(Call.run_id, Call.job_id)
                                 .where(Call.run_id.in_(ids), Call.job_id.is_not(None))
                                 .order_by(Call.run_id, Call.n))):
        jobs[call.run_id].append(call.job_id)
    return [{**run.details, **{k: getattr(run, k) for k in _PLAIN},
             **{k: v for k in _RESULT if (v := getattr(run, k)) is not None},
             **{k: _iso(v) for k, column in _TIMES.items() if (v := getattr(run, column)) is not None},
             "trace": trace[run.id], "jobs": jobs[run.id]} for run in runs]


async def find(key: str) -> Row | None:
    async with st._use() as s:
        query = select(Run).where(Run.id == key).execution_options(populate_existing=True)
        run = (await s.execute(query)).scalar_one_or_none()
        return (await _assemble(s, [run]))[0] if run else None


async def require(key: str) -> Row:
    if row := await find(key):
        return row
    raise HTTPException(404, "Запись не найдена")


async def rows(limit: int | None = None, *, states: tuple[str, ...] = ()) -> list[Row]:
    """The latest events first."""
    query = select(Run).order_by(Run.updated_at.desc(), Run.id.desc()).limit(limit)
    if states:
        query = query.where(Run.state.in_(states))
    async with st._use() as s:
        return await _assemble(s, list((await s.execute(query.execution_options(populate_existing=True))).scalars()))


async def starts(limit: int) -> list[Row]:
    """When and how the latest events went, without their texts and journals."""
    query = select(Run.duty, Run.source, Run.kind, Run.state, Run.created_at, Run.started_at,
                   Run.data["payload"]["duty"].as_string().label("tested")
                   ).order_by(Run.updated_at.desc(), Run.id.desc()).limit(limit)
    async with st._use() as s:
        return [{"duty": r.duty, "source": r.source, "kind": r.kind, "state": r.state,
                 "data": {"payload": {"duty": r.tested}}, "at": _iso(r.started_at or r.created_at)} for r in await s.execute(query)]


async def current(row: Row) -> Row | None:
    """The stored event while it is still the one the caller has read. Call inside `st.atomic()`."""
    other = await require(row["id"])
    same = (other["state"], other["jobs"], len(other["trace"])) == (row["state"], row["jobs"], len(row["trace"]))
    return other if same else None


async def save(row: Row) -> Row:
    """The event and its new journal lines. Broker jobs belong to `save_call`."""
    values: Row = {k: row[k] for k in _PLAIN if k != "rank"}
    values["rank"] = row.get("rank", RANK)
    values |= {k: row.get(k) for k in _RESULT}
    values |= {column: _naive(row[k]) if row.get(k) else None for k, column in _TIMES.items()}
    known = {*_PLAIN, *_RESULT, *_TIMES, *_OWN_ROWS}
    values["details"] = {k: v for k, v in row.items() if k not in known}
    async with st.atomic(), st._use() as s:
        await _write(s, Run, values)
        written = await s.scalar(select(func.count()).select_from(Step).where(Step.run_id == row["id"]))
        for n, step in enumerate(row["trace"][written:], written):
            s.add(Step(run_id=row["id"], n=n, at=_naive(step["at"]), stage=step["stage"], message=step["message"]))
        await s.flush()
    return row


async def last_call(run_id: str) -> Row | None:
    async with st._use() as s:
        call = (await s.execute(select(Call).where(Call.run_id == run_id).order_by(Call.n.desc()).limit(1)
                                .execution_options(populate_existing=True))).scalar_one_or_none()
        return {c.name: getattr(call, c.name) for c in Call.__table__.columns} if call else None


async def last_answer(run_id: str) -> str | None:
    """The text of the last turn the model has finished. A turn that failed at the Broker does not hide it."""
    async with st._use() as s:
        reply = await s.scalar(select(Call.reply).where(Call.run_id == run_id, Call.state == "done")
                               .order_by(Call.n.desc()).limit(1))
    return (reply or {}).get("text")


async def save_call(call: Row) -> Row:
    async with st._use() as s:
        await _write(s, Call, call)
    return call


async def erase_texts(run_id: str) -> None:
    """Forget what was sent and answered. The job number, the model and the spend of every turn stay."""
    async with st._use() as s:
        await s.execute(update(Call).where(Call.run_id == run_id).values(request=null(), reply=null()))


async def memory(key: str) -> str | None:
    async with st._use() as s:
        return await s.scalar(select(DepartmentMemoryRow.answer).where(DepartmentMemoryRow.id == key))


async def remember(key: str, answer: str) -> None:
    async with st._use() as s:
        await _write(s, DepartmentMemoryRow, {"id": key, "answer": answer, "updated_at": _naive(st.clock())})


async def prefetched(key: str) -> tuple[str, str] | None:
    """Digest of the last answered data and the event that answered it."""
    table = DepartmentPrefetchRow
    async with st._use() as s:
        found = (await s.execute(select(table.digest, table.run_id).where(table.id == key))).one_or_none()
        return (found.digest, found.run_id) if found else None


async def save_prefetched(key: str, digest: str, run_id: str) -> None:
    async with st._use() as s:
        await _write(s, DepartmentPrefetchRow, {"id": key, "digest": digest, "run_id": run_id,
                                                "updated_at": _naive(st.clock())})


async def cursors() -> dict[str, Row]:
    async with st._use() as s:
        found = (await s.execute(select(DepartmentCursorRow).execution_options(populate_existing=True))).scalars()
        return {c.id: {k: v for k in _CURSOR if (v := getattr(c, k)) is not None} for c in found}


async def save_cursor(key: str, cursor: Row) -> None:
    async with st._use() as s:
        await _write(s, DepartmentCursorRow, {"id": key, **{k: cursor.get(k) for k in _CURSOR}})
