"""Выбор адресата в существующей очереди Room. Назначение не даёт аренду."""
from __future__ import annotations

import re
from collections import Counter
from collections.abc import Collection
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256

from sqlalchemy import and_, func, or_, select
from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_office_offers import OfficeOfferRow as Offer
from vera_shared.db.models_office_registry import OfficeExecutorRow as Registration
from vera_shared.db.models_room import RoomMessageRow as Message
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.inbox.project_rules import inbox_project_key
from vera_shared.office import common_pool as pool_rules
from vera_shared.office import fitness, pm_access, pm_models, pm_presence
from vera_shared.office.absence import presence_of
from vera_shared.office.dispatcher_names import SERVER_DISPATCHER
from vera_shared.office.intake_common import office_room
from vera_shared.office.pick.rank import limits_exhausted, price_class
from vera_shared.office.registry import registry_repo
from vera_shared.room.messages import post_message
from vera_shared.room.personal import private_project
from vera_shared.room.task_status import LIVE_STATUSES
from vera_shared.timeutil import utc_naive_now

from dashboard.console.areas import area_of, load_rules
from dashboard.console.inbox import jobs, open_pool, pool_limits

PM = "PM_Astra_Acer"
# Сессии, для которых есть доставка через наблюдателя. Свободный текст не задаёт адрес.
PROJECTS = {"vera": "Vera", "muai": "Vera", "office": "Office", "aibroker": "AIbroker",
            "veranda": "Veranda", "sim": "SIM"}
SPECIALTIES = {
    "Vera": (("Acer_VeraAudio", r"голос|аудио|audio|voice"),
             ("Acer_Inbox", r"коннектор|подключени|connector"),
             ("Acer_Panel", r"пульт|панел|интерфейс|dashboard")),
    "Office": (("Acer_Inbox", r"входящ|inbox"),),
}
PROFILES = {"Acer_" + p for p in PROJECTS.values()} | {
    name for group in SPECIALTIES.values() for name, _ in group
}
LABELS = {s.casefold(): s for s in (*PROFILES, "DOT", "PM_Astra_Cloud")}


def project_for(project: str | None, goal: str) -> str:
    if known := PROJECTS.get((project or "").casefold()):
        return known
    for key, name in PROJECTS.items():
        if re.search(rf"\b{key}\b", goal, re.I):
            return name
    return "Office"


def project_name(project: str | None) -> str:
    """One name for every spelling, so "muai" and "vera" find the sessions of Vera."""
    return PROJECTS.get(inbox_project_key(project) or "", project or "")



def pickup_request(room: str, task_id: str, target: str, recipient: str, *,
                   attempt: int = 0, reserve: bool = False, session: str | None = None) -> dict[str, str]:
    """Both the delivery worker and the route handler can win the first send.

    session: for a request to a whole account, the session of it that suits the card."""
    digest = sha256(task_id.encode()).hexdigest()
    return {
        "room": room, "message_id": f"inbox-issue-{digest}-{attempt}",
        "from_agent": "office_dashboard", "task_id": task_id, "to_agent": recipient,
        "status": "request",
        "body": (
            f"{target}, карточку никто не взял: назначьте исполнителя или возьмите сами."
            if reserve
            else f"{target}, карточка назначена вам." + (f" Подходит сессия {session}." if session else "")
        ),
    }


async def request_pickup(task_id: str, target: str, recipient: str) -> None:
    await post_message(**pickup_request(office_room(), task_id, target, recipient))


async def reserved_slots(db, room: str, now: datetime, skip_task: str | None = None) -> Counter:
    """Count unexpired addressed deliveries while the executor is deciding whether to accept."""
    body = Item.body
    query = (select(Task.task_id, Task.responsible).join(Item, and_(
        Item.kind == jobs.DELIVERY, body["room"].as_string() == Task.room,
        body["task"].as_string() == Task.task_id, body["target"].as_string() == Task.responsible,
        body["state"].as_string() == "sent",
        # An unread request past its deadline still waits for the next visit of its session.
        or_(body["deadline"].as_string() > jobs.stamp(now), body["wait_until"].as_string() > jobs.stamp(now))))
        .where(Task.room == room, Task.status == "open",
               or_(Task.lease_holder.is_(None), Task.lease_until <= now)).distinct())
    if skip_task:
        query = query.where(Task.task_id != skip_task)
    return Counter(label.casefold() for _, label in await db.execute(query) if label)


