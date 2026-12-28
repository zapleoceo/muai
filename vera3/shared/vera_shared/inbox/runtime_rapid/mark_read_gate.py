"""Pure rule: may a letter be marked read after its saved decision. Any doubt means no."""
from __future__ import annotations

import re
from datetime import date, datetime
from email.utils import getaddresses

from vera_shared.inbox.read_policy import Row, visible, work
from vera_shared.inbox.runtime_rapid import security
from vera_shared.inbox.runtime_rapid.ci import ci_notice
from vera_shared.inbox.triage_safety import SENSITIVE_TEXT as _SENSITIVE
from vera_shared.inbox.triage_safety import SENSITIVE_TOPICS as _TOPICS
from vera_shared.inbox.triage_safety import URL as _URL
from vera_shared.inbox.triage_safety import sensitive as sensitive
from vera_shared.ingest.envelope import parse_content
from vera_shared.login_codes import holds_code
from vera_shared.money.amounts import MONEY, parse_money
from vera_shared.office.mail_intake import trust
from vera_shared.timeutil import owner_local, utc_naive_now

_LOW = 50
# Below this the triage calls a letter trivial: a money or documents topic (a report, a cashback, a job
# advert) no longer keeps it. Card operations and access notices sit above it.
_TRIVIAL = 30
_MONEY_TOPIC = frozenset({"финансы"})
# Only these money words may be ignored after a positive receipt match. Reuse the shared
# sensitive guard for every remaining term, including fraud, security, deadlines and bills.
_RECEIPT_WORDS = re.compile(
    r"[$€₫₽₴]|\b(?:receipts?|payments?|transfer|cash.?back|к[еэ]ш.?бэк\w*|квитанц\w*|"
    r"чек|оплат\w*|плат[её]ж\w*|перевод)\b", re.I)
_DONE = re.compile(
    r"\b(?:your|payment|transaction|purchase|order) receipt\b|^receipt(?:$|[: -]| from\b| for\b)|"
    r"\b(?:transfer|payment)\s+(?:was\s+)?(?:successful|completed?|confirmed|sent|received)\b|"
    r"\bsuccessfully (?:paid|transferred)\b|"
    r"\bcash.?back\s+(?:was\s+)?(?:received|credited|earned)\b|"
    r"\b(?:received|credited|earned)\s+(?:your\s+)?cash.?back\b|"
    r"^\s*(?:квитанц\w*|чек)\b(?:$|[: -])|"
    r"\b(?:перевод|оплата|плат[её]ж)\s+(?:выполнен\w*|успешн\w*|прошл\w*|получен\w*|заверш[её]н\w*)\b|"
    r"\b(?:получил\w*|начислен\w*)\s+к[еэ]ш.?бэк\w*\b|"
    r"\bк[еэ]ш.?бэк\w*\s+(?:получен\w*|начислен\w*)\b", re.I)
# Known completed-receipt subject formats, matched in full: no arbitrary merchant words or suffixes.
_BANK_TRANSFER = r"(?:interbank|wi(?:n)?thin BIDV) transfer receipt"
_PROVIDER_DONE = re.compile(
    _BANK_TRANSFER + r"|"
    r"your Meta ads receipt(?: \(Account ID: [A-Za-z0-9_-]+\))?|"
    r"your (?P<opencode>OpenCode) receipt(?: #\d+)?|"
    r"\[Bybit\]\s*your auto cashback have been successfully redeemed!?|"
    r"\[Bybit\]\s*внутренний перевод отправлен", re.I)
# Extra request, failure, negation and unresolved-operation words not covered by the common guard.
_UNSAFE = re.compile(
    r"[?？]|fail|declin|reject|refus|denied|unsuccess|unable|error|problem|cancel|reverse|refund|dispute|chargeback|"
    r"invoice|bill\b|due\b|overdue|unpaid|debt|expir|renew|subscription|trial|"
    r"verif|confirm your|code\b|otp|password|security|sign.?in|log.?in|device|access|2fa|"
    r"document|visa|passport|tax|contract|"
    r"\b(?:please|request\w*|requir\w*|provide|send|claim|submit|upload|must|need\w*|not|no|"
    r"pending|hold|held|scheduled|await\w*|review|suspicious|fraud\w*|unauthori[sz]ed|unusual|"
    r"unrecognized|blocked|lock\w*|deadline|before|urgent|confirm|missing|unavailable|invalid|incomplete|reminder|tomorrow)\b|"
    r"отказ|отклон|не удалось|неуспеш|не прошл|ошибк|проблем|отмен|возврат|"
    r"счёт|счет|долг|задолж|просроч|истека|продл|подписк|"
    r"код\b|парол|вход|устройств|доступ|безопасн|подтверд|документ|виза|визы|паспорт|налог|договор|контракт|штраф|"
    r"\b(?:не|нет|прошу|пожалуйста|нуж\w*|надо|треб\w*|запрос\w*|пришл\w*|предостав\w*|"
    r"отправь\w*|оплатить|оплатите|перевести|переведи\w*|ожида\w*|провер\w*|мошенн\w*|несанкционир\w*|необычн\w*|"
    r"заблок\w*|блокиров\w*|приостанов\w*|заморож\w*|срок\w*|срочно|завтра|напоминан\w*)\b", re.I)
