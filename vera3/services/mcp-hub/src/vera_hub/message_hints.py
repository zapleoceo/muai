"""Author guidance for human-facing fields. Delivery never runs a language model."""
from __future__ import annotations

from vera_shared import outgoing_editor

LOCKED = {"type": "boolean", "description": "Сохранить готовый текст без правок. Права и проверки остаются в силе."}


def guidance(channel: str, audience: str, purpose: str) -> str:
    style = outgoing_editor.channel_instruction(channel=channel, audience=audience, purpose=purpose)
    return ("До согласования и отправки подготовь текст для людей через room_task_prepare_message "
            f"с channel={channel}, audience={audience}, purpose={purpose}. {style}")


def social(channel: str, audience: str, purpose: str) -> str:
    return (f"{guidance(channel, audience, purpose)} Пиши без разметки и адресов, поля для ссылок нет. "
            "Готовый текст передай с locked=true.")


GITHUB_BODY = {"type": "string", "description": guidance("github", "team", "report")}
GITHUB_REPLY = {"type": "string", "description": guidance("github", "team", "reply")}
