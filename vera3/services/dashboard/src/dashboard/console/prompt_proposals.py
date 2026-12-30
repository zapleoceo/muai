"""Nightly analysis may propose changes. Only an explicit console decision applies one."""
from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict

from dashboard.console import actions, prompt_catalog
from dashboard.console.prompt_feedback import AUTOMATIC, note_accepted
from dashboard.console.prompt_feedback_effect import effects
from dashboard.console.studio_team import state

router = APIRouter(prefix="/prompt-proposals")
KIND = "prompt_proposal"
PUBLIC = ("id", "key", "label", "before", "after", "reason", "evidence", "created_at")
DECIDED = ("id", "key", "label", "reason", "decided_at")
RECENT = 20
LINK = re.compile(r"#[A-Za-z0-9_.:-]{1,320}")


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    action: Literal["accept", "reject"]
    text: str | None = None


async def propose(*, key: str, rev: str, after: str, reason: str, evidence: list[str],
                  prompt: dict | None = None) -> str | None:
    """Idempotent on source version and proposed text, including declined changes."""
    source = prompt if prompt is not None else await prompt_catalog.get_prompt(key)
    if not source or source["key"] != key or source["rev"] != rev:
        return None
    if not after.strip() or not reason.strip() or after.strip() == source["text"].strip():
        return None
    links = list(dict.fromkeys(link for link in evidence if LINK.fullmatch(link)))
    ident = hashlib.sha256(json.dumps([key, rev, after.strip()]).encode()).hexdigest()
    async with state.atomic():
        if await state.find(KIND, ident):
            return None
        now = state.clock()
        await state.put(KIND, ident, {
            "key": key, "label": source["label"], "rev": rev, "before": source["text"],
            "after": after, "reason": reason, "evidence": links, "created_at": now, "at": now,
            "state": "pending",
        })
    return ident


def _busy(row: dict) -> bool:
    return bool(row.get("until") and datetime.fromisoformat(row["until"]) > datetime.now(UTC))


@router.get("")
async def proposals(response: Response) -> dict:
    response.headers["Cache-Control"] = "no-store"
    rows = await state.rows(KIND, states=("pending",))
    current = await _current(rows)
    # A proposal stays in the queue after the instruction changed, but is marked: accepting it gives 409.
    return {"items": [{**{k: row[k] for k in PUBLIC}, "status": "pending",
                       "stale": row["key"] in current and current[row["key"]] != row["rev"]}
                      for row in rows]}


async def _current(rows: list[dict]) -> dict[str, str]:
    """Current versions of the instructions the pending proposals were made for."""
    if not rows:
        return {}
    remote = any(row["key"].startswith("tool:sniffer:") for row in rows)
    try:
        return {item["key"]: item["rev"] for item in await prompt_catalog.list_prompts(local_only=not remote)}
    except HTTPException:
        return {}  # versions unknown: do not claim a proposal is outdated


@router.get("/accepted")
async def accepted(response: Response, key: str | None = None) -> dict:
    """Recent accepted changes with equal windows before and after. Read only, nothing is rolled back."""
    response.headers["Cache-Control"] = "no-store"
    rows = sorted((row for row in await state.rows(KIND, states=("accepted",))
                   if key is None or row["key"] == key),
                  key=lambda row: row.get("decided_at") or "", reverse=True)
    if key is None:
        rows = rows[:RECENT]
    found = await effects([(datetime.fromisoformat(row["decided_at"]),
                            row["key"].removeprefix("project:") if row["key"].startswith("project:") else None)
                           for row in rows])
    undone = await _undone(rows)
    return {"items": [{**{k: row.get(k) for k in DECIDED},
                       **({"status": "reverted", "effect": None} if row["id"] in undone
                          else {"status": "accepted", "effect": result})}
                      for row, result in zip(rows, found, strict=True)]}


async def _undone(rows: list[dict]) -> set[str]:
    """Accepted changes whose prompt has its earlier text again, whichever editor put it back."""
    if not rows:
        return set()
    remote = any(row["key"].startswith("tool:sniffer:") for row in rows)
    now = {item["key"]: item["text"].strip() for item in await prompt_catalog.list_prompts(local_only=not remote)}
    return {row["id"] for row in rows if now.get(row["key"]) == row["before"].strip()}


async def _finish(row: dict, status: str, text: str | None = None) -> dict:
    await state.put(KIND, row["id"], {**row, "state": status, "decided_at": state.clock(),
                                      "applied": text, "until": None, "attempt": None})
    if status == "accepted":
        await note_accepted(row, edited=text != row["after"])
    return {"status": status}


async def _apply(key: str, version: str, new: str) -> None:
    token = AUTOMATIC.set(True)
    try:
        await prompt_catalog.save_prompt(key, version, new)
    finally:
        AUTOMATIC.reset(token)


@router.post("/{ident}", dependencies=[Depends(actions.require_same_origin)])
async def decide(ident: str, body: Decision) -> dict:
    async with state.atomic():
        row = await state.require(KIND, ident)
        if row["state"] != "pending" or _busy(row):
            raise HTTPException(409, "Решение уже принято или сохраняется. Обновите список.")
        if body.action == "reject":
            return await _finish(row, "rejected")
        new = row["after"] if body.text is None else body.text
        if not new.strip() or new == row["before"]:
            raise HTTPException(422, "Введите изменённый текст инструкции.")
        key = row["key"]
        if not key.startswith(("tool:sniffer:", "persona:")):
            await _apply(key, row["rev"], new)
            return await _finish(row, "accepted", new)
        # Never keep the Studio transaction open during an external service call.
        attempt = uuid4().hex
        until = (datetime.now(UTC) + timedelta(minutes=3)).isoformat()
        await state.put(KIND, ident, {**row, "attempt": attempt, "until": until, "requested": new})
    try:
        current = await prompt_catalog.get_prompt(key)
        # An earlier external write might have succeeded before the acknowledgement was saved.
        if current["text"] != new or row.get("requested") != new:
            await _apply(key, row["rev"], new)
    except Exception:
        async with state.atomic():
            saved = await state.require(KIND, ident)
            if saved.get("attempt") == attempt:
                await state.put(KIND, ident, {**saved, "until": None})
        raise
    async with state.atomic():
        saved = await state.require(KIND, ident)
        if saved.get("attempt") != attempt:
            raise HTTPException(409, "Изменился статус предложения. Обновите список.")
        return await _finish(saved, "accepted", new)