def _ready_expired(reg: Registration, now: datetime) -> bool:
    return reg.status in {"ready", "busy"} and (not reg.ready_until or reg.ready_until <= now)


def _name(principal: str, label: str) -> tuple[str, str]:
    """DOT works under two accounts. One session in each is not a duplicate."""
    name = label.casefold()
    return name, principal if name == "dot" and pool_rules.in_directory(principal, "DOT") else ""


async def _listeners(db, room, now, profiles, registrations):
    """Do not infer listening from a registration, passport update or task write.

    An expired v2 probe does not refute a live Room poll."""
    if not profiles:
        return {}
    counts = Counter(_name(principal, label) for principal, label, _ in profiles.values())
    listeners = {}
    for inst in await db.scalars(select(Instance).where(Instance.instance_id.in_(list(profiles)))):
        principal, label, _ = profiles[inst.instance_id]
        if counts[_name(principal, label)] != 1 or inst.principal != principal:
            continue
        reg = registrations.get(inst.instance_id)
        if reg and (reg.principal != principal or reg.paused_until and reg.paused_until > now
                    or limits_exhausted(reg.quota_state, reg.limits or (), now.replace(tzinfo=UTC))):
            continue
        at = pm_presence.listening_at(inst.client_info or {}, inst.epoch, room, now)
        if at:
            listeners[label, principal] = at
    return listeners


async def _active(db, room: str, now: datetime, avoid: Collection[str] = ()) -> dict[str, str]:
    """Known name -> account. A session that listens outranks one that only wrote, then the latest wins."""
    rows = await db.execute(select(Message.from_session, Message.from_agent).where(
        Message.room == room, Message.created_at >= now - timedelta(minutes=15),
        Message.from_session.is_not(None)).order_by(Message.id))
    active = {}
    for session, principal in rows:
        name = LABELS.get(session.casefold())
        if name and (principal == "dot" or (name == "DOT" and principal == "codex")
                     or (name == "PM_Astra_Cloud" and principal == "pm_astra_cloud")) and not (
                         name == "DOT" and principal in avoid):
            active[name.casefold()] = principal
    registrations = {x.executor_id: x for x in await registry_repo.current_executors(db)}
    listeners = await _listeners(db, room, now, await pm_models.profiles(db, now), registrations)
    for session, principal in sorted(listeners, key=listeners.__getitem__):
        name = LABELS.get(session.casefold())
        if name and pool_rules.in_directory(principal, name) and not (name == "DOT" and principal in avoid):
            active[name.casefold()] = principal
    return active


async def _account(db, room: str, label: str, now: datetime) -> str:
    """The account that a request to this known name goes to."""
    usual = pool_rules.DIRECTORY[label]
    return (await _active(db, room, now)).get("dot", usual) if label == "DOT" else usual


async def presence(now: datetime, *, skip_task=None, avoid: Collection[str] = ()) -> tuple[dict[str, str], Counter]:
    """Не доверяем имени сессии без подходящего принципала. Занятость считаем по живым данным."""
    room = office_room()
    async with get_session() as s:
        active = await _active(s, room, now, avoid)
        tasks = await s.execute(select(Task.task_id, Task.holder_session, Task.lease_holder)
                                .where(Task.room == room, Task.lease_holder.is_not(None),
                                       Task.lease_until > now))
        load = await reserved_slots(s, room, now, skip_task)
        for task_id, session, holder in tasks:
            if task_id != skip_task:
                load[(session or holder).casefold()] += 1
        return active, load


async def declared_models(db, now: datetime) -> dict[str, str]:
    found = [(principal, session, model) for principal, session, model in (await pm_models.profiles(db, now)).values()
             if pool_rules.in_directory(principal, session)]
    if len({principal for principal, session, _ in found if session == "DOT"}) > 1:
        account = await _account(db, office_room(), "DOT", now)
        found = [entry for entry in found if entry[1] != "DOT" or entry[0] == account]
    by_session: dict[str, set[str]] = {}
    for _, session, model in found:
        by_session.setdefault(session, set()).add(model)
    return {s: options.pop() for s, options in by_session.items() if len(options) == 1}


