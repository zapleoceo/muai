"""Typed private reviewer receipt for an already-answered unresolved Finance handoff.

The reviewer is not the owner and its words are not a financial fact. Only the existing
canonical validators may turn a receipt into a decision; everything else stays clarify.
"""
from __future__ import annotations

from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Doc
from vera_shared.inbox import business
from vera_shared.inbox.policy import Policy, load_policy
from vera_shared.pult_bridge import ACTOR, SEAT, VIA_MCP
from vera_shared.room.personal import private_recipient
from vera_shared.timeutil import utc_naive_now

from dashboard.console.financier import event_evidence, event_outcome, event_queue
from dashboard.console.financier.suggestions import fingerprint
from dashboard.console.financier.tools import Ctx
from dashboard.console.studio_team import repo
from dashboard.console.studio_team import state as st

VERSION = "finance-reviewer-v1"
Outcome = Literal["already_recorded", "no_operation", "candidate", "unresolved", "denied"]
Basis = Literal["same_source", "existing_candidate", "possible_match", "agreement_only", "project_only",
                "missing_purpose", "missing_identity", "missing_evidence", "source_denied"]


class Review(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    snapshot: str = Field(min_length=32, max_length=32)
    outcome: Outcome
    basis: Basis
    reference: str | None = Field(default=None, max_length=128)


def reviewer() -> dict:
    actor, seat = ACTOR.get(), SEAT.get() or {}
    # Same signed private keeper policy used for existing Pult personal reads;
    # a shared developer account without a verified keeper seat is not DOT.
    if not VIA_MCP.get() or not actor or not private_recipient(actor, seat.get("session")):
        raise HTTPException(403, "Проверку выполняют только авторизованные DOT или Claude Duet")
    return {"principal": actor, "session": seat.get("session")}


def capsule(row: dict, policy: Policy, previous: dict) -> dict | None:
    if (previous.get("decision") != "clarify" or previous.get("closed_question_reviewed") is not True
            or previous.get("revision") != row["revision"] or previous.get("policy") != policy.receipt
            or not row.get("review_source_stamp") or row.get("terminal_question") != "answered"
            or row.get("route_pending") or not policy.allowed or policy.agent != "finance" or row["project"] != policy.project):
        return None
    if row["project"] == "personal":
        if event_evidence.pending(row, policy, previous):
            return None  # ordinary bounded source navigation has not finished
        scope = "personal_evidence"
    elif row["project"] in business.BUSINESS_PROJECTS and row["project"] == policy.project:
        scope = "business_scope"
    else:
        return None
    evidence = previous.get("evidence_pass") or {}
    candidates = [{k: item.get(k) for k in ("id", "source_event", "settled_on", "issuer_proof_verified", "current_event_link")}
                  for item in (evidence.get("provenance") or {}).get("candidates", [])
                  if isinstance(item, dict) and isinstance(item.get("id"), str)]
    snapshot = fingerprint(VERSION, row["event_id"], row["revision"], policy.receipt, row["review_source_stamp"], evidence)
    receipt = previous.get("reviewer_receipt") or {}
    return {"event_id": row["event_id"], "scope": scope, "snapshot": snapshot,
            "source_stamp": row["review_source_stamp"], "evidence_status": evidence.get("status"), "candidates": candidates,
            "receipt": receipt if receipt.get("snapshot") == snapshot else None}


async def queue(after: str = "", limit: int = 50) -> dict:
    reviewer()
    async with get_session() as db:
        keys = list(await db.scalars(select(Doc.id).where(Doc.kind == event_queue.KIND, Doc.id > after,
            Doc.body["decision"].as_string() == "clarify", Doc.body["closed_question_reviewed"].as_boolean().is_(True))
            .order_by(Doc.id).limit(limit + 1)))
        ids = [int(key) for key in keys[:limit] if key.isdecimal() and 0 < int(key) < 2**63]
        rows = await event_queue.handoffs(db, ids=ids) if ids else []
        docs = await event_queue.decisions(db, rows)
        policies = {project: await load_policy(project, "finance", db) for project in {row["project"] for row in rows}}
        items = [item for row in rows if (item := capsule(row, policies[row["project"]], docs.get(row["event_id"], {})))]
    return {"items": items, "next_after": keys[limit-1] if len(keys) > limit else None}


async def detail(event_id: int) -> dict:
    reviewer()
    async with get_session() as db:
        rows = await event_queue.handoffs(db, ids=[event_id])
        if not rows:
            raise HTTPException(404, "Проверка недоступна")
        row = rows[0]
        policy = await load_policy(row["project"], "finance", db)
        previous = await repo.get_body(db, event_queue.KIND, str(event_id), lock=False) or {}
        if current := capsule(row, policy, previous):
            return current
        receipt = previous.get("reviewer_receipt") or {}
        if (receipt.get("status") == "consumed" and receipt.get("source_stamp") == row.get("review_source_stamp")
                and receipt.get("revision") == row["revision"] and receipt.get("policy") == policy.receipt):
            return {"event_id": event_id, "receipt": receipt, "decision": previous.get("decision")}
    raise HTTPException(404, "Проверка недоступна")


def _reference(body: Review, current: dict) -> bool:
    """Validate the bounded result shape; a claim of proof will be rechecked by Finance."""
    if body.outcome == "already_recorded":
        prefix, _, ident = (body.reference or "").partition(":")
        return (current["scope"] == "personal_evidence" and body.basis == "same_source"
                and prefix in {"tx", "obligation"} and ident.isascii() and ident.isdecimal() and 0 < int(ident) < 2**63)
    if body.outcome == "candidate":
        if current["candidates"]:
            return body.basis == "existing_candidate" and body.reference in {item["id"] for item in current["candidates"]}
        return body.basis == "possible_match" and body.reference is None
    if body.reference is not None:
        return False
    if body.outcome == "no_operation":
        return body.basis in {"agreement_only", "project_only"}
    if body.outcome == "denied":
        return body.basis == "source_denied"
    return body.basis in {"agreement_only", "project_only", "missing_purpose", "missing_identity", "missing_evidence"}


async def submit(event_id: int, body: Review) -> dict:
    author = reviewer()
    async with st.atomic(), st._use() as db:
        rows = await event_queue.handoffs(db, ids=[event_id], lock=True)
        if not rows:
            raise HTTPException(404, "Проверка недоступна")
        row = rows[0]
        policy = await load_policy(row["project"], "finance", db)
        previous = await repo.get_body(db, event_queue.KIND, str(event_id), lock=True) or {}
        current = capsule(row, policy, previous)
        old = previous.get("reviewer_receipt") or {}
        # Verified closure can make the capsule unavailable after consumption.
        if (old.get("snapshot") == body.snapshot and old.get("status") == "consumed"
                and old.get("source_stamp") == row.get("review_source_stamp") and old.get("revision") == row["revision"]
                and old.get("policy") == policy.receipt and all(old.get(k) == v for k, v in body.model_dump().items())):
            return {"accepted": True, "repeated": True, "receipt": old}
        if not current or current["snapshot"] != body.snapshot:
            raise HTTPException(409, "Проверка изменилась. Прочитайте текущую версию")
        if not _reference(body, current):
            raise HTTPException(422, "Результат не соответствует проверенному основанию")
        if old.get("snapshot") == body.snapshot:
            if old.get("status") == "stale" or not all(old.get(k) == v for k, v in body.model_dump().items()):
                raise HTTPException(409, "Эта версия уже проверена другим решением")
            return {"accepted": True, "repeated": True, "receipt": old}
        receipt = {**body.model_dump(), "source_stamp": current["source_stamp"], "revision": row["revision"],
                   "policy": policy.receipt, "reviewer": author, "status": "pending", "at": utc_naive_now().isoformat()}
        await repo.upsert(db, event_queue.KIND, str(event_id), {**previous, "reviewer_receipt": receipt})
    return {"accepted": True, "repeated": False, "receipt": receipt}


async def _canonical_no_operation(db, row: dict, policy: Policy) -> bool:
    # Only the existing business report source validator, never a reviewer assertion.
    if not row.get("business") or not event_queue.without_financial_evidence(row) or not policy.allowed:
        return False
    message = await event_outcome.dropped(db, row, policy)
    return bool(message and message["id"] == row["event_id"] and not message["staff"] and not business.needs_work(message)
                and event_outcome._settled(message)["decision"] == event_queue.NO_OPERATION)


async def consume(row: dict, policy: Policy, previous: dict, ctx: Ctx) -> bool:
    """Natural Finance pass, one receipt under the same locks as an ordinary decision."""
    key = str(row["event_id"])
    async with st.atomic(), st._use() as db:
        rows = await event_queue.handoffs(db, ids=[row["event_id"]], lock=True)
        stored = await repo.get_body(db, event_queue.KIND, key, lock=True) or {}
        if stored != previous:
            return False
        receipt = stored.get("reviewer_receipt") or {}
        if receipt.get("status") != "pending":
            return False
        now_policy = await load_policy(rows[0]["project"], "finance", db) if rows else policy
        current = capsule(rows[0], now_policy, stored) if rows else None
        if not current or current["snapshot"] != receipt.get("snapshot"):
            await repo.upsert(db, event_queue.KIND, key, {**stored, "reviewer_receipt": {**receipt, "status": "stale"}})
            return True
        row = rows[0]
        outcome, decision = receipt["outcome"], {}
        result = outcome if outcome in {"candidate", "unresolved", "denied"} else "unresolved"
        validation = ("prior_candidate_reference" if outcome == "candidate" and receipt.get("reference") else
                      "reviewer_only" if result == outcome else "canonical_proof_missing")
        if outcome == "already_recorded" and await event_evidence.verify(row, now_policy, ctx, receipt["reference"]):
            result, validation = "verified_already_recorded", "canonical_same_source"
            decision = {"decision": "exclude", "reason": "Уже учтено: подтверждена существующая связь источника", "waiting": False}
        elif outcome == "no_operation" and await _canonical_no_operation(db, row, now_policy):
            result, validation = "verified_no_operation", "canonical_no_operation"
            decision = {"decision": event_queue.NO_OPERATION, "reason": "Информация проекта: подтверждено отсутствие операции", "waiting": False}
        await repo.upsert(db, event_queue.KIND, key, {**stored, **decision,
            "reviewer_receipt": {**receipt, "status": "consumed", "result": result, "validation": validation, "consumed_at": utc_naive_now().isoformat()}})
    return True
