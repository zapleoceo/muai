"""Ordinary reports of a business project stay in the project. The owner's personal Financier never gets them.

Losing a real operation is worse than one extra question, so any doubt keeps the usual route.
"""
from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from sqlalchemy import bindparam, inspect, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models import ProjectMembershipRow as Member
from vera_shared.db.models_inbox import InboxItemRow
from vera_shared.inbox.policy import URL, ProjectChoice, named_project
from vera_shared.inbox.spoken_sums import is_receipt, spoken_sum
from vera_shared.ingest.envelope import message_body
from vera_shared.money.amounts import MONEY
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
# Money between a person and the project. Only these words keep a finance question without an operation.
_PAYOUT = re.compile(
    r"\b(?:зарплат|заработн|зп\b|аванс|преми[яюей]|компенс|возмещ|возврат|верну|выпла|дивиденд|"
    r"salary|payroll|wage|bonus|compensat|reimburs|refund|payout|dividend|lương|hoàn tiền)", re.I)
_TRANSFER = re.compile(
    r"\b(?:выписк|зачисл|поступил|перев[её][лв]|перевод|перечисл|statement|transfer|"
    r"chuyển khoản|chuyển tiền|sao kê)", re.I)
# A person writes about paying: wider than `_PAID`, not only a payment already made. "Not paid" is a report.
_PAYING = re.compile(
    r"\b(?:\w*оплат|(?<!не )\w*оплач|(?:за|у|до|рас)?плат(?:и|[её]ж)|pay(?:ing|ment)?\b|invoice|инвойс|"
    r"перев(?:ес|ед)|скин(?:ь|у)|thanh toán|trả tiền)", re.I)
# Spellings `money.amounts` does not read: currency words and a multiplier before the currency.
_SUM_WORDS = re.compile(
    r"\d\s*(?:тыс\w*\.?|млн\.?|[кk]\b|tr\b|triệu|nghìn)?\s*"
    r"(?:доллар|долар|бакс|евро\b|рубл|гривн|гривен|донг|тенге|рупи|euros?\b|dollars?\b|bucks\b|dong\b|vnđ|đồng|usdt\b|"
    r"usd\b|eur\b|rub\b|vnd\b|uah\b|thb\b|idr\b|руб\b|грн\b|đ\b|[₫₽€$₴฿])", re.I)
# Somebody paid with his own money, so the project may owe it back.
_OWN_MONEY = re.compile(
    r"\b(?:за сво[йи]\b|из своих\b|на свои(?=\s*(?:день|сред|[.,!]|$))|сво(?:ими|их|и) ден|out of (?:my )?pocket|my own (?:money|cash)|"
    r"tiền túi|tiền của (?:tôi|em|mình|anh|chị))", re.I)
_OWNER_NAME = re.compile(r"\b(?:дим(?:а|ы|е|у|ой|ою)|дмитри\w*|dima|dmitr\w*)\b", re.I)
_DOUBT_SIGNALS = frozenset({"question", "anomaly", "security_alert"})
_PAID = re.compile(r"\b(?:(?<!не )(?:оплатил|оплачен|уплачен)|плат[её]ж|(?<!not )paid\b|payment|received)", re.I)
_BANK = re.compile(
    r"\b(?:банк|bank|p2p|реквизит|номер сч[её]та|account|iban|swift|"
    r"крипто|crypto|usdt|bybit|binance|wallet|кошел|ngân hàng|giao dịch|tài khoản)", re.I)
_PARTY = re.compile(r"\b(?:получател|отправител|beneficiary|recipient|sender)", re.I)  # also printed on a parcel
# A photo needs a positive sign: a shift report or a guest bill with its table. A plain shop receipt has none.
_SHIFT = re.compile(
    r"\b(?:отч[её]т\w* (?:о|по|за) (?:\w+ )?смен|закрыти\w* смен|смена закрыта|кассов\w* смен|[zx]-отч[её]т|"
    r"shift report|end of day|sales report|гостев\w* сч[её]т|предч[её]к|guest (?:check|bill)|"
    r"(?:стол|table|bàn)\s*(?:№|no\.?|#|:)?\s*\d)", re.I)