@dataclass(frozen=True)
class _Route:
    principal: str
    model: str | None
    seen_at: datetime | None = None
    instance_id: str | None = None
    pooled: bool = False
    quota: float | None = None
    fit: int = pm_models.FAMILY  # how the model suits the brief, see pm_models.model_fit

    @property
    def reserve(self) -> bool:
        """A stronger family than the PM recommended."""
        return self.fit == pm_models.STRONGER

    @property
    def below(self) -> bool:
        """A weaker family, or a model that is not known: nobody better was free."""
        return self.fit in (pm_models.WEAKER, pm_models.UNKNOWN_MODEL)


def route_reason(route: _Route) -> str:
    """Why the card went to this session, for the card. Only the model and the facts, not the session name."""
    parts = [f"Назначено по требованиям ТЗ: модель {route.model or 'не заявлена'}"]
    if route.reserve:
        parts.append("более сильный резерв, рекомендованного семейства нет среди свободных")
    if route.fit == pm_models.WEAKER:
        parts.append("модель ниже рекомендованной: более подходящей свободной сессии нет, нужна проверка ОТК")
    if route.fit == pm_models.UNKNOWN_MODEL:
        parts.append("семейство модели не распознано: более подходящей свободной сессии нет, нужна проверка ОТК")
    if route.quota is not None:
        parts.append(f"после карточки останется {route.quota:.0f}% подписки")
    else:
        parts.append("остаток подписки не подтверждён свежим замером")
    parts.append("общий пул" if route.pooled else "своя сессия проекта")
    return ", ".join(parts) + "."


# What else keeps a card waiting, besides pm_models.QUOTA_LOW.
NOBODY, BUSY = "nobody", "busy"


def waiting_for(models: Collection[str], lacking: Counter | None = None) -> str:
    """The reason of a card that waits: no live free session with access whose quota is not surely low."""
    families = " / ".join(name.title() for name in models)
    need = (f"Ожидает исполнителя: нужна живая свободная сессия с доступом к проекту, у которой после карточки "
            f"останется не меньше {pm_models.QUOTA_FLOOR:.0f}% подписки. Предпочтительно {families}.")
    lacking = lacking or Counter()
    found = []
    if lacking[pm_models.QUOTA_LOW]:
        found.append(f"{pm_models.lacking([pm_models.QUOTA_LOW], models)} — {lacking[pm_models.QUOTA_LOW]}")
    if lacking[BUSY]:
        found.append(f"подходящие заняты — {lacking[BUSY]}")
    if not found:
        found.append("нет живой сессии с доступом к проекту")
    return f"{need} Не хватает: {'; '.join(found)}. Подбор повторится автоматически."


