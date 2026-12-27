"""Память и действие — разные решения. Факты и оценка уже вычислены brain-triage."""
from __future__ import annotations

import os
import re

from vera_shared.inbox.contracts import Row as Row
from vera_shared.ingest_policy import (
    is_ignored_chat,
    is_ignored_sender,
    is_ignored_slack_channel,
)
from vera_shared.projects.rules import ACCOUNT_RULES, chat_key, is_owner
from vera_shared.projects.source_identity import is_veranda_mail
from vera_shared.redact_cut import masked_position
from vera_shared.redact_view import redact_view

from dashboard.console.areas import AreaRules, load_rules
from dashboard.event_text import describe, one_line, parse_content

NAMES = {"office": "Офис", "vera": "Вера", "telegram": "Telegram", "gmail": "Почта · Gmail",
         "whatsapp": "WhatsApp", "slack": "Slack", "instagram": "Instagram", "zalo": "Zalo",
         "trello": "Trello",
         "voice": "Голос", "voice_command": "Голосовые команды", "claude": "Claude",
         "claude_chat": "Чаты Claude", "dot": "Dot", "perplexity": "Perplexity", "system": "Система"}
VERA = ("manual", "vera_memory", "vera_chat", "vera")
# Технические события доступны в потоке, но не попадают в выборку автопостановки.
SYSTEM = ("deploy", "health", "monitor")
CHANNELS = (*VERA, *(k for k in NAMES if k not in ("office", "vera", "system")))
STEP = re.compile(r"(?<!\w)(?:it[ ._-]?step|sintegrum|sinhrm|sintos|sinos|sin-\d+|step-\d+"
                  r"|ит[ ._-]?степ|айтистеп\w{0,2}|синос\w{0,2})(?!\w)", re.I)
MESSENGERS = ("telegram", "whatsapp", "zalo", "instagram", "slack", "gmail")
# Приёмники, которые при подключении отдают прежнюю переписку с пометкой history.
LINKED = ("whatsapp", "zalo")
VERANDA_REASON = "Письмо сохранено в проекте Веранда"


def veranda_mail(row: Row) -> bool:
    return is_veranda_mail(row.get("source"), row.get("account"), row.get("meta"))


def channel(source: str) -> str:
    if source in SYSTEM:
        return "system"
    return "vera" if source in VERA else source


def visible(row: Row) -> bool:
    source, meta = row["source"], row["meta"] or {}
    if source == "vera_chat":
        return meta.get("role") == "user" and meta.get("private") is not False
    if source in MESSENGERS and (meta.get("direction") in ("sent", "outgoing")
                                 or meta.get("author_role") == "self" or meta.get("from_me")):
        return False
    if source == "telegram":
        return not (is_owner(meta.get("sender_id")) or is_ignored_sender(meta.get("sender_username") or "")
                    or is_ignored_chat(meta.get("chat_username") or "", meta.get("chat_title") or ""))
    if source == "slack" and meta.get("channel_kind") != "im":
        extra = frozenset(x.strip().lower() for x in os.getenv("SLACK_DENY_CHANNELS", "").split(","))
        return not is_ignored_slack_channel(meta.get("channel_name") or "", extra)
    return True


def work(row: Row, chats: set[str], rules: AreaRules | None = None) -> bool:
    """Not shown among personal inputs: work by its source or project, or by its words until the dispatcher decides."""
    return work_source(row, chats) or (rules or load_rules()).is_work_project(row["project"]) or (
        not row.get("receipt") and names_work(row, rules))


def names_work(row: Row, rules: AreaRules | None = None) -> bool:
    """The text or the first triage points to IT STEP. It is a guess, the dispatcher checks it."""
    if (rules or load_rules()).is_work_project(row.get("project")):
        return True
    meta = row.get("meta") or {}
    hints = [meta.get(k) for k in ("subject", "from", "to", "chat_title", "window_title", "project_dir")]
    return any(STEP.search(str(v)) for v in (*hints, row.get("content") or "", *signals(row)) if v)


