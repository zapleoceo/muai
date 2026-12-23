"""Ordinary reports of a business project stay in the project. The owner's personal Financier never gets them.

Losing a real operation is worse than one extra question, so any doubt keeps the usual route.
"""
from __future__ import annotations

import re
from typing import Any

from sqlalchemy import String, bindparam, cast, inspect, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_inbox import InboxItemRow
from vera_shared.inbox.policy import URL, ProjectChoice, named_project
from vera_shared.ingest.envelope import message_body
from vera_shared.projects.rules import is_owner
from vera_shared.projects.source_identity import is_sepay_sender

BUSINESS_PROJECTS = frozenset({"veranda"})
RULE = "business_report"
REASON = "Отчёт проекта сохранён как информация. В личные финансы не передаётся"
# Chats of people only. Bank letters come by mail, so mail is never an ordinary report.
_CHATS = frozenset({"telegram", "whatsapp", "instagram", "slack"})
_QUIET_SIGNALS = frozenset({"news", "event"})
_MAX_TEXT = 4000  # the inbox reads this much, the rest of a longer message was not checked
_TAG = re.compile(r"(?<![\w.])@\w{3,}|tg://user", re.I)
_REQUEST = re.compile(
    r"[?？]|\b(?:прошу|просьба|нужн|надо\b|необходим|срочно|долж[ен]|требу|пожалуйста|сдела(?:й|ть)|провер(?:ь|ить)|"
    r"отправ(?:ь|ить)|пришл|подготовь|соглас|реши(?:ть|те)?\b|напомни|исправ|подтверд|"
    r"urgent|please|need|action required|deadline|can you|could you|approve)", re.I)
_PROBLEM = re.compile(
    r"\b(?:проблем|слома|поломк|не работа|авари|жалоб|ошибк|украл|краж|недостач|не хвата|протеч|пожар|травм|"
    r"broken|problem|issue|complain|missing|shortage|stolen|leak|error|not working)", re.I)
_PAYMENT = re.compile(
    r"\b(?:зарплат|заработн|зп\b|аванс|преми[яюей]|компенс|возмещ|возврат|верну|выпла|дивиденд|выписк|зачисл|поступил|"
    r"перев[её][лв]|перевод|перечисл|(?<!не )(?:оплатил|оплачен|уплачен)|плат[её]ж|"
    r"salary|payroll|wage|bonus|compensat|reimburs|refund|payout|dividend|statement|transfer|(?<!not )paid\b|"
    r"payment|received|lương|chuyển khoản|hoàn tiền|sao kê)", re.I)
Row = dict[str, Any]


def _from_owner(row: Row, choice: ProjectChoice) -> bool:
    meta = row.get("meta") or {}
    # An answer that only names the project is not an instruction about money.
    answer = str(row.get("owner_answer") or "")
    instructed = bool(answer) and named_project(answer)[0] != choice.project
    return bool(instructed or row.get("nature") == "my_intent" or is_owner(meta.get("sender_id"))
                or meta.get("author_role") == "self" or meta.get("from_me")
                or meta.get("direction") in ("sent", "outgoing"))


def _informational(row: Row) -> bool:
    """The triage is finished and says that nobody has to do anything."""
    triage = row.get("triage") or {}
    signals = triage.get("signals") or []
    return (row.get("status") == "done" and triage.get("needs_action") is False and isinstance(signals, list)
            and all(isinstance(s, dict) and s.get("type") in _QUIET_SIGNALS for s in signals))


def _plain(row: Row) -> bool:
    """Readable text without a tag, a request, a problem or a payment. A file may be a bank statement."""
    meta = row.get("meta") or {}
    raw = str(row.get("content") or "")
    body = URL.sub(" ", message_body(raw)).strip()
    return bool(body and len(raw) < _MAX_TEXT and not meta.get("media_kind") and not meta.get("notification")
                and not any(p.search(body) for p in (_TAG, _REQUEST, _PROBLEM, _PAYMENT)))


def is_report(row: Row, choice: ProjectChoice | None) -> bool:
    """A confirmed ordinary report: every sign has to agree. Check `operations` as well."""
    return bool(choice is not None and choice.reason == "verified" and choice.project in BUSINESS_PROJECTS
                and row.get("source") in _CHATS and not is_sepay_sender(row.get("source"), row.get("meta"))
                and not _from_owner(row, choice) and _informational(row) and _plain(row))


async def operations(db: AsyncSession, ids: list[int]) -> set[int]:
    """Events tied to an operation, or with a sum read from a file or a picture (a possible statement)."""
    if not ids:
        return set()
    refs = [str(ident) for ident in ids]
    found = {int(ref) for ref in await db.scalars(select(cast(InboxItemRow.source_ref, String)).where(
        InboxItemRow.source_kind == "event", InboxItemRow.source_ref.in_(refs), InboxItemRow.tx_id.is_not(None)))}
    connection = await db.connection()
    tables = await connection.run_sync(lambda c: set(inspect(c).get_table_names()))
    # A link rejected by the owner is not evidence.
    for table, condition in (("fin_tx_links", "kind <> 'receipt_rejected'"), ("event_money", "origin <> 'text'")):
        if table in tables:
            found.update(await db.scalars(text(
                f"SELECT DISTINCT event_id FROM {table} WHERE {condition} AND event_id IN :ids").bindparams(
                bindparam("ids", expanding=True)), {"ids": ids}))
    return found


async def keep_in_project(db: AsyncSession, row: Row, result: Row) -> bool:
    """Replace a "to finance" decision about an ordinary report. Otherwise the decision stays as it was."""
    choice = row.get("_project_choice")
    if (result.get("linked") or result.get("same") or (row.get("receipt") or {}).get("tx_id")
            or not is_report(row, choice) or await operations(db, [row["id"]])):
        return False
    result.update(route="memory", project=choice.project, own=False, question=None, project_rule=RULE,
                  reaction="memory")
    if audit := result.get("_dispatcher"):
        result["_dispatcher"] = {**audit, "reaction": "no_action"}
    return True