async def pm_routes(db, now, project, goal, *, private=None, skip_task=None, manual=None, specialist=None,
                    standby=False, common_pool=False, busy: set[str] | None = None, account=None,
                    avoid: Collection[str] = (), needs: fitness.Needs | None = None,
                    models: Collection[str] = (), lacking: Counter | None = None):
    """Live sessions that can take this card. The project's own executors come first.

    standby returns only the common pool. common_pool adds it after the project's own sessions.
    busy collects suitable sessions that are left out only because of their load.
    account is the one to keep for DOT while its sessions under both accounts listen, avoid is left out.
    needs comes from the card, without it from the words of the goal. A manual or a private choice is not checked.
    models are the families recommended by the PM brief, judged by `pm_models.judge` as on every other hand-out.
    They only order: the family, a stronger reserve, a weaker one and an unknown model, within each a known quota
    before an unknown one, then the earliest finish (the share of busy slots), then the price. Only a quota that is
    surely below QUOTA_FLOOR leaves a session with access out. A session without a declared model takes part.
    lacking counts the sessions with access that are left out (pm_models.QUOTA_LOW, BUSY)."""
    room = office_room()
    private = private_project(project) if private is None else private
    # The owner's choice and a personal card are not judged by the brief.
    models = () if manual or private else tuple(models or ())
    if private or manual:
        needs = fitness.Needs()
    elif needs is None:
        needs = fitness.text_needs(goal, fitness.direct_role(goal), project=project)
    named = project_name(project)
    specialists = [name for name, pattern in SPECIALTIES.get(named, ()) if re.search(pattern, goal, re.I)]
    if specialist and specialist not in specialists:
        specialists.append(specialist)
    fixed = {*specialists, "DOT"}
    if named in PROJECTS.values():
        fixed.add("Acer_" + named)
    # A PM card does not leave out a live session that has declared no model, the rest stays as it was.
    profiles = await pm_models.profiles(db, now, unknown=bool(models))
    if not profiles:
        return {}
    declined = set()
    if skip_task:
        declined = set(await db.scalars(select(Offer.executor_id).where(
            Offer.room == room, Offer.task_id == skip_task, Offer.state == "declined")))
    seen = {(session, principal): at for session, principal, at in await db.execute(
        select(Message.from_session, Message.from_agent, func.max(Message.created_at)).where(
            Message.room == room, Message.created_at.between(now - timedelta(minutes=15), now),
            Message.from_session.is_not(None)).group_by(Message.from_session, Message.from_agent))}
    registrations = {x.executor_id: x for x in await registry_repo.current_executors(db)}
    listening = await _listeners(db, room, now, profiles, registrations)
    for key, at in listening.items():
        seen[key] = max(at, seen.get(key, at))
    leases = await registry_repo.live_leases(db, list(profiles), now)
    reservations = await reserved_slots(db, room, now, skip_task)
    for tid, holder in await db.execute(select(Task.task_id, Task.holder_session).where(
            Task.room == room, Task.lease_holder.is_not(None), Task.lease_until > now,
            Task.holder_instance.is_(None), Task.holder_session.is_not(None))):
        if tid != skip_task:
            reservations[holder.casefold()] += 1
    duplicates = Counter(_name(principal, label) for principal, label, _ in profiles.values())
    held = await pool_limits.closed(db, room, now, skip_task) if standby or common_pool else set()
    ranked = []
    for ident, (principal, label, model) in profiles.items():
        at = seen.get((label, principal))
        if (not at or ident in declined or duplicates[_name(principal, label)] != 1
                or not re.fullmatch(r"[\w.-]{1,128}", label)
                or label in {PM, "PM_Astra_Cloud"} or (
                    label in pool_rules.DIRECTORY and not pool_rules.in_directory(principal, label))
                or manual and label != manual or label == "DOT" and principal in avoid):
            continue
        heard = (label, principal) in listening
        if (private and not (heard and pm_models.private_recipient(principal, label))
                or await pm_access.server_barred(db, project, principal, ident, now)
                or not await fitness.fits(db, ident, needs)):
            continue
        # A watcher of another project has its own cards. It is not an extra executor of this one.
        own = ((label in fixed or label not in pool_rules.DIRECTORY)
               and await pool_rules.own_executor(db, project, ident, now))
        pooled = not private and (standby or not (own or manual or label in fixed))
        # Nobody watches Room for a session outside the fixed directory. A recent message
        # does not prove that it will see a pickup request.
        if own and not heard and not manual and label not in fixed:
            continue
        if pooled and (not (standby or common_pool) or not heard or principal in held
                       or not open_pool.admits(await db.get(Instance, ident), label, now)):
            continue
        reg = registrations.get(ident)
        if reg and (reg.principal != principal or reg.paused_until and reg.paused_until > now
                    or _ready_expired(reg, now) and not heard
                    or limits_exhausted(reg.quota_state, reg.limits or (), now.replace(tzinfo=UTC))):
            continue
        verdict = pm_models.Verdict(pm_models.FAMILY, None)
        if models:
            verdict = await pm_models.judge(db, ident, model, models, (room, skip_task or ""))
            if not verdict.ok:  # the quota is surely below QUOTA_FLOOR
                if lacking is not None:
                    lacking[pm_models.QUOTA_LOW] += 1
                continue
        load = leases.get(ident, 0) + reservations[label.casefold()]
        slots = reg.max_parallel if reg else 1
        if load >= slots:
            if busy is not None:
                busy.add(label)
            if lacking is not None:
                lacking[BUSY] += 1
            continue
        quality = label not in specialists
        price = price_class(reg.runtime) if reg else 0
        # With a brief: the model and the quota, then the earliest finish, the share of busy slots, then the price.
        cost = (*verdict.rank, load / slots, price) if models else (price, load / slots)
        ranked.append((not own, pooled, quality, *cost, now - at, label,
                       _Route(principal, model, at, ident, pooled, verdict.quota, verdict.fit)))
    dots = [entry for entry in ranked if entry[-2].casefold() == "dot"]
    if len(dots) > 1:
        chosen = max(dots, key=lambda entry: ((entry[-2], entry[-1].principal) in listening,
                                              entry[-1].principal == account, entry[-1].seen_at))
        ranked = [entry for entry in ranked if entry is chosen or entry not in dots]
    return {label: route for *_, label, route in sorted(ranked)}


