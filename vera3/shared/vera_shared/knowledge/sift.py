"""Детерминированный отсев перед разбором фактов: шум, повторы, реклама и служебное — без модели.

Сначала явные признаки (отзыв, тип события, ответ владельцу или от него, деньги, решение,
важность), потом шум. Пропуск — только для очевидного шума; сомнительное идёт в правила или
на проверку, а не теряется. Причина есть у каждого исхода.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import StrEnum

from vera_shared.ingest_policy import is_ignored_chat, is_ignored_sender
from vera_shared.knowledge.queue import Change, Mutation, queue_key

_ACK = re.compile(
    r"^(?:(?:ок|окей|ok|okay|спасибо|спс|thanks|thx|понял|поняла|принято|\+|👍|👌|🙏|❤️)[\s,!.)]*)+$",
    re.IGNORECASE)
_YES_NO = re.compile(r"^(?:да|нет|ага|угу|yes|no)[\s,!.)]*$", re.IGNORECASE)
_NO_LETTERS = re.compile(r"^[\W\d_]*$")
SERVICE_SENDER = re.compile(r"(^|[._-])(no-?reply|do-?not-?reply|notifications?|mailer-daemon|bounce)([._@-]|$)",
                             re.IGNORECASE)
_PROMO = re.compile(r"(unsubscribe|отписаться|от рассылки|промокод|скидк[аиу]\s+\d+\s*%|sale\s+\d+\s*%)",
                    re.IGNORECASE)
_DECISION = re.compile(r"(решил[аи]?|договорил[иа]сь|утвержд|согласован|отказал[иа]?сь|decided|agreed|approved)",
                       re.IGNORECASE)
_CURRENCY = r"(?:vnd|usd|usdt|eur|uah|rub|idr|thb|đ|₫|\$|€|₴|₽|฿|донг\w*|доллар\w*|евро|грн|руб\w*)"
# Сначала ищется валюта, она редка, и только перед ней — число: перебор от каждой цифры занимал секунды.
_CURRENCY_END = re.compile(rf"{_CURRENCY}(?!\w)", re.IGNORECASE)
_AMOUNT_BEFORE = re.compile(r"\d[\d\s.,]{0,24}(?:k|к|тыс\.?|млн\.?|tr)?\s{0,3}\Z", re.IGNORECASE)
_AMOUNT_CHARS = 32
_AMOUNT_AFTER = re.compile(rf"(?<!\w){_CURRENCY}\s*\d", re.IGNORECASE)
MIN_LETTERS = 12
COMPLEX_CHARS = 280
SIGNIFICANT_IMPORTANCE = 3


class Signal(StrEnum):
    """Тип, который событию уже дал источник или прежний разбор."""
    FINANCE = "finance"
    DECISION = "decision"
    OWNER_ANSWER = "owner_answer"


class Route(StrEnum):
    DROP = "drop"
    RULES = "rules"
    MODEL = "model"
    REVIEW = "review"


@dataclass(frozen=True)
class SiftInput:
    text: str
    mutation: Mutation
    sender: str | None = None
    chat_username: str | None = None
    chat_title: str | None = None
    sender_is_bot: bool = False
    list_unsubscribe: bool = False
    importance: int | None = None
    signal: Signal | None = None
    answers_question: bool = False


@dataclass(frozen=True)
class Verdict:
    route: Route
    reason: str
    decision: bool = False

    @property
    def keep(self) -> bool:
        return self.route is not Route.DROP


@dataclass
class SeenMutations:
    """Повтор — та же мутация того же события. Одинаковый текст разных событий — независимые подтверждения."""
    keys: set[str] = field(default_factory=set)

    def repeat(self, mutation: Mutation) -> bool:
        key = queue_key(mutation)
        if key in self.keys:
            return True
        self.keys.add(key)
        return False


def _has_money(text: str) -> bool:
    if _AMOUNT_AFTER.search(text):
        return True
    return any(_AMOUNT_BEFORE.search(text, max(0, found.start() - _AMOUNT_CHARS), found.start())
               for found in _CURRENCY_END.finditer(text))


def is_yes_no(text: str) -> bool:
    return _YES_NO.match(text) is not None


def mentions_decision(text: str) -> bool:
    return _DECISION.search(text) is not None


def _signal(item: SiftInput, text: str) -> str | None:
    if item.signal is not None:
        return item.signal.value
    if item.answers_question:
        return "answer"
    if mentions_decision(text):
        return "decision"
    if _has_money(text):
        return "money"
    return "important" if (item.importance or 0) >= SIGNIFICANT_IMPORTANCE else None


def _noise(item: SiftInput, text: str) -> tuple[Route, str] | None:
    if not text:
        return Route.DROP, "empty"
    if _YES_NO.match(text):
        return Route.REVIEW, "yes_no"
    if _ACK.match(text):
        return Route.DROP, "ack"
    if _NO_LETTERS.match(text):
        return (Route.REVIEW, "numeric") if any(ch.isdigit() for ch in text) else (Route.DROP, "empty")
    if item.list_unsubscribe:
        return Route.DROP, "promo"
    if _PROMO.search(text):
        return Route.REVIEW, "promo"
    if item.sender_is_bot or SERVICE_SENDER.search(item.sender or ""):
        return Route.RULES, "service"
    return (Route.RULES, "short") if sum(ch.isalpha() for ch in text) < MIN_LETTERS else None


def sift(item: SiftInput, seen: SeenMutations) -> Verdict:
    text = (item.text or "").strip()
    if seen.repeat(item.mutation):
        return Verdict(Route.DROP, "repeat")
    if item.mutation.change is Change.RETRACTED:
        return Verdict(Route.RULES, "retracted")
    if is_ignored_sender(item.sender) or is_ignored_chat(item.chat_username, item.chat_title):
        return Verdict(Route.DROP, "ignored_source")
    signal = _signal(item, text)
    if signal is None:
        route, reason = _noise(item, text) or (Route.RULES, "kept")
        if route is Route.DROP and item.mutation.change is Change.CHANGED:
            return Verdict(Route.RULES, f"changed_{reason}")
        return Verdict(route, reason)
    if signal == "money" and (item.list_unsubscribe or _PROMO.search(text)):
        return Verdict(Route.REVIEW, "promo_money")
    decision = signal == Signal.DECISION or mentions_decision(text)
    return Verdict(Route.MODEL if len(text) >= COMPLEX_CHARS else Route.RULES, signal, decision)
