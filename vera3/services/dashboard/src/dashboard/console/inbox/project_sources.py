"""Recognize routine project notifications by their connector identity and format."""
from __future__ import annotations

import re
import unicodedata

from vera_shared.inbox.project_rules import inbox_project_key
from vera_shared.ingest.envelope import message_body
from vera_shared.office.request_terms import from_owner
from vera_shared.projects.source_identity import is_sepay_sender

from dashboard.console.inbox import markers, own_login, payments, security
from dashboard.console.inbox.alarm_context import describe_alarm
from dashboard.console.inbox.policy import VERANDA_REASON, Row, veranda_mail

VERANDA_RECORD = "veranda_record_only"

_TRANSACTION_LINK = re.compile(r"https://my\.sepay\.vn/transactions/details/[0-9]+")
_RECEIPT_FIELD = re.compile(r"^-\s*[^:：\n]{1,40}[:：]")
_OTHER_NOTICE = re.compile(
    r"^\W*(?:(?:status|trang thai)\s*:\s*)?"
    r"(?:security alert|new (?:login|device)|unauthori[sz]ed|verification code|"
    r"dang nhap|ma xac thuc|otp\b|(?:payment|transaction)\s+"
    r"(?:failed|declined|rejected|cancelled|canceled|reversed|unsuccessful)|"
    r"(?:giao dich|thanh toan)\s+(?:that bai|bi tu choi|khong thanh cong|hoan tien)|"
    r"failed\b|declined\b|not paid\b|that bai|khong thanh cong|hoan tien)",
)


def _plain(line: str) -> str:
    return "".join(
        char for char in unicodedata.normalize("NFD", line).casefold()
        if not unicodedata.combining(char)
    ).replace("đ", "d")


def known_inbox_project(row: Row) -> str | None:
    project = inbox_project_key(row.get("project"))
    if project != "itstep" and (veranda_mail(row) or is_sepay_sender(row.get("source"), row.get("meta"))):
        return "veranda"
    return project


def veranda_record(
    row: Row, project: str | None = None, *, before_model: bool = False, verified: bool = False
) -> Row | None:
    if from_owner(row.get("source"), row.get("meta")):
        return None
    known = known_inbox_project(row)
    if before_model and not (veranda_mail(row) or is_sepay_sender(row.get("source"), row.get("meta"))):
        return None
    if known != "veranda" and (known == "itstep" or inbox_project_key(project) != "veranda"):
        return None
    rule, reason = VERANDA_RECORD, "Входящее Veranda сохранено без поручения"
    if veranda_mail(row):
        rule, reason = "veranda_mail", VERANDA_REASON
    elif is_veranda_sepay(row):
        rule, reason = "veranda_sepay", "Гостевая оплата Veranda сохранена"
    return {"route": "memory", "save": True, "project": "veranda", "project_rule": rule,
            "_record_only": True, "_keep_veranda_project": known == "veranda" or verified,
            "_settled": {"decision": "memory", "reason": reason}}


def record_veranda(result: Row, record: Row) -> None:
    mark = result.get("security")
    audit = result.get("_dispatcher")
    result.clear()
    result.update(record)
    if mark:
        result["security"] = mark
    if audit:
        kept = ("item_id", "by", "attempts", "confidence", "served_model")
        result["_dispatcher"] = {**{key: audit[key] for key in kept if key in audit}, "reaction": "no_action"}


async def verified_veranda_alarm(row: Row, result: Row) -> bool:
    meta = row.get("meta") or {}
    verified = meta.get("sender_verified")
    if (row.get("source") != "gmail" or meta.get("direction") != "received"
            or not isinstance(verified, str) or not verified):
        return False
    mark = result.get("security")
    if not mark:
        alarm = describe_alarm(row, {})
        return alarm.system is not None and alarm.action == "withdrawal_requested"
    if mark.get("hint"):
        return False
    verified = verified.casefold()
    if notice := security.notice(row):
        return (mark["system"], mark["action"]) == (notice.system, notice.action) and any(
            name == notice.system and (verified == host or verified.endswith("." + host))
            for host, name in security.SENDERS.items()
        )
    login = own_login.notice(row)
    return bool(login and (mark["system"], mark["action"]) == (login.system, login.action)
                and not await own_login.known(row))


def is_veranda_sepay(row: Row) -> bool:
    """A payment notification from Veranda's known Telegram bot."""
    if not is_sepay_sender(row.get("source"), row.get("meta")):
        return False

    fresh, _ = markers.split_quote(message_body(row.get("content") or ""))
    lines = [line.strip() for line in fresh.splitlines() if line.strip()]
    if not lines or not _TRANSACTION_LINK.fullmatch(lines.pop()):
        return False
    if any(_OTHER_NOTICE.match(_plain(line)) for line in lines[:4]):
        return False

    receipt_fields = sum(bool(_RECEIPT_FIELD.match(line)) for line in lines[1:4])
    # The bot's regular receipt carries labeled fields and a separate transaction link.
    if lines and lines[0].startswith("-") and receipt_fields == 3:
        return True
    return payments.payment_notice({"source": "telegram", "content": fresh})