# Saves a letter to a project without asking the model: a routing rule, not a doubt.
_ROUTING_RULES = ("veranda_mail",)
_QUIET_REACTIONS = ("memory", "noise", "news", "notice", "no_action", "ci")
OPEN = ("task_id", "question", "review", "clarification", "fallback", "handover", "pm_preparing",
        "answer_unresolved", "security", "project_rule", "low_confidence")
# "Run failed: workflow - branch (sha)". A title written by a person ends with "(Issue #N)" and the like.
RUN_SUBJECT = re.compile(r"\[[^\]]+\] (?:PR )?[Rr]un failed(?: at startup)?: .+ - .+ \([0-9a-f]{7}\)")


def _final(receipt: Row) -> bool:
    reaction = receipt.get("dispatcher_reaction")
    return (receipt.get("decision") in ("memory", "noise")
            and reaction in (None, "no_action", "spam")
            # The owner closed a reply prompt, not the source letter. A queued mark-read
            # preparation must not interpret that narrower decision as permission.
            and "reply_dismissal" not in receipt
            # A routine letter the agent wanted to ask about is closed without a question.
            and (receipt.get("reaction") in _QUIET_REACTIONS
                 or receipt.get("reaction") == "ask" and reaction == "no_action")
            and not any(receipt.get(key) for key in OPEN
                        if not (key == "project_rule" and receipt.get(key) in _ROUTING_RULES)))


def _low(value: object) -> bool:
    return type(value) is int and 0 <= value < _LOW


def _receipt(subject: str) -> bool:
    """The subject names a finished, successful operation and nothing that wants the owner."""
    subject = subject.strip()
    known = _PROVIDER_DONE.fullmatch(subject)
    if known and known.group("opencode"):
        # The existing code-word guard means verification codes, not this exact receipt brand.
        subject = subject[:known.start("opencode")] + subject[known.end("opencode"):]
    return (bool(known or _DONE.search(subject)) and not _UNSAFE.search(subject)
            and not _SENSITIVE.search(_RECEIPT_WORDS.sub(" ", subject)))


# The high-importance exception accepts only the official completed BIDV transfer format.
_BANK_SENDER = "bidv.com.vn"
_BANK_REFERENCE = re.compile(r"\breference\s+number\s*:?\s*(?=[a-z0-9_-]{0,63}\d)[a-z0-9_-]{5,64}\b", re.I)
_BANK_ACCOUNT = re.compile(r"\bdebit\s+account\b|\btài\s+khoản\s+ghi\s+nợ\b", re.I)
_BANK_PRINCIPAL = re.compile(r"\btransaction\s+amount\b|\bsố\s+tiền\s+giao\s+dịch\b", re.I)
_BANK_CREDIT = re.compile(r"\bcredit\s+amount\b|\bsố\s+tiền\s+ghi\s+có\b", re.I)
_BANK_RISK = re.compile(
    r"không\s+thành\s+công|unsuccess|not\s+successful|payment failed|"
    r"declin|not received|not completed|on hold|refund|reverse|pending review|action required|payment due|"
    r"unauthori[sz]ed|fraud|suspicious|new device|new (?:login|sign.?in)|withdrawal request|"
    r"password (?:changed|reset)|security alert|access granted|"
    r"(?:please|must) (?:verify|confirm|pay|send)|"
    r"подозрительн|мошенн|несанкционир|не удалось|не получен|не выполнен|отклон[её]н|"
    r"требуется действие|подтвердите|ожидает проверк|новый вход|новое устройство|запрос на вывод|"
    r"пароль измен|сброс парол|выдан доступ|"
    r"lừa đảo|đáng ngờ|yêu cầu xác nhận|зарплат|заработн|оклад|salary|payroll|\bwages?\b|lương", re.I)


def _bank_body(body: str) -> bool:
    """The authenticated template must still look like a completed transfer, not an empty subject."""
    principal, credit = _BANK_PRINCIPAL.search(body), _BANK_CREDIT.search(body)
    if (not principal or not credit or principal.end() >= credit.start()
            or not _BANK_REFERENCE.search(body, 0, principal.start())
            or not _BANK_ACCOUNT.search(body, 0, principal.start())):
        return False
    amount = MONEY.search(body, principal.end(), min(credit.start(), principal.end() + 220))
    credited = MONEY.search(body, credit.end(), min(len(body), credit.end() + 220))
    return bool(amount and credited and parse_money(amount) is not None
                and parse_money(amount) == parse_money(credited))


