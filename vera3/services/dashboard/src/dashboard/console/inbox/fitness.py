"""What a card needs from its executor, checked against the current passport of a session."""
from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.models_office_registry import OfficeExecutorReportRow as Report
from vera_shared.db.models_office_registry import OfficeExecutorRow as Reg
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.office import device_route, pm_access, pm_models
from vera_shared.office.agent_names import place_title
from vera_shared.room.personal import is_personal

_WINDOWS = re.compile(r"\bwindows\b|\bвинд(?:[аеуы]|ой|овс\w*|оус\w*)\b", re.I)
_CODE_URL = re.compile(r"https?://\S+/(?:pull|commit|compare|merge_requests)/", re.I)
_CODE = re.compile(r"\bpull request\b|\bPR\s*#\d|\bрепозитори|\bкоммит|\bрефактор|\bисходн\w+\s+код", re.I)
# These roles read and answer. A system named in the text is their subject, not their workplace.
_READERS = {"reply", "finance", "personal", "ops"}
_CODERS = {"claude-code", "codex-cli", "codex-desktop"}
_COMPUTERS = {"acer", "asus", "hetzner"}
_CLOUD = re.compile(r"\bcloud\b|облак|облач|контейнер|container", re.I)


@dataclass(frozen=True)
class Needs:
    code: bool = False
    windows: bool = False
    device: str | None = None

    def __bool__(self) -> bool:
        return bool(self.code or self.windows or self.device)

    def __str__(self) -> str:
        parts = [*(["среду для работы с кодом"] if self.code else []), *(["Windows"] if self.windows else []),
                 *([f"устройство {self.device}"] if self.device else [])]
        return f"Нужен исполнитель, чей паспорт подтверждает: {', '.join(parts)}." if parts else ""


def text_needs(text: str, role: str = "tech", *, refs: Iterable[Any] | None = None,
               paths: Iterable[str] | None = None) -> Needs:
    """Links and files of the card count for every role, words only for a role that works on a machine."""
    linked = any(isinstance(ref, dict) and _CODE_URL.search(str(ref.get("ref") or "")) for ref in refs or ())
    code = bool(linked or paths)
    if role in _READERS:
        return Needs(code=code)
    devices = device_route.devices(text)
    return Needs(code=bool(code or _CODE_URL.search(text) or _CODE.search(text)),
                 windows=bool(_WINDOWS.search(text)), device=devices.pop() if len(devices) == 1 else None)


async def card_needs(db: AsyncSession, task: Task, role: str = "tech") -> Needs:
    """Only the request itself counts, see owner_text. Personal cards have their own two recipients."""
    if is_personal(task):
        return Needs()
    text = " ".join(part for part in await device_route.owner_text(db, task) if part)
    return text_needs(text, role, refs=task.refs, paths=task.paths)


def _computer(reg: Reg) -> str:
    name = (reg.hardware or {}).get("name") or reg.machine
    return "cloud" if _CLOUD.search(name or "") else place_title(name).casefold()


async def _declared(db: AsyncSession, reg: Reg) -> dict[str, Any]:
    """The client named in the latest report of this registration."""
    body = await db.scalar(select(Report.body).where(Report.executor_id == reg.executor_id)
                           .order_by(Report.at.desc(), Report.id.desc()).limit(1))
    settings = (body or {}).get("runtime_settings") or {}
    return settings.get("declaration") or {} if settings.get("epoch") == reg.epoch else {}


async def fits(db: AsyncSession, instance_id: str, needs: Needs) -> bool:
    """Code and Windows need proof in the passport. Being online proves neither.

    A device only rejects a passport of another computer: the project's own sessions may have none."""
    if not needs:
        return True
    inst, reg = await db.get(Instance, instance_id), await db.get(Reg, instance_id)
    if not inst or not reg or reg.epoch != inst.epoch or reg.principal != inst.principal:
        return not (needs.code or needs.windows)
    computer = _computer(reg)
    if needs.device and computer and computer != needs.device:
        return False
    if not (needs.code or needs.windows):
        return True
    declared = await _declared(db, reg)
    if declared.get("client") == "claude-desktop" or declared.get("tools") == "unavailable":
        return False
    system = str((reg.hardware or {}).get("os") or "")
    if needs.windows and "windows" not in system.casefold():
        return False
    return bool(not needs.code or system or computer in _COMPUTERS or declared.get("client") in _CODERS
                or pm_access.is_server(reg.principal))


async def fitting(db: AsyncSession, needs: Needs, now: datetime) -> set[tuple[str, str]]:
    """Session name and account of every live session with a suitable passport."""
    return {(label.casefold(), principal)
            for ident, (principal, label, _) in (await pm_models.profiles(db, now)).items()
            if await fits(db, ident, needs)}
