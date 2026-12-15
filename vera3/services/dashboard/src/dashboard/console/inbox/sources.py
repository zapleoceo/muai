"""Подключение проверяется независимо от истории сообщений."""
from __future__ import annotations

from datetime import UTC, datetime

from dashboard.console.inbox.policy import NAMES
from dashboard.console.studio_team import state as st
from dashboard.source_state import PROVIDERS, state_of


async def whatsapp_state() -> tuple[bool | None, str]:
    status = await st.find("connector", "whatsapp")
    if not status:
        return False, "На Acer откройте WhatsApp Веры и отсканируйте QR в «Связанных устройствах»"
    lag = (datetime.now(UTC) - datetime.fromisoformat(status["updated_at"])).total_seconds()
    if lag > 300:
        return None, "Acer не подтверждал соединение более 5 минут"
    if status["state"] == "connected":
        return True, f"Личный WhatsApp · к доставке {status['pending']}"
    return False, "На Acer ожидается привязка" if status["state"] == "pairing" else "Проверьте связь с Acer"


async def tiles(last: dict, counts: dict) -> list:
    result = []
    for key, title in NAMES.items():
        flag, detail = None, "Источник памяти Веры"
        if key in PROVIDERS:
            state = await state_of(key)
            flag = None if state.broken else state.connected
            detail = state.label or "Состояние подключения недоступно"
        elif key == "whatsapp":
            flag, detail = await whatsapp_state()
        elif key in ("office", "vera"):
            flag, detail = True, "Карточки и поручения владельца" if key == "office" else "Чаты и записи памяти Веры"
        elif key not in last and not key.startswith("voice"):
            continue
        result.append({"id": key, "title": title, "connected": flag, "detail": detail,
                       "last_at": last[key].isoformat() + "Z" if key in last else None,
                       "count_24h": counts.get(key, 0)})
    return result
