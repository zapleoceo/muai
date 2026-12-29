"""Per-card package receipts, checked while the caller holds the Room card lock."""
from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.room import qa, qa_inventory, qa_probe
from vera_shared.room.messages import add_message
from vera_shared.room.qa_membership import Source
from vera_shared.room.task_errors import TaskBusy
from vera_shared.timeutil import utc_naive_now

DEFER = "Проверка состава пакета отложена. Нужны исходный PR карточки, его точный SHA и полные деревья GitHub."


def active(row: Task, fence: int | None) -> None:
    now = utc_naive_now()
    if (row.fencing_token != fence or not row.lease_holder or not row.lease_until or row.lease_until <= now
            or row.waiting_decision_owner or row.waiting_until and row.waiting_until > now):
        raise TaskBusy("Проверка пакета ждёт действующей аренды без паузы или ожидания")


async def anchor(db: AsyncSession, row: Task, repo: str, pr: int, batch: bool,
                 declared: Source | None = None) -> tuple[Source | None, dict]:
    """Refs and free text never authorize membership. Keep the original source across package changes."""
    if repo != "muai" or row.room != "main":
        return None, {}
    previous = await db.scalar(select(Event).where(
        Event.room == row.room, Event.task_id == row.task_id, Event.kind == "qa_submitted",
    ).order_by(Event.id.desc()).limit(1))
    source, stamp = _submitted(row, previous, repo) if previous else (None, {})
    if not batch and not declared and (not source or source.pr == pr):
        return None, {}
    # Only a later typed CI receipt can contradict a submission. A wait on the
    # package itself says nothing about which source belongs to this card.
    hand_in = await db.scalar(select(Event).where(
        Event.room == row.room, Event.task_id == row.task_id, Event.kind == "waiting",
        Event.id > (previous.id if previous else 0),
        Event.data["ci"]["repo"].as_string() == repo,
        Event.data["ci"]["pr"].as_integer() != pr,
    ).order_by(Event.id.desc()).limit(1))
    if hand_in:
        ci = hand_in.data["ci"]
        pinned = Source(row.task_id, ci["pr"], ci["head_sha"])
        if type(pinned.pr) is not int or pinned.pr <= 0 or not qa.SHA.fullmatch(pinned.sha):
            raise TaskBusy(DEFER)
        if source and pinned != source and declared != pinned:
            raise TaskBusy("Исходный PR изменился. Явно привяжите новый source_pr и source_sha.")
        if pinned != source:
            return pinned, {}
    return (source, stamp) if source and source.pr != pr else (None, {})


def _submitted(row: Task, previous: Event, repo: str) -> tuple[Source, dict]:
    data = previous.data or {}
    if data.get("project") != row.project or data.get("repo") != repo:
        raise TaskBusy(DEFER)
    stamp = data.get("package", {})
    if stamp:
        item = stamp["source"]
        source = Source(item["task_id"], item["pr"], item["sha"])
        if source.task_id != row.task_id or stamp["repo"] != repo or stamp["pr"] != data["pr"]:
            raise TaskBusy(DEFER)
    else:
        source = Source(row.task_id, data["pr"], data["sha"])
    return source, stamp


async def inspect(db: AsyncSession, row: Task, data: dict, *, batch: bool = False,
                  declared: Source | None = None, delivered: str | None = None,
                  unheld: bool = False) -> qa_inventory.Snapshot | None:
    """None denotes the ordinary single PR path. Unknown evidence never falls back to that path."""
    repo, pr = data["repo"], data["pr"]
    try:
        source, previous = await anchor(db, row, repo, pr, batch, declared)
    except (KeyError, TypeError, AttributeError) as exc:
        raise TaskBusy(DEFER) from exc
    if not source and not declared and not batch and "package" not in data:
        if qa_probe.pending():
            raise TaskBusy(DEFER)
        return None
    source = source or declared
    if (repo != "muai" or qa.system_repo(row.project) != repo or row.room != "main"
            or not source or source.task_id != row.task_id or declared and declared != source
            or type(source.pr) is not int or source.pr < 1 or source.pr == pr
            or not isinstance(source.sha, str) or not qa.SHA.fullmatch(source.sha)):
        raise TaskBusy(DEFER)
    fence = row.fencing_token
    if not unheld:
        active(row, fence)
    stamp = data.get("package") or previous
    if not isinstance(stamp, dict):
        raise TaskBusy(DEFER)
    proof = await qa_probe.read(db, row, repo, pr, source, stamp.get("fork"), delivered)
    if not unheld:
        active(row, fence)
    if (not proof or proof.repo != repo or proof.pr != pr or proof.source != source
            or proof.decision(source) not in ("review", "stale")
            or stamp and stamp.get("source") != proof.record()["source"]
            or stamp and stamp.get("head") == proof.head and stamp.get("tree") != proof.tree):
        raise TaskBusy(DEFER)
    return proof


def reason(proof: qa_inventory.Snapshot) -> str:
    return (f"Сдача пакета #{proof.pr} устарела. Сверьте исходный PR #{proof.source.pr} "
            f"({proof.source.sha}) и сдайте его отдельно или укажите обоснованное ожидание. "
            "Заключения по качеству кода нет.")


async def stale(db: AsyncSession, row: Task, event: Event, proof: qa_inventory.Snapshot) -> Event:
    """Invalidate a pending package only. A previous real verdict is never rewritten."""
    data = {"action": "package_stale", "stale_revision": event.id, "package": proof.record()}
    prior = await db.scalar(select(Event).where(
        Event.room == row.room, Event.task_id == row.task_id, Event.id > event.id,
        Event.agent == qa.WORKER, Event.kind == "metadata_updated",
        Event.data["action"].as_string() == "package_stale").order_by(Event.id.desc()).limit(1))
    if prior and prior.data == data:
        return prior
    text = reason(proof)
    pending = event.kind in ("qa_submitted", "qa_running", "qa_fallback") and event.data.get("pr") == proof.pr
    if pending:
        data.update(qa_required=True, role="developer")
    marker = await qa._write(db, row, "qa_required" if pending else "metadata_updated", data, text,
                             to=row.lease_holder)
    await add_message(db, room=row.room, task_id=row.task_id, message_id=f"package-stale-{marker.id}",
                      from_agent=qa.WORKER, to_agent="PM", body=text, status="request")
    return marker


async def check(db: AsyncSession, row: Task, old: Event, *, delivered: str | None = None) -> dict[str, Any] | None:
    """Never carry a PASS or BLOCK onto a different package version."""
    data = old.data
    if "package" in data:
        active(row, data.get("package_fence"))
    proof = await inspect(db, row, data, delivered=delivered)
    if not proof:
        if (row.room == "main" and data["repo"] == "muai" and not data.get("single_pr")
                and not await qa_inventory.standalone(data["pr"], data["sha"])):
            raise TaskBusy(DEFER)
        return None
    active(row, old.fencing_token)
    if not proof.included or old.kind in ("qa_passed", "qa_deployed") and proof.head != data["sha"]:
        event = await stale(db, row, old, proof)
    elif proof.head != data["sha"]:
        fresh = {key: data.get(key) for key in ("repo", "pr", "developer", "developer_instance", "project")}
        fresh.update(sha=proof.head, package=proof.record(), package_fence=row.fencing_token)
        event = await qa._write(db, row, "qa_submitted", fresh,
                                f"Сдача устарела. Повторная проверка пакета #{proof.pr} на {proof.head}.",
                                to=row.lease_holder)
    else:
        return None
    return {"status": "stale", "revision": event.id}
