"""Recognize routine project notifications by their connector identity and format."""
from __future__ import annotations

import re
import unicodedata

from vera_shared.inbox.project_rules import inbox_project_key
from vera_shared.ingest.envelope import message_body
from vera_shared.projects.source_identity import is_sepay_sender

from dashboard.console.inbox import markers, payments
from dashboard.console.inbox.policy import Row, veranda_mail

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
