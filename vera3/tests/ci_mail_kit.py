"""A stored GitHub "run failed" letter and its checked attempt, for the mark-read tests."""
from __future__ import annotations

from datetime import timedelta

from ci_auth_headers import GITHUB_HEADERS
from office_mail_fake import MAILBOX, REPO, mail_meta
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.db.models_office_mail import OfficeMailItemRow
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.ingest.gmail_ids import event_key
from vera_shared.room.task_open import open_task
from vera_shared.timeutil import utc_naive_now

RUN = 19
KEY = f"ci:{REPO}:{RUN}:1"
CARD = "ci-card"
HELD = {"lease_holder": "dot", "lease_until": utc_naive_now() + timedelta(days=1)}
PAYLOAD = {"mimeType": "text/plain", "filename": "", "headers": GITHUB_HEADERS}


def ci_letter(**changes):
    """An admitted row and receipt with a card; `part__name=value` changes one field."""
    meta, content = mail_meta(RUN)
    row = {"id": 1, "source": "gmail", "account": MAILBOX, "project": "Vera", "status": "done",
           "nature": "world_event", "importance": 80, "content": content,
           "meta": {**meta, "direction": "received"},
           "triage": {"needs_action": True, "topics": ["CI"], "signals": [{"type": "task"}]}}
    receipt = {"decision": "action", "ci_key": KEY, "task_id": CARD, "task_ids": [CARD]}
    for key, value in changes.items():
        part, _, name = key.partition("__")
        if not name:
            row[part] = value
        elif part == "receipt":
            receipt[name] = value
        else:
            row[part] = {**row[part], name: value}
    return row, receipt


async def journal(decision="notified", reason=None, tasks=(CARD,), key=KEY):
    async with get_session() as db:
        db.add(OfficeMailItemRow(key=key, kind="ci", decision=decision, reason=reason,
                                 task_ids=list(tasks)))


async def card(task_id=CARD, **changes):
    await open_task(room="main", task_id=task_id, agent="author", title="Fix", paths=None, refs=[])
    async with get_session() as db:
        row = await db.get(RoomTaskRow, ("main", task_id))
        for name, value in {**HELD, **changes}.items():
            setattr(row, name, value)


async def arrive(ident=1, letter_id="abc123", **changes):
    """The letter as the Gmail ingestor stores it."""
    row, _ = ci_letter()
    now = utc_naive_now()
    fields = {"triage_status": "done", "occurred_at": now, "received_at": now, **changes}
    async with get_session() as db:
        db.add(EventRow(id=ident, source="gmail", account=MAILBOX, importance=80, project="Vera",
                        source_event_id=event_key(MAILBOX, letter_id), content_text=row["content"],
                        metadata_=row["meta"], triage_metadata=row["triage"], **fields))


def ci_env(monkeypatch):
    """Both switches of the path; SQLite has no trigger of migration 091, so the decision stays in KV."""
    monkeypatch.setenv("TOKEN_SECRET", "t" * 40)
    monkeypatch.setenv("INTERNAL_SECRET", "synthetic-internal-secret")
    monkeypatch.setenv("INBOX_TRIAGE", "one")
    monkeypatch.setenv("INBOX_STORE", "kv")
    monkeypatch.setenv("OFFICE_MAIL_INTAKE", "on")
    monkeypatch.setenv("OFFICE_MAIL_ACCOUNTS", MAILBOX)
    monkeypatch.delenv("OFFICE_MAIL_REPOS", raising=False)
