"""Pure rule: may a letter be marked read after its saved decision. Any doubt means no."""
from __future__ import annotations

import re
from datetime import date, timedelta

from vera_shared.inbox.read_policy import Row, visible, work
from vera_shared.inbox.runtime_rapid import security
from vera_shared.inbox.runtime_rapid.ci import ci_notice
from vera_shared.inbox.triage_safety import SENSITIVE_TEXT as _SENSITIVE
from vera_shared.inbox.triage_safety import SENSITIVE_TOPICS as _TOPICS
from vera_shared.inbox.triage_safety import URL as _URL
from vera_shared.inbox.triage_safety import sensitive as sensitive
from vera_shared.money.amounts import MONEY, parse_money
from vera_shared.timeutil import utc_naive_now

_LOW = 50
_HIGHEST = 100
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
_PROVIDER_DONE = re.compile(
    r"(?:interbank|wi(?:n)?thin BIDV) transfer receipt|"
    r"your Meta ads receipt(?: \(Account ID: [A-Za-z0-9_-]+\))?|"
    r"your (?P<opencode>OpenCode) receipt(?: #\d+)?|"
    r"\[Bybit\]\s*your auto cashback have been successfully redeemed!?|"
    r"\[Bybit\]\s*внутренний перевод отправлен", re.I)
# The bank's own completed-transfer notice, matched in full, and the domain Gmail verified for its sender.
_BANK_RECEIPT = re.compile(r"(?:interbank|wi(?:n)?thin BIDV) transfer receipt", re.I)
_BANK_DOMAIN = "bidv.com.vn"
# A topic that keeps even a verified bank receipt: documents, debts, visas, sign-in, codes, security.
_BANK_TOPICS_HELD = _TOPICS - _MONEY_TOPIC
_BANK_TOPIC_WORDS = re.compile(
    r"безопас|security|вход|login|log.?in|sign.?in|код(?:ы|ов)?\b|\bcode\b|\botp\b|парол|password|2fa|доступ|"
    r"документ|document|виза|visa|должник", re.I)
_BANK_STATUS = re.compile(
    r"\b(?:transaction\s+status|trạng\s+thái\s+giao\s+dịch)[ \t]*[:：][ \t]*([^\r\n]*)", re.I)
_BANK_COMPLETED = frozenset({"success", "successful", "completed", "thành công", "hoàn tất"})
_BANK_ACTION = re.compile(
    r"\b(?:transaction|transfer|payment)\s+(?:is|was|has\s+been)\s+"
    r"(?:disputed|failed|reversed|declined|cancelled|canceled|pending)\b|"
    r"\b(?:please|kindly)\s+(?:confirm|verify|approve|authori[sz]e|complete)\s+"
    r"(?:(?:this|the|your)\s+)?(?:transaction|transfer|payment)\b|"
    r"\b(?:перевод|операци[яю]|плат[её]ж)\s+(?:оспорен\w*|отклон[её]н\w*|отмен[её]н\w*)\b|"
    r"\bподтвердите\s+(?:этот\s+|эту\s+)?(?:перевод|операцию|плат[её]ж)\b|"
    r"\bgiao\s+dịch\s+(?:(?:đã|bị)\s+)*(?:bị\s+từ\s+chối|từ\s+chối|bị\s+hủy|hủy|tranh\s+chấp)\b|"
    r"\bvui\s+lòng\s+xác\s+nhận\s+giao\s+dịch\b", re.I)
_BANK_LABEL = re.compile(
    r"(?P<principal>\btransaction\s+amount\b|\bsố\s+tiền\s+giao\s+dịch\b)"
    r"|(?P<fee>\btransaction\s+fee\b|\bphí\s+giao\s+dịch\b)"
    r"|(?P<recipient>\bcredit\s+amount\b|\bsố\s+tiền\s+ghi\s+có\b)", re.I)
_BANK_ZONE_HOURS = 7  # The bank dates its letters in Vietnam time.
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


def _past_event(signal: object) -> bool:
    if not isinstance(signal, dict) or signal.get("type") != "event":
        return False
    try:
        when = date.fromisoformat(str(signal.get("date"))[:10])
    except ValueError:
        return False
    return when <= (utc_naive_now() + timedelta(hours=_BANK_ZONE_HOURS)).date()


def _equal_amounts(content: str) -> bool:
    """The transferred and the credited amount are both labelled and equal; a fee is set aside."""
    matches = list(MONEY.finditer(content))
    found: dict[str, tuple[str, object]] = {}
    for i, match in enumerate(matches):
        start = matches[i - 1].end() if i else 0
        labels = list(_BANK_LABEL.finditer(content, max(start, match.start() - 220), match.start()))
        kind = labels[-1].lastgroup if labels else None
        if kind is None:
            return False
        if kind == "fee":
            continue  # A zero fee is not a parsable amount, and a fee never counts.
        amount = parse_money(match)
        if amount is None or kind in found:
            return False
        found[kind] = amount
    return set(found) == {"principal", "recipient"} and found["principal"] == found["recipient"]


def _high_bank_receipt(row: Row, subject: str) -> bool:
    """A finished transfer notice of the verified bank, whatever importance the triage gave it.

    The triage rates a real receipt high (50-100), so importance cannot be the test. Instead every
    sign must hold: the full bank subject, the sender domain Gmail verified, no action wanted, only
    past-dated event signals, equal transferred and credited amounts, and no held topic. A harmless
    extra topic (the project, a bar) does not matter; documents, debts, visas, sign-in, codes and
    security do.
    """
    triage, importance = row["triage"], row.get("importance")
    signals, topics = triage.get("signals"), triage.get("topics")
    if not (type(importance) is int and _LOW <= importance <= _HIGHEST) or triage.get("needs_action") is not False:
        return False
    if not isinstance(signals, list) or not isinstance(topics, list) or not signals:
        return False
    names = {str(t).casefold() for t in topics}
    content = str(row.get("content") or "")
    return (bool(_BANK_RECEIPT.fullmatch(subject.strip()))
            and str(row["meta"].get("sender_verified") or "").casefold() == _BANK_DOMAIN
            and all(_past_event(s) for s in signals)
            and not names & _BANK_TOPICS_HELD
            and not any(_BANK_TOPIC_WORDS.search(n) for n in names)
            and not any(pattern.search(subject) for pattern, _ in security.SUBJECTS)
            and bool(statuses := _BANK_STATUS.findall(content))
            and all(status.strip().casefold() in _BANK_COMPLETED for status in statuses)
            and not _BANK_ACTION.search(content)
            and _equal_amounts(content))


def _unimportant(row: Row) -> bool:
    """Any letter the triage rated low, without a request, an anomaly, money or sign-in in it.

    A receipt of a successful operation (transfer, payment, cashback, ad receipt) is the one money
    letter admitted: its money topic and wording do not keep it, every other condition holds.
    """
    meta, triage = row["meta"], row["triage"]
    signals, topics = triage.get("signals"), triage.get("topics")
    if not isinstance(signals, list) or not isinstance(topics, list) or not row.get("content"):
        return False
    original_subject = str(meta["subject"])
    importance = row.get("importance")
    if _high_bank_receipt(row, original_subject):
        return True
    # Footers of every mailing speak of passwords, prices and terms.
    subject = _URL.sub(" ", original_subject)
    kept =_TOPICS & {str(t).casefold() for t in topics}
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
    return bool(failed_run) or _unimportant(row)
