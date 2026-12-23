"""Детерминированный отсев перед разбором фактов: шум, повторы, реклама и служебное — без модели.

Модель получает только значимое и сложное (`needs_model`), остальное либо разбирается
правилами, либо пропускается с причиной для пульта.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field

from vera_shared.ingest_policy import is_ignored_chat, is_ignored_sender

_ACK = re.compile(
    r"^(?:(?:ок|окей|ok|okay|да|нет|ага|угу|спасибо|спс|thanks|thx|понял|поняла|принято|\+|👍|👌|🙏|❤️)[\s,!.)]*)+$",
    re.IGNORECASE)
_NO_LETTERS = re.compile(r"^[\W\d_]*$")
_SERVICE_SENDER = re.compile(r"(^|[._-])(no-?reply|do-?not-?reply|notifications?|mailer-daemon|bounce)([._@-]|$)",
                             re.IGNORECASE)
_PROMO = re.compile(r"(unsubscribe|отписаться|от рассылки|промокод|скидк[аиу]\s+\d+\s*%|sale\s+\d+\s*%)",
                    re.IGNORECASE)
_DECISION = re.compile(r"(решил[аи]?|договорил[иа]сь|утвержд|согласован|отказал[иа]?сь|decided|agreed|approved)",
                       re.IGNORECASE)
MIN_LETTERS = 12
COMPLEX_CHARS = 280
SIGNIFICANT_IMPORTANCE = 3


@dataclass(frozen=True)
class SiftInput:
    text: str
    sender: str | None = None
    chat_username: str | None = None
    chat_title: str | None = None
    sender_is_bot: bool = False
    list_unsubscribe: bool = False
    importance: int | None = None


@dataclass(frozen=True)
class Verdict:
    keep: bool
    reason: str
    needs_model: bool = False
    decision: bool = False


@dataclass
class SeenTexts:
    """Повтор в пределах партии и уже разобранного: один и тот же текст разбирается один раз."""
    hashes: set[str] = field(default_factory=set)

    def repeat(self, text: str) -> bool:
        digest = hashlib.sha256(" ".join(text.casefold().split()).encode()).hexdigest()
        if digest in self.hashes:
            return True
        self.hashes.add(digest)
        return False


def _drop(reason: str) -> Verdict:
    return Verdict(keep=False, reason=reason)


def sift(item: SiftInput, seen: SeenTexts) -> Verdict:
    text = (item.text or "").strip()
    letters = sum(ch.isalpha() for ch in text)
    if not text or _NO_LETTERS.match(text):
        return _drop("empty")
    if _ACK.match(text):
        return _drop("ack")
    if is_ignored_sender(item.sender) or is_ignored_chat(item.chat_username, item.chat_title):
        return _drop("ignored_source")
    if item.sender_is_bot or _SERVICE_SENDER.search(item.sender or ""):
        return _drop("service")
    if item.list_unsubscribe or _PROMO.search(text):
        return _drop("promo")
    if letters < MIN_LETTERS:
        return _drop("too_short")
    if seen.repeat(text):
        return _drop("repeat")
    decision = bool(_DECISION.search(text))
    significant = decision or (item.importance or 0) >= SIGNIFICANT_IMPORTANCE
    return Verdict(keep=True, reason="kept", needs_model=significant and len(text) >= COMPLEX_CHARS,
                   decision=decision)
