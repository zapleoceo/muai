"""Подключение проверяется независимо от истории сообщений."""
from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy.exc import SQLAlchemyError
from vera_shared.telegram_accounts import telegram_slots

from dashboard.console import listener_devices, whatsapp
from dashboard.console.inbox.policy import NAMES
from dashboard.console.studio_team import state as st
from dashboard.source_state import PROVIDERS, state_of


async def whatsapp_signal(accounts: list | None = None) -> tuple[str, int, str | None]:
    if whatsapp.enabled():
        info = await whatsapp.summary()
        if accounts is not None:
            accounts.extend({"id": row["id"], "name": row["name"]} for row in info.get("accounts", []))
        return info["state"], info.get("pending", 0), info.get("last_seen")
    status = await st.find("connector", "whatsapp")
    if not status:
        return "new", 0, None
    seen = datetime.fromisoformat(status["updated_at"])
    lag = (datetime.now(UTC) - seen).total_seconds()
    if lag > 300 or lag < -60:
        return "stale", 0, seen.isoformat()
    return status["state"], status.get("pending", 0), seen.isoformat()


async def whatsapp_state(accounts: list | None = None) -> tuple[bool | None, str]:
    try:
        state, pending, _ = await whatsapp_signal(accounts)
    except Exception:
        return None, "Статус WhatsApp недоступен"
    if state == "new":
        return False, "Откройте WhatsApp в разделе «Коннекторы»"
    if state in ("stale", "unknown"):
        return None, "Нет свежего подтверждения от приёмника"
    if state == "connected":
        return True, f"Личный WhatsApp · к доставке {pending}"
    return False, "Ожидается привязка" if state == "pairing" else "Проверьте связь в «Коннекторах»"


async def _listener_state() -> tuple[bool | None, str]:
    try:
        items = await listener_devices.devices()
    except Exception:
        return None, "Состояние Listener недоступно"
    if any(row["state"] == "connected" for row in items):
        return True, "Есть сигнал подтверждённого устройства"
    if any(row["state"] == "online" for row in items):
        return True, "Listener на связи. Устройство не подтверждено."
    return None, "Нет свежего сигнала Listener. Проверьте состояние в Коннекторах."


async def tiles(last: dict, counts: dict) -> list:
    result = []
    for key, title in NAMES.items():
        accounts = []
        flag, detail = None, "Источник памяти Веры"
        if key in PROVIDERS:
            state = await state_of(key)
            flag = None if state.broken else state.connected
            detail = "Состояние подключения недоступно" if state.broken else NAMES[key]
            if key == "telegram" and not state.broken:
                try:
                    slots = await telegram_slots()
                    accounts = [{"id": s.id, "name": s.name} for s in slots]
                    if slots:
                        flag = any(s.state == "connected" for s in slots)
                except SQLAlchemyError:
                    flag = None
        elif key == "voice":
            title = "Listener · Голос"
            flag, detail = await _listener_state()
        elif key == "whatsapp":
            flag, detail = await whatsapp_state(accounts)
        elif key == "system":
            detail = "Выпуски, доступность и мониторинг сервисов Веры"
        elif key in ("office", "vera"):
            flag, detail = True, "Карточки и поручения владельца" if key == "office" else "Чаты и записи памяти Веры"
        elif key not in last and not key.startswith("voice"):
            continue
        result.append({**({"accounts": accounts} if accounts else {}),
                       "id": key, "title": title, "connected": flag, "detail": detail,
                       "last_at": last[key].isoformat() + "Z" if key in last else None,
                       "count_24h": counts.get(key, 0)})
    return result
