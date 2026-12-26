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
from vera_shared.inbox.clarification import owner_answer
from vera_shared.inbox.policy import URL, ProjectChoice, named_project
from vera_shared.inbox.spoken_sums import is_receipt, spoken_sum
from vera_shared.ingest.envelope import message_body
from vera_shared.media_policy import RECOGNIZED_MEDIA_KINDS, classify_chat_kind
from vera_shared.money.amounts import MONEY
from vera_shared.projects.rules import is_owner
from vera_shared.projects.source_identity import is_sepay_sender

BUSINESS_PROJECTS = frozenset({"veranda"})
RULE = "business_report"
REASON = "Отчёт проекта сохранён как информация. В личные финансы не передаётся"
# Chats of people only. Bank letters come by mail, so mail is never an ordinary report.
_CHATS = frozenset({"telegram", "whatsapp", "zalo", "instagram", "slack"})
_QUIET_SIGNALS = frozenset({"news", "event"})
_MAX_TEXT = 4000  # the inbox reads this much, the rest of a longer message was not checked
_TAG = re.compile(r"(?<![\w.])@\w{3,}|tg://user", re.I)
_REQUEST = re.compile(
    r"[?？]|\b(?:прошу|просьба|нужн|надо\b|необходим|срочно|долж[ен]|требу|пожалуйста|сдела(?:й|ть)|провер(?:ь|ить)|"
    r"отправ(?:ь|ить)|пришл|подготовь|соглас|реши(?:ть|те)?\b|напомни|исправ|подтверд|"
    r"(?:оплати|заплати|верни|выплати|погаси|купи|закажи)(?:ть|те)?\b|вернуть\b|переведи(?:те)?\b|перевести\b|"
    r"vui lòng|urgent|please|need|action required|deadline|can you|could you|approve)", re.I)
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
_OWNER_NAME = re.compile(
    r"\b(?:дим(?:а|ы|е|у|ой|ою)|дмитр\w*|dima|dm[iy]tr\w*|владел(?:ец|ьц)\w*|собственник\w*|хозя[ие]\w*|босс\w*|"
    r"owner|boss|sếp)\b", re.I)
# Written to the owner about his own money.
_OWNER_MONEY = re.compile(
    r"\b(?:ваш\w*\s+(?:личн\w*\s+)?(?:сч[её]т|карт|ден|средств)|вам\s+(?:верн|перев|должн|отда|скин)|"
    r"(?:верн|перев|скин|отда)\w*\s+вам\b|вы\s+(?:\w*оплат|\w*плат|перев)|your (?:own )?(?:money|account|card|pocket))", re.I)
_DOUBT_SIGNALS = frozenset({"question", "anomaly", "security_alert"})
_PAID = re.compile(r"\b(?:(?<!не )(?:оплатил|оплачен|уплачен)|плат[её]ж|(?<!not )paid\b|payment|received)", re.I)
_BANK = re.compile(
    r"\b(?:банк|bank|p2p|реквизит|номер сч[её]та|account|iban|swift|"
    r"крипто|crypto|usdt|bybit|binance|wallet|кошел|ngân hàng|giao dịch|tài khoản)", re.I)
_PARTY = re.compile(r"\b(?:получател|отправител|beneficiary|recipient|sender)", re.I)  # also printed on a parcel
# The project's own papers: their totals are not a doubt.
_SHIFT = re.compile(
    r"\b(?:отч[её]т\w* (?:о|по|за) (?:\w+ )?смен|закрыти\w* смен|смена закрыта|кассов\w* смен|[zx]-отч[её]т|"
    r"shift report|end of day|sales report|гостев\w* сч[её]т|предч[её]к|guest (?:check|bill)|"
    r"(?:стол|table|bàn)\s*(?:№|no\.?|#|:)?\s*\d)", re.I)
_UNCLEAR = re.compile(r"неразборч|нечита|не вид|размыт|обрезан|частичн|unread|illegib|blur|unclear|cropped", re.I)
_FILE_TEXT = re.compile(r"^--- (?:attachment:|document|recognized|voice|audio)", re.M)
_SEEN = re.compile(r"^--- (?:attachment:|document|recognized)", re.M)  # a voice message is what the person said
_PHOTO_MARK = "\n--- recognized photo ---\n"
# Proof of a bank transfer, unlike a till receipt, a bill or a label. The description of the photo starts with its kind.
_SLIP = re.compile(
    r"\b(?:перев[её][лв]|перевод(?!\w*(?:\s*:|\s+(?:текст|надпис|с (?:вьет|англ)|на рус)))|перечисл|зачисл|"
    r"поступил\w*\s+(?:перев|плат|сред|ден|сумм)|выписк|плат[её]жн\w* (?:поруч|квитанц)|квитанц\w* об оплат|"
    r"банковск\w* (?:чек|квитанц)|p2p\b|transfer|payment (?:receipt|success|detail)|bank receipt|statement|"
    r"chuyển (?:khoản|tiền)|giao dịch|sao kê)", re.I)
_PAPER = re.compile(
    r"\b(?:кассов\w* чек|чек (?:магазин|касс)|товарн\w* чек|наклейк|накладн|delivery|waybill|till receipt|shop receipt|"
    r"vận đơn)|" + _SHIFT.pattern, re.I)
_KIND = 80
_DEPOSIT = re.compile(r"\b(?:депозит|пополнен|deposit|top.?up)", re.I)
_SIDE = r"\w*\s*[:—-]?\s+(?=\w)(?!сумм|итог|дата|банк|сч[её]т|amount|total|date|bank|account)(?P<name>[^,.;\n]{2,40})"
_SIDES = (re.compile(r"\b(?:отправител|плательщик|sender|payer|from\b|người (?:gửi|chuyển))" + _SIDE, re.I),
          re.compile(r"\b(?:получател|recipient|beneficiary|payee|to\b|người nhận)" + _SIDE, re.I))
