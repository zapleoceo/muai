"""Pure first-triage checks for quiet and sensitive inbox inputs."""
from __future__ import annotations

import re
from email.utils import parseaddr

from vera_shared.inbox.contracts import Row
from vera_shared.inbox.work_hints import signals
from vera_shared.knowledge.sift import SERVICE_SENDER

_KINDS = ("notification", "digest", "summary", "service")
_BOT = ("is_bot", "sender_is_bot")


def _on(value: object) -> bool:
    return value is True or str(value).lower() == "true"


def is_automated(row: Row) -> bool:
    """Only an explicit mark of the source counts. Everything else may be a live person."""
    meta = row.get("meta") or {}
    if meta.get("author_role") == "self":
        return False
    if any(_on(meta.get(flag)) for flag in _BOT) or (
            row.get("source") == "telegram" and str(meta.get("sender_username") or "").casefold().endswith("bot")):
        return True
    if meta.get("in_reply_to") or meta.get("reply_to_msg_id"):
        # An answer in a mailing list, a channel or a tracker is written by a person, maybe to the owner.
        return False
    if meta.get("bulk") or meta.get("kind") in _KINDS or _on(meta.get("notification")):
        return True
    if row.get("source") == "gmail":
        return SERVICE_SENDER.search(parseaddr(str(meta.get("from") or ""))[1]) is not None
    return row.get("source") == "telegram" and meta.get("chat_kind") == "channel"


_REQUEST = re.compile(
    r"[?？]|\b(?:прошу|нужно|надо|срочно|должен|требуется|пожалуйста|сдела|проверь|проверить|"
    r"отправ|пришл|подготов|согласу|реши|напомни|исправ|оплат|перевед|срок|подтверд|"
    r"urgent|please|action required|deadline|can you|could you|due\b)", re.I)


def important(row: Row) -> bool:
    return bool((row.get("triage") or {}).get("needs_action") is True
                or row.get("nature") == "my_intent" or (row.get("importance") or 0) >= 70
                or row.get("source") in {"voice_command", "manual", "vera_chat"}
                or any(s.get("type") in {"task", "anomaly", "question"} for s in signals(row)))


def is_request(row: Row) -> bool:
    """The words ask for something: a question, a request or a term."""
    return bool(_REQUEST.search(f"{(row.get('meta') or {}).get('subject') or ''} {row.get('content') or ''}"))


def is_simple(row: Row) -> bool:
    """Triaged, unimportant, without a request, a task or a dated fact."""
    triage = row.get("triage") or {}
    return (row.get("status") == "done" and triage.get("needs_action") is False
            and not important(row) and (row.get("importance") or 0) < 50
            and all(s.get("type") in {"news", "offer", "event"} and not s.get("date") for s in signals(row))
            and not is_request(row))


# Money and documents are read by the owner.
SENSITIVE_TOPICS = frozenset({"финансы", "должники", "зарплата", "документы", "виза"})
URL = re.compile(r"https?://\S+", re.I)
# A security notice uses the first matching subject pattern.
SECURITY_SUBJECTS = (
    (re.compile(r"api.{0,30}(?:creat|создан)", re.IGNORECASE), "api_key_created"),
    (re.compile(r"api.{0,30}(?:chang|modif|updat|измен|обнов)", re.IGNORECASE), "api_settings_changed"),
    (re.compile(r"whitelist|белый список", re.IGNORECASE), "withdrawal_whitelist_changed"),
    (re.compile(r"new (?:device|login|sign.?in)|новое устройство|новый вход", re.IGNORECASE), "login_new_device"),
    (re.compile(r"password (?:chang|reset)|пароль.{0,20}измен", re.IGNORECASE), "password_changed"),
    (re.compile(r"(?:2fa|two.factor|authenticator).{0,30}(?:chang|disabl|enabl|измен)", re.IGNORECASE),
     "two_factor_changed"),
)
SENSITIVE_TEXT = re.compile(
    r"[$€₫₽₴]|оплат|плат[её]ж|сч[её]т|квитанц|чек\b|списан|задолж|долг|тариф|invoice|payment|receipt|billing|"
    r"charged|subscription|refund|"
    r"безопасност|парол|код\b|вход[ае]?\b|войти|подозрительн|взлом|security|password|"
    r"sign(?:ed)?.?in|log(?:ged)?.?in|verification|one.time|\bcode\b|\botp\b|2fa|"
    r"договор|контракт|документ|виза|паспорт|налог|штраф|истека|до \d{1,2}[ ./]|"
    r"contract|agreement|document|visa|passport|\btax|expir|until|renew", re.I)


def sensitive(row: Row) -> bool:
    """Money, documents, dates or sign-in in the subject, the text or the topics of an input of any source."""
    text = URL.sub(" ", f"{(row.get('meta') or {}).get('subject') or ''} {row.get('content') or ''}")
    topics = (row.get("triage") or {}).get("topics") or []
    return bool(SENSITIVE_TEXT.search(text) or SENSITIVE_TOPICS & {str(topic).casefold() for topic in topics}
                or any(pattern.search(text) for pattern, _ in SECURITY_SUBJECTS))