def work_source(row: Row, chats: set[str]) -> bool:
    """Slack, the mailbox or a known chat of IT STEP."""
    if row["source"] == "slack":
        return True
    account = (row["account"] or "").casefold()
    if any(p.strip("%") in account for p in ACCOUNT_RULES["itstep"]):
        return True
    chat = (row["meta"] or {}).get("chat_id")
    if row["source"] == "telegram" and chat is not None:
        try:
            return str(chat_key(chat)) in chats or str(chat) in chats
        except (ValueError, TypeError):
            return False
    return False


def signals(row: Row) -> list[Row]:
    return [s for s in (row.get("triage") or {}).get("signals") or [] if isinstance(s, dict)]


def linked_history(row: Row) -> bool:
    return bool(row["source"] in LINKED and (row["meta"] or {}).get("history"))


def skip_outcome(row: Row | None, chats: set[str]) -> tuple[str, str] | None:
    """Final outcome for an input the dispatcher never sends to a model."""
    if row is None:
        return "memory", "Источник скрыт или недоступен · без разбора"
    if work_source(row, chats):
        return "work", "IT STEP · рабочие поручения ведутся в Jira"
    if linked_history(row):
        return "memory", f"История {NAMES[row['source']]} · без автоматического поручения"
    if not visible(row):
        return "memory", "Исходящее или служебное сообщение · без разбора"
    return None


def classify(row: Row, chats: set[str], rules: AreaRules | None = None) -> tuple[str, str]:
    if work(row, chats, rules):
        return "work", "IT STEP · рабочие поручения ведутся в Jira"
    if linked_history(row):
        return "memory", f"История {NAMES[row['source']]} · без автоматического поручения"
    if row["source"] in SYSTEM:
        return "memory", "Системное событие · без автоматического поручения"
    if row.get("receipt"):
        receipt = row["receipt"]
        return receipt["decision"], receipt["reason"]
    if row["status"] in ("pending", "processing", "error", "media_pending"):
        return "pending", "Ошибка разбора" if row["status"] == "error" else "Вера разбирает сообщение"
    if row["status"] != "done":
        return "memory", "Оригинал сохранён в Вере · без активного разбора"
    if (row["triage"] or {}).get("needs_action") is True:
        return "action", "Вера отметила необходимость реакции. Ожидает разбора диспетчером"
    if row["project"] == "news" or (row["importance"] == 0 and not signals(row)):
        return "noise", "Рассылка или фоновое событие без поручения"
    return "memory", "Вера сохранила событие. Действий не требуется"


def _sender(who: str, venue: str) -> str:
    """В личном чате Telegram название чата и есть собеседник: не повторяем его."""
    if venue and venue.casefold() != who.casefold():
        return f"{who} · {venue}" if who else venue
    return who


def shown_text(row: Row) -> str:
    """Маска по целому письму, затем только та часть, которую прочли разборщики."""
    content = row["content"] or ""
    raw = row.get("full") or content
    masked = redact_view(raw)
    return masked if raw is content else masked[:masked_position(raw, masked, len(content))]


def describe_preview(row: Row) -> tuple[str, str, str]:
    # Заголовок ингестора («Author: … From: … Chat: …») в ленте не показываем: только кто, где и текст.
    parsed = parse_content(shown_text(row)[:2400])
    line = describe(parsed, row["meta"] or {})
    body = parsed.body
    summary = next((s["summary"] for s in signals(row) if isinstance(s.get("summary"), str)), "")
    lead = _sender(line.who, line.venue) if parsed.headers else ""
    text = redact_view(summary).strip() or one_line(body, 145)
    title = f"{lead}: {text}" if lead and text else lead or text
    return title[:145] or NAMES[channel(row["source"])], body, lead


def preview(row: Row) -> tuple[str, str]:
    title, body, _party = describe_preview(row)
    return title, body