async def _manager() -> str:
    """The coordinator for a card without an executor. Once it is gone, the card goes to the common pool."""
    async with get_session() as db:
        return PM if (await presence_of(db, [PM], utc_naive_now())).get(PM, True) else SERVER_DISPATCHER


async def select_executor(project: str, role: str, goal: str, hint: str = "acer", *,
                          private: bool | None = None, require_profile=False, exclude=(), skip_task=None,
                          inbox_specialist=False, busy: set[str] | None = None,
                          avoid: Collection[str] = (),
                          needs: fitness.Needs | None = None) -> tuple[str, str | None, str]:
    if private_project(project) if private is None else private:
        async with get_session() as db:
            routes = await pm_routes(db, utc_naive_now(), project, goal, private=True, skip_task=skip_task, busy=busy,
                                     avoid=avoid)
        for name, route in routes.items():
            if name not in exclude:
                return name, route.principal, "Подходит по профилю и загрузке"
        return await _manager(), None, pm_models.waiting(True)
    active, load = await presence(utc_naive_now(), skip_task=skip_task, avoid=avoid)
    named = project_name(project)
    candidates = [s for s, pattern in SPECIALTIES.get(named, ()) if re.search(pattern, goal, re.I)]
    if inbox_specialist or role in ("reply", "finance", "personal"):
        candidates.append("Acer_Inbox")
    if named != "Office" or role == "tech":
        candidates.append("Acer_" + named)
    if hint in ("dot", "pm_astra_cloud"):
        candidates.append(LABELS[hint])
    elif role in ("tech", "research"):
        candidates.append("DOT" if role == "tech" else "PM_Astra_Cloud")
    if require_profile:
        async with get_session() as db:
            known = await declared_models(db, utc_naive_now())
        candidates = [s for s in candidates if s not in exclude and s in known]
    needs = fitness.text_needs(goal, role, project=project) if needs is None else needs
    fit: set[tuple[str, str]] = set()
    if needs:
        async with get_session() as db:
            fit = await fitness.fitting(db, needs, utc_naive_now())
    for label in candidates:
        key = label.casefold()
        if label in exclude or key not in active or needs and (key, active[key]) not in fit:
            continue
        if not load[key]:
            return label, active[key], "Подходит по проекту и профилю, на связи, свободен"
        if busy is not None:
            busy.add(label)
    why = "Координатор проверит назначение. Нет свободного специалиста с подтверждённой связью"
    return await _manager(), None, why + (f". {needs}" if needs else "")


async def active_goal(project: str, title: str, goal: str) -> str | None:
    """Повтор прямого поручения с новым ключом формы. Только точное совпадение."""
    async with get_session() as s:
        rows = await s.scalars(select(Task).where(
            Task.room == office_room(), Task.created_by == "office_dashboard",
            Task.project == project, Task.title == title, Task.next_action == goal,
            Task.status.in_(LIVE_STATUSES),
            Task.task_id.startswith("studio-")).order_by(Task.created_at))
        rules = load_rules()
        return next((task.task_id for task in rows if area_of(task, rules) == "personal"), None)
