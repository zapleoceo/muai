"""Bounded, source-derived alarm explanations. Never copy a message, code, address or model prose."""
from __future__ import annotations

import re
from dataclasses import dataclass
from email.utils import parseaddr

from vera_shared.inbox.contracts import Row
from vera_shared.inbox.receipt_text import brief
from vera_shared.inbox.runtime_rapid.security import SENDERS
from vera_shared.ingest.envelope import parse_content
from vera_shared.login_codes import code_digits

_WITHDRAWAL = re.compile(
    r"^(?:\[[^\]]{1,30}\]\s*)?(?:запрос на вывод(?: средств)?|withdrawal request)\s*$", re.I,
)
_AMOUNT = re.compile(
    r"(?:сумма вывода|withdrawal amount)\s*:\s*(\d{1,9}(?:[.,]\d{1,8})?)\s*"
    r"(USDT|USDC|BTC|ETH|USD|EUR|VND)\b", re.I,
)
_CATEGORIES = (
    (re.compile(r"вывод|withdraw|несанкционированное списание|unauthorized (?:payment|charge)", re.I),
     "Сообщение о возможной операции с деньгами."),
    (re.compile(r"взлом|краж[аеу] парол|unauthorized access|account compromised|hacked|новый вход", re.I),
     "Сообщение о возможном несанкционированном доступе к аккаунту."),
    (re.compile(r"фишинг|мошеннич|phishing|scam|malware|вредонос", re.I),
     "Сообщение с признаками мошенничества или вредоносного содержимого."),
    (re.compile(r"угрожа|угроз|threat|насили|вымага|extort", re.I),
     "Сообщение о возможной непосредственной угрозе."),
)


@dataclass(frozen=True)
class AlarmContext:
    system: str | None
    action: str | None
    description: str


def _verified_exchange(row: Row) -> str | None:
    if row.get("source") != "gmail":
        return None
    meta = row.get("meta") or {}
    _, address = parseaddr(str(meta.get("from") or ""))
    domain = address.rpartition("@")[2].casefold()
    verified = meta.get("sender_verified")
    if not isinstance(verified, str):
        return None
    verified = verified.casefold()
    return next((name for host, name in SENDERS.items()
                 if (domain == host or domain.endswith("." + host))
                 and (verified == host or verified.endswith("." + host))), None)


def describe_alarm(row: Row, result: Row) -> AlarmContext:
    """Keep verified structured security facts; use safe categories for ambiguous other messages."""
    mark = result.get("security") or {}
    if mark.get("system") and mark.get("action"):
        return AlarmContext(mark["system"], mark["action"],
                            "Уведомление о событии безопасности. Проверьте, ожидаемо ли оно.")
    parsed = parse_content(row.get("content"))
    meta = row.get("meta") or {}
    subject = str(meta.get("subject") or parsed.headers.get("Subject") or "")
    system = _verified_exchange(row)
    if system and _WITHDRAWAL.fullmatch(subject.strip()):
        amounts = {(amount.replace(",", "."), currency.upper()) for amount, currency in _AMOUNT.findall(parsed.body)}
        detail = "Запрошен вывод средств; это не подтверждение исполнения."
        if len(amounts) == 1:
            amount, currency = amounts.pop()
            detail = f"Сумма: {amount} {currency}. " + detail
        return AlarmContext(system, "withdrawal_requested", detail)
    text = subject + "\n" + parsed.body
    category = next((label for pattern, label in _CATEGORIES if pattern.search(text)), None)
    return AlarmContext(None, None, (category or "Диспетчер выделил возможную угрозу.") + " Требуется проверка.")


# A request to get in touch, not a report of a call: imperative, "will you", or an infinitive after a
# word of asking in the same sentence.
_CALL_REQUEST = re.compile(
    r"\b(?:(?:пере|по)звони(?:те|шь)?|набери(?:те)?|набер[её](?:шь|те)|call me|ring me"
    r"|(?:с?може(?:шь|те)|прошу|просьба|нужно|надо|пожалуйста)\b[^.!?\n]{0,40}?"
    r"\b(?:(?:пере|по)звонить|набрать))\b", re.I)
_URGENT_KINDS = (
    (_CALL_REQUEST,
     "Собеседник просит связаться.", "Проверьте, кому нужно перезвонить."),
    (re.compile(r"прорвало|затоп|пожар|авари|\bflood\b|\bfire\b", re.I),
     "Сообщение о возможной аварийной ситуации.", "Проверьте ситуацию по исходному сообщению."),
    (re.compile(r"\b(?:(?:пред|до|не|пере|пост)?оплат\w*|проплат\w*|payments?|invoices?|"
                r"сч[её]т(?:а|у|ом|е|ы|ов|ам|ами|ах)?)\b", re.I),
     "Сообщение об оплате или счёте.", "Проверьте условия и срок, если требуется действие."),
    (re.compile(r"отключ|приостанов|suspend|disconnect", re.I),
     "Сообщение о возможном отключении.", "Проверьте, какой сервис затронут и что требуется."),
)


def describe_urgent(row: Row, result: Row) -> AlarmContext:
    """Concrete safe subject/category and next action; never copy arbitrary body or model prose."""
    meta = row.get("meta") or {}
    subject = str(meta.get("subject") or "")
    text = subject + "\n" + parse_content(row.get("content")).body
    category, action = next(((label, step) for pattern, label, step in _URGENT_KINDS if pattern.search(text)),
                            ("Поступило сообщение, требующее внимания.", "Проверьте исходное сообщение."))
    reaction = result.get("_notice_reaction", (result.get("_dispatcher") or {}).get("reaction"))
    if reaction == "reply_needed" and category.startswith("Поступило"):
        category, action = "Собеседник ждёт ответа.", "Откройте сообщение и ответьте, если нужно."
    # brief rejects addresses, URLs, long identifiers and quotes; never use a raw email body.
    if (row.get("source") == "gmail" and 0 < len(subject) <= 160
            and not re.search(r"\d", subject) and not code_digits(text) and (gist := brief(subject))):
        category = f"Тема письма: {gist}."
    if reaction == "to_finance" and result.get("_notice_decision") == "memory":
        action = "Передано Финансисту. Откройте событие, если операция вам неизвестна."
    elif reaction == "assign" and result.get("_notice_decision") == "action":
        action = "Офис проверяет событие; подробности в карточке."
    elif reaction == "needs_owner":
        action = "Проверьте событие: нужно уточнить, как поступить."
    return AlarmContext(None, None, f"{category} Что сделать: {action}"[:240])