_BUYER = re.compile(r"\b(?:покупател|плательщик|оплатил|buyer|payer|paid by|người mua)" + _SIDE, re.I)
_NO_NAME = re.compile(r"[?*…]|скрыт|не указ|не распозн|неизвест|сомнит|hidden|unknown|" + _UNCLEAR.pattern, re.I)
Row = dict[str, Any]


def _from_owner(row: Row, choice: ProjectChoice) -> bool:
    meta = row.get("meta") or {}
    # An answer that only names the project is not an instruction about money. An agent's answer is not his words.
    answer = str(owner_answer(row) or "")
    instructed = bool(answer) and named_project(answer)[0] != choice.project
    # The triage guesses the intent. A known sender who is not the owner outweighs it.
    intent = row.get("nature") == "my_intent" and not meta.get("sender_id")
    return bool(instructed or intent or is_owner(meta.get("sender_id"))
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


def is_report(row: Row, choice: ProjectChoice | None) -> bool:
    """An ordinary report by its own fields: every sign has to agree. `confirmed` also checks the database."""
    meta = row.get("meta") or {}
    return bool(choice is not None and choice.reason == "verified" and choice.project in BUSINESS_PROJECTS
                and row.get("source") in _CHATS and not is_sepay_sender(row.get("source"), meta)
                and not meta.get("notification") and not _from_owner(row, choice)
                and _plain(row))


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


def _written(row: Row) -> str:
    """What the person wrote or said, without the text recognized on a photo or in a file."""
    return _SEEN.split(URL.sub(" ", message_body(str(row.get("content") or ""))), maxsplit=1)[0]


def seen(row: Row) -> str:
    """What was recognized on a photo or in a file."""
    return "".join(_SEEN.split(URL.sub(" ", message_body(str(row.get("content") or ""))), maxsplit=1)[1:])


def not_recognized(row: Row) -> bool:
    """A photo, a voice message or a file without its text, or a message that is only a placeholder like "[photo]"."""
    meta, body = row.get("meta") or {}, message_body(str(row.get("content") or "")).strip()
    kind = meta.get("media_kind")
    if kind not in RECOGNIZED_MEDIA_KINDS | {"document"} and (kind or not re.fullmatch(r"\[[^\]]*\]", body)):
        return False
    file = _FILE_TEXT.search(body)
    return meta.get("media_recognition") == "failed" or not (file and body[file.end():].partition("\n")[2].strip())


def owner_payment(body: str) -> bool:
    """Recognized text shows money to or from the owner by name, his purchase, or a transfer with a side that cannot be read."""
    if _OWNER_NAME.search(body) and _found(body, _PAYOUT, _TRANSFER, _DEPOSIT):
        return True
    if any(_OWNER_NAME.search(buyer["name"]) for buyer in _BUYER.finditer(body)):
        return True
    return bool(_SLIP.search(body) and not _PAPER.search(body[:_KIND]) and not all(
        any(not _NO_NAME.search(side["name"]) for side in pattern.finditer(body)) for pattern in _SIDES))


def for_owner(row: Row) -> bool:
    """A staff member tags or names the owner, or writes about the owner's own money."""
    return _found(_written(row), _TAG, _OWNER_NAME, _OWNER_MONEY)


def needs_work(row: Row) -> bool:
    """A task of the triage, a request a person wrote, or a problem seen on the photo.

    `needs_action` alone is trusted for a typed message only: the triage sets it on most photos.
    In the staff report chat (`staff`) only the written words count. Staff's own money is a debt of the project.
    """
    if row.get("staff"):
        return _found(_written(row), _REQUEST, _PROBLEM, _OWN_MONEY)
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


def _in_staff_chat(row: Row, choice: ProjectChoice | None) -> bool:
    """A person writes in a group that is itself listed for a business project. An owner's answer is not enough."""
    meta = row.get("meta") or {}
    kind = meta.get("chat_kind") or classify_chat_kind(str(meta.get("chat_type")), bool(meta.get("is_supergroup")))
    return bool(choice is not None and choice.reason == "verified" and choice.project in BUSINESS_PROJECTS
                and f"chat:{choice.project}" in choice.evidence and row.get("source") == "telegram" and kind == "group"
                and meta.get("sender_id") and not str(meta.get("sender_username") or "").casefold().endswith("bot")
                and not is_sepay_sender("telegram", meta) and not meta.get("notification") and not _from_owner(row, choice))


async def staff_messages(db: AsyncSession, rows: list[Row], choices: Mapping[int, ProjectChoice]) -> set[int]:
    """Messages of the staff report chat: the group and the sender are listed for the same business project."""
    senders = {row["id"]: str(row["meta"]["sender_id"]) for row in rows if _in_staff_chat(row, choices.get(row["id"]))}
    if not senders:
        return set()
    people = set((await db.execute(select(Member.project, Member.key).where(
        Member.kind == "person", Member.key.in_(sorted(set(senders.values())))))).tuples())
    return {ident for ident, sender in senders.items() if (choices[ident].project, sender) in people}


async def confirmed(db: AsyncSession, rows: list[Row], choices: Mapping[int, ProjectChoice]) -> dict[int, str]:
    """Confirmed ordinary reports of this page and their projects.

    Staff messages are not here: the Financier settles them by code, so a later statement can reopen them.
    """
    found = [row for row in rows if is_report(row, choices.get(row["id"]))]
    if not found:
        return {}
    other = await operations(db, [row["id"] for row in found]) | await staff_messages(db, found, choices)
    return {row["id"]: str(choices[row["id"]].project) for row in found if row["id"] not in other}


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