_UNCLEAR = re.compile(r"неразборч|нечита|не вид|размыт|обрезан|частичн|unread|illegib|blur|unclear|cropped", re.I)
# What staff pay from the till: a short note with a sum and a purpose, or a delivery label under the caption "касса".
_FROM_TILL = re.compile(r"\b(?:из касс\w*|с касс\w*|from the (?:till|register)|từ (?:két|quầy))\b", re.I)
_TAKEN = re.compile(r"\b(?:себе|взял\w*|забрал\w*|долг\w*|одолж\w*|личн\w*|myself|borrow\w*|personal\w*|mượn|vay|nợ)\b", re.I)
_SUM_PART = re.compile(r"\d[\d.,\s]*(?:тыс\w*|[кk]|tr|triệu|nghìn|vnd|vnđ|đ|₫)?(?!\w)", re.I)
_NOTE_LENGTH = 80
_TILL_CAPTION = re.compile(r"\s*(?:\[photo\])?\s*(?:касс?|касс[аыу]|till|két)[\s.]*", re.I)
_LABEL = re.compile(
    r"\b(?:доставк|накладн|наложенн\w* плат|посылк|delivery|shipping|waybill|parcel|cod\b|"
    r"vận đơn|giao hàng|đơn hàng|thu hộ)", re.I)
_FILE_TEXT = re.compile(r"^--- (?:attachment:|document|recognized|voice|audio)", re.M)
_PHOTO_MARK = "\n--- recognized photo ---\n"
Row = dict[str, Any]


def _from_owner(row: Row, choice: ProjectChoice) -> bool:
    meta = row.get("meta") or {}
    # An answer that only names the project is not an instruction about money.
    answer = str(row.get("owner_answer") or "")
    instructed = bool(answer) and named_project(answer)[0] != choice.project
    return bool(instructed or row.get("nature") == "my_intent" or is_owner(meta.get("sender_id"))
                or meta.get("author_role") == "self" or meta.get("from_me")
                or meta.get("direction") in ("sent", "outgoing"))


def _signals(row: Row) -> list[Row] | None:
    """Signals of a finished triage. None: not finished, or somebody may have to do something concrete."""
    signals = (row.get("triage") or {}).get("signals") or []
    if (row.get("status") != "done" or not isinstance(signals, list)
            or not all(isinstance(s, dict) and s.get("type") in _QUIET_SIGNALS for s in signals)):
        return None
    return signals


def _found(body: str, *patterns: re.Pattern[str]) -> bool:
    return any(pattern.search(body) for pattern in patterns)


def _text(row: Row) -> str:
    """The whole message without links. Empty when a part of it could not be checked."""
    raw = str(row.get("content") or "")
    return URL.sub(" ", message_body(raw)).strip() if len(raw) < _MAX_TEXT else ""


def _plain(row: Row) -> bool:
    """Readable text without a tag, a request, a problem or a payment. A file may be a bank statement."""
    body = _text(row)
    return bool(body and _signals(row) is not None and (row.get("triage") or {}).get("needs_action") is False
                and not (row.get("meta") or {}).get("media_kind")
                and not _found(body, _FILE_TEXT, _TAG, _OWNER_NAME, _REQUEST, _PROBLEM, _PAYOUT, _TRANSFER, _PAID, _PAYING, _BANK,
                               _PARTY, _OWN_MONEY))


def _by_person(row: Row) -> bool:
    """A person wrote it in a group, and the triage found nothing concrete. `confirmed` checks that he is staff.

    `needs_action` alone is not trusted here: the triage sets it without naming a task. An empty field is a doubt.
    """
    meta = row.get("meta") or {}
    return (_signals(row) is not None and type((row.get("triage") or {}).get("needs_action")) is bool
            and row.get("source") == "telegram" and meta.get("chat_kind") == "group"
            and meta.get("author_role") == "counterparty" and bool(meta.get("sender_id"))
            and not str(meta.get("sender_username") or "").casefold().endswith("bot"))


