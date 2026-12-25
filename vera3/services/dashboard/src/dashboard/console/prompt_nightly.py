"""One durable, resumable review per 03:00 ICT boundary. UTC timestamps are naive."""
from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from vera_shared.timeutil import utc_naive_now

from dashboard.console.studio_team import state
from dashboard.loops import pause

log = logging.getLogger(__name__)
KIND = "prompt_nightly"
DAY = timedelta(days=1)
LEASE = timedelta(minutes=12)


class LostLease(Exception):
    pass


def _today(now: datetime) -> datetime:
    local = now.replace(tzinfo=UTC).astimezone(state.TZ)
    start = local.replace(hour=3, minute=0, second=0, microsecond=0)
    return start.astimezone(UTC).replace(tzinfo=None)


def _window(end: str) -> dict:
    return {"end": end, "due": end, "state": "queued"}


async def _claim() -> dict | None:
    now = utc_naive_now()
    ready = await state.rows(KIND, states=("queued",))
    if ready and all(r["due"] > now.isoformat() for r in ready):
        return None
    async with state.atomic():
        ready = await state.rows(KIND, states=("queued",))
        if not ready:
            end = _today(now).isoformat()
            ready = [await state.put(KIND, end, _window(end))]
        job = min(ready, key=lambda r: r["due"])
        if job["due"] > now.isoformat():
            return None
        # Reserve the next night even if this one ends up waiting for a retry.
        following = (datetime.fromisoformat(job["end"]) + DAY).isoformat()
        if not await state.find(KIND, following):
            await state.put(KIND, following, _window(following))
        return await state.put(KIND, job["end"], {**job, "lease": uuid4().hex, "due": (now + LEASE).isoformat()})


async def _check(job: dict) -> dict:
    stored = await state.require(KIND, job["end"])
    if stored.get("lease") != job["lease"]:
        raise LostLease
    return stored


async def _save(job: dict, proposal: dict | None = None) -> None:
    async with state.atomic():
        await _check(job)
        if proposal:
            from dashboard.console.prompt_proposals import propose

            await propose(**proposal)
        job.update(due=(utc_naive_now() + LEASE).isoformat(), failures=0)
        await state.put(KIND, job["end"], job)


async def _run(job: dict) -> None:
    from dashboard.console.prompt_catalog import list_prompts
    from dashboard.console.prompt_feedback import collect_feedback
    from dashboard.console.prompt_review import draft, select

    end = datetime.fromisoformat(job["end"])
    rows = {r["id"]: r for r in await collect_feedback(end - DAY, end)}
    done = set(job.get("done", []))
    catalog = {p["key"]: p for p in await list_prompts()} if rows else {}
    keys = sorted(catalog)
    targets = job.setdefault("targets", {})
    while not job.get("selected") and (job.get("batch") or rows.keys() - done):
        if not job.get("batch"):
            job.update(batch=[i for i in rows if i not in done][:8], scanned=[])
        batch = {i: rows[i] for i in job["batch"] if i in rows}
        for page in range(0, len(catalog), 100):
            prompts = [catalog[k] for k in keys[page:page + 100] if k not in job["scanned"]]
            if prompts and batch:
                for key, ids in (await select(prompts, batch)).items():
                    targets.setdefault(key, []).extend(ids)
                job["scanned"].extend(p["key"] for p in prompts)
                await _save(job)
        done.update(job.pop("batch"))
        job.update(done=sorted(done), scanned=[])
        await _save(job)
    job["selected"] = True
    # One final proposal per key across all selection pages. Partial drafts are private.
    while targets:
        key = min(targets)  # JSONB does not preserve insertion order across restarts.
        progress = job.setdefault("draft", {})
        more, proposal = await draft(catalog.get(key), targets[key], rows, progress)
        if not more:
            del targets[key]
            del job["draft"]
        await _save(job, proposal)
    async with state.atomic():
        await _check(job)
        await state.put(KIND, job["end"], {"end": job["end"], "state": "done",
                                           "completed": utc_naive_now().isoformat(), "reviewed": len(done)})


async def tick() -> None:
    job = await _claim()
    if job is None:
        return
    try:
        await _run(job)
    except LostLease:
        return
    except Exception as exc:
        # Read the last committed checkpoint, never the failed in-memory step.
        async with state.atomic():
            stored = await _check(job)
            failures = min(stored.get("failures", 0) + 1, 7)
            delay = timedelta(minutes=min(60, 2 ** (failures - 1)))
            stored.update(failures=failures, due=(utc_naive_now() + delay).isoformat(), lease=None)
            await state.put(KIND, job["end"], stored)
        log.warning("Nightly prompt review %s: %s", job["end"], type(exc).__name__)


async def loop() -> None:
    while True:
        try:
            await tick()
        except Exception as exc:
            log.warning("Nightly prompt worker: %s", type(exc).__name__)
        await pause(60)
