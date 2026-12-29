"""The outcome of a review: a verdict, a technical refusal, a note about a red CI."""
from __future__ import annotations

from sqlalchemy import select

from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.redact_view import redact_view
from vera_shared.room import qa_batch, qa_probe
from vera_shared.room.qa import SHA, WORKER, _current, _server, _session, _write
from vera_shared.room.qa_take import _assigned, requires_checkout_receipt
from vera_shared.room.task_errors import TaskBusy


async def note_ci(room, task_id, revision, run, conclusion, *, stuck=False):
    """Tell the developer once per SHA and kind of trouble. The submission keeps waiting: a rerun may turn green."""
    async with get_session() as db:
        row, event = await _server(db, room, task_id, revision)
        sha = event.data["sha"]
        told = await db.scalars(select(Event.data).where(
            Event.room == room, Event.task_id == task_id, Event.kind == "ci_failed", Event.agent == WORKER))
        if any((data or {}).get("sha") == sha and bool(data.get("stuck")) == stuck for data in told):
            return False
        text = (f"ОТК ждёт зелёный CI для {sha}. {conclusion}: "
                f"https://github.com/zapleoceo/{event.data['repo']}/actions/runs/{run}. "
                "Перезапустите CI или сдайте исправленный SHA.")
        await _write(db, row, "ci_failed", {"sha": sha, "run_id": run, "repo": event.data["repo"],
                                             **({"stuck": True} if stuck else {})}, text,
                     to=row.lease_holder)
        return True


async def missing_checkout(room, task_id, revision, base):
    """Ask an independent reviewer to inspect checkout evidence for a landed change."""
    async with get_session() as db:
        row, old = await _server(db, room, task_id, revision)
        data = {**old.data, "ci": None, "base": base, "tree": None, "checkout_fallback": True}
        for field in ("manual", "recipient", "recipient_instance", "run", "job", "ci_attempt"):
            data.pop(field, None)
        await _write(db, row, "qa_fallback", data,
                     f"PR #{data['pr']}. Проверьте checkout, родителей и дерево в логах CI вручную "
                     "через room_task_qa_take. Привязка сборки не подтверждена.")


@qa_probe.outside_lock
async def reject_source(room, task_id, revision, reason, *, session=None):
    """Return a submission whose exact code cannot be read, without inventing a review."""
    async with _session(session) as db:
        row, old = await _server(db, room, task_id, revision)
        if old.data.get("job"):
            raise TaskBusy("ОТК уже проверяет версию")
        if result := await qa_batch.check(db, row, old):
            return result
        event = await _write(db, row, "qa_rejected", old.data, f"ОТК не прочитал код. {reason}",
                             to=row.lease_holder)
        return {"status": event.kind, "revision": event.id}


@qa_probe.outside_lock
async def finish(room, task_id, revision, approved, reason, *, reviewer=WORKER, instance=None, evidence=None,
                 session=None):
    async with _session(session) as db:
        row, old = await _current(db, room, task_id, revision,
                                  ("qa_running",) if reviewer == WORKER else ("qa_fallback",))
        data = dict(old.data)
        if reviewer != WORKER:
            proof = evidence or {}
            _, data["reviewer_instance"] = await _assigned(db, row, old, reviewer, instance, proof.get("sha"))
            if (type(approved) is not bool or not proof.get("ci")
                    or proof.get("ci_status") not in ("success", "failure")
                    or approved and proof["ci_status"] != "success"
                    or data.get("ci") and data["ci"] != proof["ci"]
                    or data.get("base") and data["base"] != proof.get("base")):
                raise TaskBusy("Подтвердите CI и проверенную версию")
            if approved and await requires_checkout_receipt(db, old):
                attempt = proof.get("ci_attempt")
                if (type(attempt) is not int or attempt < 1
                        or data.get("ci_attempt") and data["ci_attempt"] != attempt
                        or data.get("tree") and data["tree"] != proof.get("tree")
                        or not all(isinstance(proof.get(k), str) and SHA.fullmatch(proof[k]) for k in ("base", "tree"))):
                    raise TaskBusy("Подтвердите checkout, родителей и дерево проверенной попытки CI")
                data.update(ci_attempt=attempt, checkout_fallback=True)
            data.update({k: proof[k] for k in ("ci", "ci_status", "base")})
            if proof.get("tree"):
                data["tree"] = proof["tree"]
        if result := await qa_batch.check(db, row, old):
            return result
        if reviewer == WORKER and evidence:
            if any(key in evidence and evidence[key] != data.get(key) for key in (
                    "package", "package_fence", "repo", "pr", "sha", "project")):
                raise TaskBusy(qa_batch.DEFER)
            data.update(evidence)
        data["reviewer"] = reviewer
        ref = f"https://github.com/zapleoceo/{data['repo']}/pull/{data['pr']} {data['sha']}"
        if approved is None and data["ci"] is None:
            event = await _write(db, row, "qa_rejected", data, f"ОТК {ref}. Проверка модели не завершилась. {reason}",
                                 to=row.lease_holder)
        elif approved is None:
            data.pop("recipient", None)
            data.pop("recipient_instance", None)
            text = (f"ОТК {ref}. Технический отказ: {reason}. Нужна независимая проверка из очереди ОТК. "
                    "Возьмите через room_task_qa_take и проверьте код и CI.")
            event = await _write(db, row, "qa_fallback", data, text)
        else:
            if not reason.strip():
                raise ValueError("Нужен результат проверки")
            data["review"] = redact_view(reason.strip())[:1500]
            result = "Принято" if approved else "Верните на доработку в этой же карточке"
            text = f"ОТК {ref}. {result}. {redact_view(reason.strip())[:1500]}"
            event = await _write(db, row, "qa_passed" if approved else "qa_rejected", data,
                                 text, reviewer, row.lease_holder)
        return {"status": event.kind, "revision": event.id}