def _till_note(row: Row) -> bool:
    """A short staff note: a sum, what it was spent on, and that it came from the till."""
    body = _text(row)
    if (not _by_person(row) or (row.get("meta") or {}).get("media_kind") or len(body) > _NOTE_LENGTH
            or not _FROM_TILL.search(body) or not _SUM_PART.search(body)):
        return False
    purpose = _SUM_PART.sub(" ", _FROM_TILL.sub(" ", body))
    return bool(re.search(r"[^\W\d_]{3}", purpose)) and not _found(
        f"{body}\n{_summaries(row)}", _FILE_TEXT, _TAG, _OWNER_NAME, _REQUEST, _PROBLEM, _PAYOUT, _TRANSFER, _PAID, _PAYING,
        _BANK, _PARTY, _OWN_MONEY, _TAKEN)


def _photo(row: Row) -> bool:
    """A recognized photo of a shift report or a guest bill, or a delivery label that staff marked as paid by the till."""
    meta = row.get("meta") or {}
    if not _by_person(row) or meta.get("media_kind") != "photo" or meta.get("media_recognition") != "ok_broker":
        return False
    caption, mark, seen = _text(row).partition(_PHOTO_MARK)
    summary = _summaries(row)
    if mark and _TILL_CAPTION.fullmatch(caption) and _LABEL.search(seen):
        # The label names a sender and a recipient. The owner as one of them makes the parcel personal.
        return not _found(f"{seen}\n{summary}", _FILE_TEXT, _UNCLEAR, _OWNER_NAME, _REQUEST, _PROBLEM, _PAYOUT, _TRANSFER,
                          _BANK, _TAKEN)
    return bool(mark and _SHIFT.search(seen) and not _found(caption, _FILE_TEXT, _TAG, _OWNER_NAME, _PAID, _PAYING, _OWN_MONEY)
                and not _found(seen, _FILE_TEXT, _UNCLEAR)
                and not _found(f"{caption}\n{seen}\n{summary}", _REQUEST, _PROBLEM, _PAYOUT, _TRANSFER, _BANK, _PARTY))


def is_report(row: Row, choice: ProjectChoice | None) -> bool:
    """An ordinary report by its own fields: every sign has to agree. `confirmed` also checks the database."""
    meta = row.get("meta") or {}
    return bool(choice is not None and choice.reason == "verified" and choice.project in BUSINESS_PROJECTS
                and row.get("source") in _CHATS and not is_sepay_sender(row.get("source"), meta)
                and not meta.get("notification") and not _from_owner(row, choice)
                and (_plain(row) or _till_note(row) or _photo(row)))


def _summaries(row: Row) -> str:
    signals = (row.get("triage") or {}).get("signals") or []
    return " ".join(str(s.get("summary") or "") for s in signals if isinstance(s, dict))


def _signalled(row: Row, kinds: frozenset[str]) -> bool:
    signals = (row.get("triage") or {}).get("signals") or []
    return any(isinstance(s, dict) and s.get("type") in kinds for s in signals)


def _unread(meta: Row, body: str) -> bool:
    """A photo or a file nobody read in full. A missing status is a doubt too."""
    _, mark, seen = body.partition(_PHOTO_MARK)
    status = str(meta.get("media_recognition") or "")
    if mark or meta.get("media_kind") == "photo":
        return not seen.strip() or not status.startswith("ok") or _found(seen, _FILE_TEXT, _UNCLEAR)
    if not meta.get("media_kind") and not _FILE_TEXT.search(body):
        return not body.strip()
    return not _FILE_TEXT.search(body) or status == "failed" or bool(_UNCLEAR.search(body))


