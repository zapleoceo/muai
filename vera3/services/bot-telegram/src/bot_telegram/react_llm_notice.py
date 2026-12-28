"""Tell the owner when a reaction rule starts (or re-scopes) feeding chats to a model.

Nothing is blocked: a rule edit takes effect immediately. The notice is the safeguard against
an injected instruction quietly turning the model on for every chat.
"""
from __future__ import annotations

from vera_shared.db import react_rules
from vera_shared.db.react_rules import Rule
from vera_shared.owner_mail.box import Letter
from vera_shared.owner_mail.policy import Topic
from vera_shared.timeutil import utc_naive_now

from bot_telegram.message_style import card


_KINDS = {"private": "личные", "group": "группы", "channel": "каналы"}


def scope_text(rule: Rule) -> str:
    parts = []
    if rule.chat_ids:
        parts.append("чаты " + ", ".join(str(c) for c in rule.chat_ids))
    if rule.chat_kinds:
        parts.append("виды чатов: " + ", ".join(_KINDS.get(kind, kind) for kind in rule.chat_kinds))
    if rule.sender_ids:
        parts.append("отправители " + ", ".join(str(s) for s in rule.sender_ids))
    if rule.keywords:
        parts.append("слова " + ", ".join(rule.keywords))
    return "; ".join(parts) or "все чаты"


def llm_notice_html(rule: Rule) -> str:
    state = "включено" if rule.enabled else "выключено"
    return card(f"Правило {rule.id} «{rule.name}» теперь отдаёт тексты чатов модели",
                [("Охват", scope_text(rule)), ("Правило", state), ("Модель", "через Брокер")],
                ["Если это ваше изменение, действий не требуется. Если нет, отключите доступ модели к текстам "
                 "для этого правила или удалите его."])


async def announce() -> None:
    for rule in await react_rules.llm_notices_due():
        await react_rules.llm_notice_posted(rule.id, Letter(
            f"react-llm:{rule.id}:{utc_naive_now().isoformat()}", Topic.RULE_CHANGED, llm_notice_html(rule)))
