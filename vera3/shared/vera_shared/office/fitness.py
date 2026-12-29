"""What a card needs from its executor, checked against the current passport of a session.

Every automatic hand-out asks `withheld`. This is about being able to do the work, never about access:
a session that names the card itself takes it and only gets a warning."""
from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_office_registry import OfficeExecutorReportRow as Report
from vera_shared.db.models_office_registry import OfficeExecutorRow as Reg
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.office import device_route, pm_access, pm_executor_profiles, pm_owner_choice
from vera_shared.office.agent_names import place_title
from vera_shared.office.device_places import places
from vera_shared.office.executors.broker_marks import unresolved
from vera_shared.office.intake_common import office_room
from vera_shared.office.pm_estimates import pm_rows
from vera_shared.room.personal import is_personal
from vera_shared.timeutil import utc_naive_now

# Voice requests have their own intake and confirmation.
VOICE = "help-"
ROLE_LABELS = {"tech": "Разработка", "ops": "Операции", "research": "Аналитика",
               "reply": "Переписка", "finance": "Финансы", "personal": "Личные дела"}
_ROLES_BY_LABEL = {label: role for role, label in ROLE_LABELS.items()}
_WINDOWS = re.compile(r"\bwindows\b|\bвинд(?:[аеуы]|ой|овс\w*|оус\w*)\b", re.I)
# A bare Latin identifier like windows-build differs from ordinary prose like Windows-релиз.
_CODE_NAME = re.compile(
    r"```[\s\S]*?```|(?<!`)(`+)(?!`)[^`\n]*\1(?!`)|https?://\S+"
    r"|(?<!\w)(?:(?:[/\\]+|--)[\w-]+(?:[./\\][\w-]+)*|[\w-]+(?:[./\\@][\w-]+)+|[a-z0-9_]+(?:-[a-z0-9_]+)+)"
    r"|\b(?:ключ\w*|настройк\w*|переменн\w*)(?:[ \t]*[:=][ \t]*|[ \t]+)[«\"']?\w+", re.I)
_CODE_URL = re.compile(r"https?://\S+/(?:pull|commit|compare|merge_requests)/", re.I)
_CODE = re.compile(r"\bpull request\b|\bPR\s*#\d|\bрепозитори|\bкоммит|\bрефактор|\bисходн\w+\s+код", re.I)
# These roles read and answer. A system named in the text is their subject, not their workplace.
_READERS = {"reply", "finance", "personal", "ops"}
_CODERS = {"claude-code", "codex-cli", "codex-desktop"}
_NEGATED = re.compile(r"\b(?:не|not)\s+[\w-]+", re.I)
WARNING = ("Карточка ваша, но паспорт этой сессии не подтверждает: {}. Если работа здесь не выполнима, "
           "верните карточку в очередь. Если паспорт неполный, дополните его через room_executor_report "
           "(hardware.os, hardware.name, runtime_settings.client).")


@dataclass(frozen=True)
class Needs:
    code: bool = False
    windows: bool = False
    devices: frozenset[str] = frozenset()
    either: bool = False  # any of the devices will do, otherwise every one is needed
    project: str | None = field(default=None, compare=False)

    def __bool__(self) -> bool:
        return bool(self.code or self.windows or self.devices)

    @property
    def names(self) -> str:
        every = len(self.devices) > 1 and not self.either
        found = ("устройства " if every else "устройство ") + (" и " if every else " или ").join(sorted(self.devices))
        return ", ".join([*(["среду для работы с кодом"] if self.code else []), *(["Windows"] if self.windows else []),
                          *([found] if self.devices else [])])

    def __str__(self) -> str:
        if not self:
            return ""
        split = (" Одна сессия подтверждает только одно устройство, разделите карточку по устройствам."
                 if len(self.devices) > 1 and not self.either else "")
        return f"Нужен исполнитель, чей паспорт подтверждает: {self.names}.{split}"


def inbox_profile(task: Task) -> str | None:
    """Recover the assigned profile from the server-generated Inbox title."""
    if task.created_by != "office_dashboard" or not task.task_id.startswith("vera-inbox-"):
        return None
    return _ROLES_BY_LABEL.get((task.title or "").partition(" · ")[0])


def direct_role(goal: str) -> str:
    for role, pattern in (("finance", r"сч[её]т[а]?\b|оплат|плат[её]ж|invoice"),
                          ("reply", r"ответить|подготовить ответ|переписк"),
                          ("research", r"исследов|изучить|проанализ|сравнить")):
        if re.search(pattern, goal, re.I):
            return role
    return "tech"