def concerns_owner(row: Row, choice: ProjectChoice) -> bool:
    """The question may be about the owner's own money or need him: a stated problem, payment or doubt counts.

    Words a person wrote are taken as they are. Words printed on a photo only count when they name a payout.
    """
    meta = row.get("meta") or {}
    body = URL.sub(" ", message_body(str(row.get("content") or "")))
    # A handle printed on a photographed bill is not a tag.
    written = body.partition(_PHOTO_MARK)[0]
    return (row.get("source") not in _CHATS or row.get("status") != "done" or _unread(meta, body) or _from_owner(row, choice)
            or _signalled(row, _DOUBT_SIGNALS)
            or _found(written, _TAG, _OWNER_NAME, _PROBLEM, _TRANSFER, _PAID, _PAYING, _BANK, _PARTY, _OWN_MONEY)
            or _found(f"{body}\n{_summaries(row)}", _PAYOUT))


def names_sum(row: Row) -> bool:
    """The message has a sum, whether or not it was extracted: with a currency anywhere, or next to a money word.

    A recognized receipt counts too. A shift report or a guest bill is the project's own, its totals are not a doubt.
    """
    body = message_body(str(row.get("content") or ""))
    if _found(body, MONEY, _SUM_WORDS):
        return True
    file = _FILE_TEXT.search(body)
    written, seen = (body[:file.start()], body[file.start():]) if file else (body, "")
    return spoken_sum(written) or bool(seen and not _SHIFT.search(seen) and (is_receipt(seen) or spoken_sum(seen)))


def needs_work(row: Row) -> bool:
    """A task of the triage, a request a person wrote, or a problem seen on the photo.

    `needs_action` alone is trusted for a typed message only: the triage sets it on most photos.
    """
    body = URL.sub(" ", message_body(str(row.get("content") or "")))
    written, photo, _ = body.partition(_PHOTO_MARK)
    asked = not photo and (row.get("triage") or {}).get("needs_action") is True
    return (asked or _signalled(row, frozenset({"task"})) or _found(written, _REQUEST)
            or _found(f"{body}\n{_summaries(row)}", _PROBLEM))


async def operations(db: AsyncSession, ids: list[int]) -> set[int]:
    """Events tied to an operation of the owner's accounts."""
    refs = [str(ident) for ident in ids]
    found = {int(ref) for ref in await db.scalars(select(InboxItemRow.source_ref).where(
        InboxItemRow.source_kind == "event", InboxItemRow.source_ref.in_(refs), InboxItemRow.tx_id.is_not(None)))}
    connection = await db.connection()
    if await connection.run_sync(lambda c: inspect(c).has_table("fin_tx_links")):
        # A link rejected by the owner is not evidence.
        found.update(await db.scalars(text(
            "SELECT DISTINCT event_id FROM fin_tx_links WHERE kind <> 'receipt_rejected' AND event_id IN :ids"
        ).bindparams(bindparam("ids", expanding=True)), {"ids": ids}))
    return found


async def confirmed(db: AsyncSession, rows: list[Row], choices: Mapping[int, ProjectChoice]) -> dict[int, str]:
    """Confirmed ordinary reports of this page and their projects."""
    found = {row["id"]: row for row in rows if is_report(row, choices.get(row["id"]))}
    if not found:
        return {}
    tied = await operations(db, list(found))
    staff = {ident: str(row["meta"]["sender_id"]) for ident, row in found.items() if not _plain(row)}
    people = set((await db.execute(select(Member.project, Member.key).where(
        Member.kind == "person", Member.key.in_(sorted(set(staff.values())))))).tuples()) if staff else set()
    return {ident: str(choices[ident].project) for ident in found
            if ident not in tied and (ident not in staff or (choices[ident].project, staff[ident]) in people)}


async def keep_in_project(db: AsyncSession, row: Row, result: Row) -> bool:
    """Replace a "to finance" decision about an ordinary report. Otherwise the decision stays as it was."""
    choice = row.get("_project_choice")
    if (result.get("linked") or result.get("same") or (row.get("receipt") or {}).get("tx_id")
            or not choice or not await confirmed(db, [row], {row["id"]: choice})):
        return False
    result.update(route="memory", project=choice.project, own=False, question=None, project_rule=RULE,
                  reaction="memory")
    if audit := result.get("_dispatcher"):
        result["_dispatcher"] = {**audit, "reaction": "no_action"}
    return True
