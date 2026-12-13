"""Tell the owner at once when a reaction rule starts (or re-scopes) feeding chats to a model.

Nothing is blocked: a rule edit takes effect immediately. The notice is the safeguard against
an injected instruction quietly turning the model on for every chat.
"""
from __future__ import annotations

from html import escape

from aiogram import Bot
from vera_shared.db import react_rules
from vera_shared.db.react_rules import Rule


def scope_text(rule: Rule) -> str:
    parts = []
    if rule.chat_ids:
        parts.append("чаты " + ", ".join(str(c) for c in rule.chat_ids))
    if rule.chat_kinds:
        parts.append("типы " + ", ".join(rule.chat_kinds))
    if rule.sender_ids:
        parts.append("отправители " + ", ".join(str(s) for s in rule.sender_ids))
    if rule.keywords:
        parts.append("слова " + ", ".join(rule.keywords))
    return "; ".join(parts) or "все чаты"


def llm_notice_html(rule: Rule) -> str:
    state = "включено" if rule.enabled else "выключено"
    return (f"<b>Правило {rule.id} «{escape(rule.name)}» теперь отдаёт тексты чатов модели "
            f"(через Брокер)</b>\nОхват: {escape(scope_text(rule))}. Правило {state}.\n"
            f"Отменить: попроси Claude Duet выключить allow_llm у правила {rule.id} "
            "или удалить его (telegram_rule_set / telegram_rule_delete).")


async def announce(bot: Bot, owner_id: int) -> None:
    for rule in await react_rules.llm_notices_due():
        await bot.send_message(owner_id, llm_notice_html(rule))
        await react_rules.llm_notice_sent(rule.id)