def _historical_event_date(value: object) -> bool:
    if value is None:
        return True
    if not isinstance(value, str):
        return False
    try:
        day = date.fromisoformat(value) if len(value) == 10 else datetime.fromisoformat(value).date()
        return day <= owner_local(utc_naive_now()).date()
    except ValueError:
        return False


def _high_bank_receipt(row: Row, receipt: Row) -> bool:
    """A valuable memory is not necessarily an action. Never relax the general low-score gate."""
    importance, meta, triage = row.get("importance"), row["meta"], row["triage"]
    if (type(importance) is not int or not _LOW <= importance <= 100
            or not trust.trusted_mailbox(row.get("account")) or row.get("nature") != "world_event"
            or receipt.get("dispatcher_reaction") != "no_action" or receipt.get("urgent")
            or receipt.get("agent_instruction") or row.get("owner_answer")
            or triage.get("needs_action") is not False):
        return False
    subject = str(meta["subject"]).strip()
    senders = getaddresses([str(meta.get("from") or "")])
    if (not re.fullmatch(_BANK_TRANSFER, subject, re.I) or not _receipt(subject)
            or meta.get("sender_verified") != _BANK_SENDER or len(senders) != 1
            or senders[0][1].rpartition("@")[2].casefold() != _BANK_SENDER):
        return False
    topics, signals = triage.get("topics"), triage.get("signals")
    if (not isinstance(topics, list) or not isinstance(signals, list) or not signals
            or not all(isinstance(topic, str) for topic in topics)):
        return False
    # A spurious salary tag on a transfer is possible; the message and the model's summary
    # must not actually mention salary or other action. Every other sensitive topic stays protected.
    topics = {topic.casefold() for topic in topics}
    if "финансы" not in topics or not topics <= {"финансы", "зарплата"}:
        return False
    if not all(isinstance(signal, dict) and signal.get("type") in ("news", "event")
               and _historical_event_date(signal.get("date")) for signal in signals):
        return False
    body = parse_content(row.get("content")).body
    words = "\n".join((subject, body, *(str(signal.get("summary") or "") for signal in signals)))
    return _bank_body(body) and not _BANK_RISK.search(words) and not holds_code(words)


def _unimportant(row: Row) -> bool:
    """Any letter the triage rated low, without a request, an anomaly, money or sign-in in it.

    A receipt of a successful operation (transfer, payment, cashback, ad receipt) is the one money
    letter admitted: its money topic and wording do not keep it, every other condition holds.
    """
    meta, triage = row["meta"], row["triage"]
    signals, topics = triage.get("signals"), triage.get("topics")
    if not isinstance(signals, list) or not isinstance(topics, list) or not row.get("content"):
        return False
    # Footers of every mailing speak of passwords, prices and terms.
    subject = _URL.sub(" ", str(meta["subject"]))
    importance = row.get("importance")
    kept = _TOPICS & {str(t).casefold() for t in topics}
    receipt = _receipt(subject)
    if _RECEIPT_WORDS.search(subject) and not receipt:
        return False  # A financial-looking subject is not a completed receipt just because triage rated it trivial.
    return (_low(importance)
            and triage.get("needs_action") is False
            and all(isinstance(s, dict) and s.get("type") in ("news", "offer", "event")
                    for s in signals)
            and (not receipt or kept <= _MONEY_TOPIC)
            and (importance < _TRIVIAL or not kept or receipt)
            and not any(pattern.search(subject) for pattern, _ in security.SUBJECTS)
            and (receipt or not _SENSITIVE.search(subject)))


def may_mark_read(row: Row, receipt: Row | None) -> bool:
    """True for an incoming Gmail letter the triage has finally found unimportant."""
    meta = row.get("meta")
    if (row.get("source") != "gmail" or row.get("status") != "done" or not receipt
            or not meta or not row.get("triage") or not meta.get("subject")
            or meta.get("direction") != "received" or meta.get("attachment_names")
            or not _final(receipt)):
        return False
    # A link to somebody's page is not the owner's work.
    plain = {**row, "content": _URL.sub(" ", str(row.get("content") or ""))}
    if not visible(plain) or work(plain, set()):
        return False
    # A failed run is nobody's letter. One the Office has checked is admitted by mark_read_ci.
    failed_run = ci_notice(row) and RUN_SUBJECT.fullmatch(str(meta["subject"]).strip())
    return bool(failed_run) or _unimportant(row) or _high_bank_receipt(row, receipt)
