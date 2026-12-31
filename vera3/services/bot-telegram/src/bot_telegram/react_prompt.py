"""Prompt for a reply draft: only the owner's rule speaks as instructions, the chat is data."""
from __future__ import annotations

from vera_shared import outgoing_editor
from vera_shared.db.react_context import ChatLine
from vera_shared.db.react_rules import Rule
from vera_shared.llm.circuit import llm_cooldown_remaining_s
from vera_shared.llm.client import chat_async
from vera_shared.llm.redact_boundary import MaskedText
from vera_shared.llm.templates_search import DRAFT_CHARS, TEMPLATES
from vera_shared.llm.untrusted_block import untrusted_block, untrusted_tag
from vera_shared.redact_view import redact_view

CAPABILITIES = ("chat:fast", "chat:smart")


def _line(line: ChatLine) -> str:
    who = "owner" if line.own else (line.author or "them")
    return f"[{redact_view(who)}] {redact_view(line.text)}"  # по строке: «password:» не съедает следующую


def build_messages(rule: Rule, chat_title: str, lines: list[ChatLine]) -> list[dict[str, str]]:
    # A fresh tag per call: text inside the block cannot guess it to close the block early.
    tag = untrusted_tag("CHAT")
    history = untrusted_block("\n".join([f"Чат: {redact_view(chat_title)}", *map(_line, lines)]), tag)
    instructions = (rule.instructions or "Ответь кратко и вежливо.").strip()
    system = f"{TEMPLATES['telegram-react-draft']}\n\nМетка недоверенного чата: {tag}\nИнструкции владельца:\n{instructions}"
    user = MaskedText(f"{history}\nПодготовь ответ владельца на последнее сообщение в блоке.")
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


async def _capability() -> str:
    for capability in CAPABILITIES:
        if await llm_cooldown_remaining_s(capability) <= 0:
            return capability
    return CAPABILITIES[0]


async def compose(rule: Rule, chat_title: str, lines: list[ChatLine]) -> str:
    """Raises LLMCallFailed when the broker is down or cooling."""
    text, _ = await chat_async(messages=build_messages(rule, chat_title, lines),
                               capability=await _capability(), max_tokens=600,
                               temperature=0.4, workflow="telegram_react_draft", agent="telegram-react-draft")
    draft = text.strip().strip('"').strip()
    if len(draft) > DRAFT_CHARS:
        # A shortened URL can still point to a different, valid destination.
        raise ValueError("draft exceeds the requested length")
    return outgoing_editor.prepare(draft, channel="telegram_user", audience="external",
                                   purpose="draft", markup="markdown")