def text_needs(text: str, role: str = "tech", *, refs: Iterable[Any] | None = None,
               paths: Iterable[str] | None = None, project: str | None = None) -> Needs:
    """Links and files of the card count for every role, words only for a role that works on a machine."""
    linked = any(isinstance(ref, dict) and _CODE_URL.search(str(ref.get("ref") or "")) for ref in refs or ())
    code = bool(linked or paths)
    if role in _READERS:
        return Needs(code=code, project=project)
    devices, either = places(text)
    return Needs(code=bool(code or _CODE_URL.search(text) or _CODE.search(text)),
                 windows=bool(_WINDOWS.search(_CODE_NAME.sub(" ", text))),
                 devices=devices, either=either, project=project)


async def card_needs(db: AsyncSession, task: Task) -> Needs:
    """Only the request itself counts, see owner_text. Personal and voice cards have their own recipients."""
    if task.room != office_room() or task.task_id.startswith(VOICE) or is_personal(task):
        return Needs()
    text = "\n".join(part for part in await device_route.owner_text(db, task) if part)
    needs = text_needs(text, inbox_profile(task) or direct_role(text), refs=task.refs, paths=task.paths,
                       project=task.project)
    if needs.code and not task.paths and task.created_by == "intake":
        policy = (await pm_rows(db, [task])).get((task.room, task.task_id), {})
        review = policy.get("ci_deploy_review")
        if isinstance(review, dict) and review.get("ci_event_id") == policy["ci_event_id"]:
            # The server already turned this incident into a release check. PR links are proof for reading.
            return replace(needs, code=False)
    return needs


def computer(reg: Reg) -> str:
    """The computer named in the passport. "Not X" does not name X."""
    return place_title(_NEGATED.sub(" ", (reg.hardware or {}).get("name") or "")).casefold()


async def _declared(db: AsyncSession, reg: Reg) -> dict[str, Any]:
    """The latest declaration of this registration. A later report without one does not withdraw it."""
    settings = Report.body["runtime_settings"]
    found = await db.scalar(select(settings).where(
        Report.executor_id == reg.executor_id, settings["epoch"].as_integer() == reg.epoch,
        settings["declaration"]["client"].as_string().is_not(None))
        .order_by(Report.at.desc(), Report.id.desc()).limit(1))
    return (found or {}).get("declaration") or {}


async def _repository(db: AsyncSession, project: str | None, instance_id: str) -> bool:
    """A verified checkout of this project. A grant alone proves no tools."""
    return bool(project and await pm_access.verifiable(db, project)
                and await pm_access.can_execute(db, project, instance_id, utc_naive_now()))


async def missing(db: AsyncSession, instance_id: str | None, needs: Needs) -> Needs:
    """The needs that the passport of the current registration does not prove. Nothing is assumed."""
    if not needs:
        return needs
    inst = await db.get(Instance, instance_id) if instance_id else None
    reg = await db.get(Reg, instance_id) if inst else None
    if not inst or not reg or reg.epoch != inst.epoch or reg.principal != inst.principal:
        return needs
    declared = await _declared(db, reg)
    client = declared.get("client") or reg.runtime  # office_hello names the client in runtime
    chat = client == "claude-desktop" or declared.get("tools") == "unavailable"
    codes = not chat and (client in _CODERS or pm_access.is_server(reg.principal)
                          or needs.code and await _repository(db, needs.project, inst.instance_id))
    windows = not chat and "windows" in str((reg.hardware or {}).get("os") or "").casefold()
    here = needs.devices & {computer(reg), (reg.machine or "").casefold()}
    if len(here) > 1:  # one session runs on one computer, such a passport contradicts itself
        here = frozenset()
    left = frozenset() if here and needs.either else needs.devices - here
    return replace(needs, code=needs.code and not codes, windows=needs.windows and not windows, devices=left)


async def fits(db: AsyncSession, instance_id: str, needs: Needs) -> bool:
    return not await missing(db, instance_id, needs)


async def fitting(db: AsyncSession, needs: Needs, now: datetime) -> set[tuple[str, str]]:
    """Session name and account of every live session with a suitable passport."""
    return {(label.casefold(), principal)
            for ident, (principal, label, _) in (await pm_executor_profiles.profiles(db, now)).items()
            if await fits(db, ident, needs)}


async def withheld(db: AsyncSession, task: Task, instance_id: str | None) -> Needs:
    """What keeps this card from an automatic hand-out to this session. Empty: it may go there.

    The owner's own choice is not judged. A server executor finishes the run that it has started."""
    needs = await card_needs(db, task)
    if not needs or await pm_owner_choice.owner_assigned(db, task):
        return Needs()
    lacking = await missing(db, instance_id, needs)
    if lacking and instance_id and (inst := await db.get(Instance, instance_id)) and pm_access.is_server(
            inst.principal) and await unresolved(db, task.room, task.task_id):
        return Needs()
    return lacking


async def claim_warning(db: AsyncSession, task: Task, instance_id: str | None) -> str | None:
    """For a claim by task_id. It is a deliberate choice, so the card is given and the doubt is written down."""
    lacking = await missing(db, instance_id, await card_needs(db, task))
    return WARNING.format(lacking.names) if lacking else None
