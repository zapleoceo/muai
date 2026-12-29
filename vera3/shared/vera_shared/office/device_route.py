"""Constrain explicit machine requests from Office intake to owner-bound workspaces."""
from __future__ import annotations

import re
from collections.abc import Iterable
from datetime import UTC

from sqlalchemy import or_, select

from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_office import RoomTaskOriginRow
from vera_shared.db.models_office_access import OfficeAccessResultRow as Proof
from vera_shared.db.models_office_registry import OfficeExecutorRow
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.office import pm_access, pm_presence
from vera_shared.office.intake_common import office_room
from vera_shared.office.pick.rank import limits_exhausted
from vera_shared.office.routing.project_key import access_key_or_none

# Voice requests arrive with the names spelled in Russian.
_NAMES = {"acer": "acer", "эйсер": "acer", "асер": "acer", "asus": "asus", "асус": "asus"}  # noqa: RUF001
_KNOWN = "(" + "|".join(_NAMES) + ")(?:[аеу]|ом)?"  # noqa: RUF001
_DEVICE = re.compile(
    r"\bна\s+(?:ноутбуке|компьютере|устройстве|машине|ПК)\s+" + _KNOWN + r"\b(?![-.]\w)"  # noqa: RUF001
    r"|(?:^|[;\n])\s*(?:device|machine|устройство|компьютер)\s*[:=]\s*"
    r"([a-z0-9][a-z0-9._-]{0,127})\b(?=[.;,\s]|$)", re.I)
# Acer_Vera, Acer-Vera, acer.com and folders like /acer/ are other names, not the device.
_NAME = re.compile(r"(?<![\w./\\-])" + _KNOWN + r"(?!\w|[-.][a-z0-9]|[/\\])", re.I)
_PLACE = re.compile(r"\bна\s+(?:мо[её]м\s+|самом\s+)?$", re.I)  # noqa: RUF001
# "с Acer" and "у Acer" may name the place too. A label like "Acer: no sound" does not.
_NEAR = re.compile(r"\b(?:на|со?|у)\s+(?:мо(?:[её]м|его)\s+|самом\s+)?$", re.I)  # noqa: RUF001
_AND = re.compile(r"\s*(?:,|и|или|либо)\s*", re.I)  # noqa: RUF001
_SESSION = re.compile(r"[ \t]+(?:vera|office|ai\s?broker|broker|veranda|sim|veraaudio|inbox|panel)\b", re.I)
_LATIN_NEXT = re.compile(r"[ \t]+[a-z0-9]", re.I)
# The same words also name a subject, a direction, an exception or finished work: a price, a move, "checked on".
_NOT_PLACE = re.compile(
    r"\b(?:цен[аыуе]\b|отзыв|обзор|скидк|жалоб|гаранти|документ|ссылк|сч[её]т|заявк|ответ|драйвер"
    r"|инструкци|запрос|спрос|лицензи|подписк|чехл|чехол|замен|смен|переход|перейти|перейд|перенес"
    r"|перенос|перевест|перевед|переключ|перекин|переда|перешл|копир|скопир|отправ|закин|скин|загруз)"
    r"|\b(?:не|как|чем|кроме|вместо|\w+(?:ен[оаы]|ано|[аи]л[аи]?))\s+на\s+(?:\w+\s+)?$", re.I)
_ELSEWHERE = re.compile(r"\b(?:на\s+(?:сервере|проде|телефоне|айфоне|iphone)|в\s+облаке)\b", re.I)
_SENTENCE = re.compile(r"[;!?\n]|\.(?=\s|$)")
# Enough for the words around a name. Keeps the check linear for long texts.
_WINDOW = 200


def _names(sentence: str) -> tuple[set[str], set[str]]:
    """Clear places of work and unclear mentions in one sentence."""
    short, vague, end, chained = set(), set(), 0, False
    for match in _NAME.finditer(sentence):
        before = sentence[max(0, match.start() - _WINDOW):match.start()]
        chained = chained and bool(_AND.fullmatch(sentence, end, match.start()))
        end = match.end()
        if _SESSION.match(sentence, end) or not (chained or _NEAR.search(before)):
            chained = False
            continue
        here = (_PLACE.search(before) and not _NOT_PLACE.search(before)
                and not _LATIN_NEXT.match(sentence, end))
        (short if here else vague).add(_NAMES[match[1].casefold()])
        chained = True
    return short, vague


