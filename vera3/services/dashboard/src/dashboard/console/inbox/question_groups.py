"""Group equivalent questions for presentation without combining their answers."""
import json
from hashlib import sha256

from vera_shared.inbox.policy import QUESTION, source_identity

from dashboard.console.inbox.policy import signals


def _signal_group(body: dict, event: dict) -> str | None:
    """Presentation only. Never share an answer, a raw identity or a delivery key."""
    meta, receipt = event.get("meta") or {}, event.get("receipt") or {}
    project_question = body.get("question") == QUESTION
    if project_question:
        if body.get("project") or receipt.get("project") or receipt.get("evidence"):
            return None
    elif not body.get("signal_group"):
        return None
    identity = source_identity(event["source"], event.get("account") or "", meta)
    if not identity:
        return None
    thread = meta.get("message_thread_id") or meta.get("thread_id")
    if event["source"] == "gmail" and not thread:
        return None
    types = sorted({str(s.get("type")) for s in signals(event)})
    key = (identity, thread, meta.get("telegram_slot"), meta.get("whatsapp_slot"),
           meta.get("reply_to_top_id"), meta.get("reply_to_msg_id"), meta.get("sender_id"),
           body["question"], body.get("project"), receipt.get("project"), event.get("project"),
           types, (event.get("triage") or {}).get("needs_action"),
           None if project_question else body["signal_group"])
    return sha256(json.dumps(key).encode()).hexdigest()