def _scan(texts: Iterable[str | None]) -> tuple[set[str], bool]:
    """Devices where the work must run, and whether the pool must stay away from this card."""
    named, short, vague, elsewhere = set(), set(), set(), False
    for text in filter(None, texts):
        named |= {_NAMES.get(name, name) for name in (
            (match[1] or match[2]).casefold() for match in _DEVICE.finditer(text))}
        for sentence in _SENTENCE.split(_DEVICE.sub(" ", text)):
            clear, unclear = _names(sentence)
            short |= clear
            vague |= unclear
        elsewhere = elsewhere or bool(_ELSEWHERE.search(text))
    if not named and (elsewhere or vague - short):
        return set(), bool(short or vague)
    clear = named | short
    return clear, bool(clear or vague)


def mentioned(*texts: str | None) -> bool:
    """The text names a device as the place of work or leaves that unclear."""
    return _scan(texts)[1]


def devices(*texts: str | None) -> set[str]:
    """The devices the text clearly names as the place of work."""
    return _scan(texts)[0]


async def owner_text(db, task) -> tuple[str | None, str | None]:
    """The request itself. Notes of executors and a brief written by a model must not choose a device."""
    title, text, pm = task.title, task.next_action, None
    if task.created_by == "office_dashboard" and (pm := await db.get(Item, ("office_pm", task.task_id))):
        text = pm.body.get("goal")
    if not pm and not task.fencing_token:
        return title, text
    # A correction of the card counts. Notes of a lease holder do not, so go back to what stood before them.
    before, after = (Event.data[side]["next_action"].as_string() for side in ("before", "after"))
    by_holder = Event.data["metadata_changed"].as_boolean()
    settled = False
    for kind, created, old, new, held in (await db.execute(
            select(Event.kind, Event.text, before, after, by_holder).where(
                Event.room == task.room, Event.task_id == task.task_id,
                or_(Event.kind == "created", before.is_not(None))).order_by(Event.id.desc()))).all():
        if kind == "created":
            title = created or title
        elif not settled and kind == "metadata_updated" and not held and new != old:
            text, settled = new, True
        elif not settled and not pm:
            text = old
    return title, text


async def requested_machine(db, task):
    if (not getattr(task, "auto_pickup", False) or task.project != "Vera"
            or task.room != office_room()):
        return None
    names, _ = _scan(await owner_text(db, task))
    if not names or not await db.get(RoomTaskOriginRow, (task.room, task.task_id)):
        return None
    # Manual work and PM policies already have their own destination and admission rules.
    from vera_shared.office import pm_owner_choice
    if await pm_owner_choice.owner_assigned(db, task) or await pm_owner_choice.policy_for(db, task):
        return None
    # Without a possible workspace proof nobody could ever take a bound card, not even the project's own session.
    if not await pm_access.verifiable(db, task.project, on_device=True):
        return None
    from vera_shared.office.device_places import places
    wanted, either = places(*await owner_text(db, task))
    if len(wanted) > 1:
        return "|".join(sorted(wanted)) if either else "?"  # "a|b": a proven workspace on any of them
    return names.pop() if len(names) == 1 else "?"


async def machine_access(db, task, machine, ident, epoch, label, now):
    key = access_key_or_none(task.project)
    proof = await db.get(Proof, (task.room, ident, key))
    if (not proof or not proof.workspace_id or not await pm_access.can_execute(
            db, task.project, ident, now, workspace_id=proof.workspace_id)):
        return False
    # can_execute refreshes and locks the executor and proof. Compare the locked values.
    reg = await db.get(OfficeExecutorRow, ident)
    inst = await db.get(Instance, ident, populate_existing=True)
    if (not inst or not reg or reg.epoch != epoch or inst.epoch != epoch
            or reg.machine.casefold() not in machine.split("|") or machine == "?"
            or (reg.paused_until and reg.paused_until > now)
            or (reg.status in {"ready", "busy"} and (not reg.ready_until or reg.ready_until <= now))
            or limits_exhausted(reg.quota_state, reg.limits or (), now.replace(tzinfo=UTC))):
        return False
    info = inst.client_info or {}
    return bool(info.get("session") == label
                and not pm_presence.detached(info, epoch, max(inst.last_seen_at, reg.last_seen_at), now)
                and pm_presence.listening_at(info, epoch, task.room, now))


async def current_binding(db, task):
    return await db.scalar(select(Event.data).where(
        Event.room == task.room, Event.task_id == task.task_id, Event.agent == "office_dashboard",
        Event.source_kind == "service", Event.kind == "metadata_updated",
        Event.data["device_route"].as_string().is_not(None)).order_by(Event.id.desc()).limit(1))
