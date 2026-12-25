"""Resolve registered PM executors and keep private work with Duet and DOT."""
from __future__ import annotations

import re
from collections.abc import Collection, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, or_, select

from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_office_registry import OfficeExecutorReportRow as Report
from vera_shared.db.models_office_registry import OfficeExecutorRow as Reg
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.office import device_route, pm_access, pm_presence
from vera_shared.office.dispatcher_names import DISPATCHERS
from vera_shared.office.intake_common import office_room
from vera_shared.office.self_pickup import is_self_pickup
from vera_shared.room.personal import is_personal, private_recipient
from vera_shared.room.task_fields import ASSIGNED

CLASSES = {
    "simple": ("terra", "haiku"),
    "standard": ("sonnet", "sol"),
    "complex": ("astra", "opus"),
}


_FAMILY = re.compile(r"(?<![a-z])(terra|sol|astra|haiku|sonnet|opus|fable)(?![a-z])")
# A model ID without a family word, as the session declared it. It ranks as the weakest family
# it may be, so it never claims more than it is.
_BARE = ((re.compile(r"(?<![\w.])gpt-6\.1(?![\w.])"), "terra"),)


def family(model: str) -> str | None:
    """The family a model ID names, also in an unusual spelling: `gpt-6.1-terra`,
    `claude-sonnet-5-5`, `opus`, `Claude Opus 5.6`, `codex-sub/gpt-6.2-sol-high`,
    `claude-fable-5-2`. None: no family, or two of them."""
    found = set(_FAMILY.findall(model.casefold()))
    return found.pop() if len(found) == 1 else None


def _ranked_family(model: str) -> str | None:
    """family, and for a bare ID of _BARE the weakest family it may be."""
    found = family(model)
    if found is None and not _FAMILY.search(model.casefold()):
        found = next((name for pattern, name in _BARE if pattern.search(model.casefold())), None)
    return found


# A session whose subscription surely keeps less than this share after the card does not get it.
QUOTA_FLOOR = 10.0
# A session that suits the brief less waits this long for a better free one, then takes the card.
FALLBACK_AFTER = timedelta(minutes=30)
# How a model suits the brief. It orders the candidates and never leaves one out.
FAMILY, STRONGER, WEAKER, UNKNOWN_MODEL = 0, 1, 2, 3
# What a session lacks: QUOTA_LOW leaves it out, MODEL and QUOTA_UNKNOWN only put it lower.
MODEL, QUOTA_UNKNOWN, QUOTA_LOW = "model", "quota_unknown", "quota_low"
_LEVELS = {name: level for level, names in enumerate(CLASSES.values()) for name in names}
# Fable is no class of a brief. It stands above complex: a stronger reserve for every card.
_LEVELS["fable"] = len(CLASSES)


def model_fit(model: str | None, models: Collection[str]) -> int:
    """FAMILY: a recommended family, STRONGER: a stronger reserve, WEAKER: a weaker one,
    UNKNOWN_MODEL: no family is known. Without a brief every model is FAMILY."""
    levels = [_LEVELS[name] for name in models if name in _LEVELS]
    if not levels:
        return FAMILY
    found = _ranked_family(model) if model else None
    if found is None:
        return UNKNOWN_MODEL
    if found in models:
        return FAMILY
    return STRONGER if _LEVELS[found] > min(levels) else WEAKER


def shortfall(model: str | None, models: Collection[str]) -> int:
    """How many classes a WEAKER model stands below the brief: Haiku is further from Opus than Sonnet. 0 otherwise."""
    if model_fit(model, models) != WEAKER:
        return 0
    return min(_LEVELS[name] for name in models if name in _LEVELS) - _LEVELS[_ranked_family(model or "") or ""]


def _naive(at: datetime) -> datetime:
    return at.astimezone(UTC).replace(tzinfo=None) if at.utcoffset() is not None else at


def waited(since: datetime | None, now: datetime) -> bool:
    """The card has waited long enough for its family: a weaker session with access may take it."""
    return since is not None and _naive(now) - _naive(since) >= FALLBACK_AFTER


@dataclass(frozen=True)
class Verdict:
    """fit: FAMILY, STRONGER, WEAKER or UNKNOWN_MODEL. quota: the share of the subscription left
    after the card, None unknown. short: see `shortfall`."""
    fit: int
    quota: float | None
    short: int = 0

    @property
    def ok(self) -> bool:
        """Only a share that is surely below QUOTA_FLOOR leaves the session out."""
        return self.quota is None or self.quota >= QUOTA_FLOOR

    @property
    def rank(self) -> tuple[int, int, bool]:
        """Lower is better: the model first, of two weaker ones the nearer, then a known quota before an unknown one."""
        return self.fit, self.short, self.quota is None

    @property
    def lack(self) -> tuple[str, ...]:
        found = [MODEL] if self.fit in (WEAKER, UNKNOWN_MODEL) else []
        if self.quota is None:
            found.append(QUOTA_UNKNOWN)
        elif self.quota < QUOTA_FLOOR:
            found.append(QUOTA_LOW)
        return tuple(found)


BEST = (FAMILY, 0, False)


async def judge(db: Any, ident: str, model: str | None, models: Collection[str],
                card: tuple[str, str]) -> Verdict:
    """One rule for every hand-out of a PM card: the first choice, an offer, a return, a self-pickup.

    The quota is that of `batch_quota.share_left`: fresh, of the whole account, with its cards in
    hand. The model, an unknown quota and an old measurement only put the session lower."""
    from vera_shared.office import batch_quota

    return Verdict(model_fit(model, models), await batch_quota.share_left(db, ident, card),
                   shortfall(model, models))


def lacking(lack: Iterable[str], models: Collection[str]) -> str:
    """The words for what a session lacks, without its name."""
    families = " / ".join(name.title() for name in models)
    words = {MODEL: f"модель ниже {families} или не распознана",
             QUOTA_UNKNOWN: "остаток подписки не подтверждён свежим замером",
             QUOTA_LOW: f"после карточки останется меньше {QUOTA_FLOOR:.0f}% подписки"}
    return ", ".join(words[one] for one in lack if one in words)


async def _requested(db: Any, labels: Collection[str], skip: tuple[str, str]) -> dict[str, int]:
    """Cards that wait for a session to take them: they hold its slot as a lease does."""
    if not labels:
        return {}
    names = [label.casefold() for label in labels]
    rows = await db.execute(select(func.lower(Task.responsible), func.count()).where(
        Task.room == skip[0], Task.task_id != skip[1], Task.status == "open",
        Task.lease_holder.is_(None), func.lower(Task.responsible).in_(names)
    ).group_by(func.lower(Task.responsible)))
    return {label: int(count) for label, count in rows}


async def admitted(db: Any, task: Any, ranked: Iterable[str], now: datetime) -> tuple[str, ...]:
    """The sessions of `ranked` that an automatic hand-out of this card may reach, in their order:
    the device rule of the common pool, the owner's choice and what the card needs.

    One check for `eligible` and for `_better_free`: a session that would not get the card
    does not make another one wait for it."""
    from vera_shared.office import common_pool, fitness

    ranked = await common_pool.screen(db, task, tuple(ranked), now)
    return tuple([ident for ident in ranked if not (
        await owner_chose_other(db, task, ident) or await fitness.withheld(db, task, ident))])


async def _better_free(db: Any, known: dict[str, tuple[str, str, str | None]], ident: str,
                       rank: tuple[int, int, bool], models: Collection[str], task: Any,
                       now: datetime) -> bool:
    """Another free session that would get this card suits the brief better, so this one leaves
    the card to it.

    Free: its leases and the cards it was asked to take leave a slot of its registration.
    Would get it: `pm_reach`, the rule of `selection.pm_routes`, then `admitted`, and with the
    batches on a proven room in its subscription, without which the queue gives it nothing."""
    from vera_shared.office import batch_quota, common_pool, pm_reach
    from vera_shared.office.registry import registry_repo

    card = (task.room, task.task_id)
    others = [one for one in known if one != ident]
    if not others:
        return False
    leases = await registry_repo.live_leases(db, others, now)
    asked = await _requested(db, [known[one][1] for one in others], card)
    free = []
    for one in others:
        reg = await db.get(Reg, one)
        slots = reg.max_parallel if reg else 1
        if leases.get(one, 0) + asked.get(known[one][1].casefold(), 0) < slots:
            free.append(one)
    if not free:
        return False
    # A personal card is never judged, so it does not come here.
    reach = await pm_reach.look(db, task.room, now, task.project, known, task_id=task.task_id, private=False,
                                pool=bool(common_pool.evidence(task.project, task.task_id, False)))
    fixed = pm_reach.watchers(task.project, f"{task.title or ''} {task.next_action or ''}")
    reachable = [one for one in free if await reach.way(db, one, fixed=fixed)]
    for one in await admitted(db, task, reachable, now):
        verdict = await judge(db, one, known[one][2], models, card)
        if verdict.ok and verdict.rank < rank and await batch_quota.Gate(one).opens(db, card):
            return True
    return False


async def profiles(db, now: datetime, *,
                   unknown: bool = False) -> dict[str, tuple[str, str, str | None]]:
    """Instance -> principal, session, declared model. Never guess from the session name.

    unknown: also a live session that has declared no model, with None, for a PM card that only
    ranks it lower and for a personal card. Every other reader needs the declared model."""
    latest = (select(Report.id).where(Report.executor_id == Instance.instance_id)
              .order_by(Report.at.desc(), Report.id.desc())
              .limit(1).correlate(Instance).scalar_subquery())
    query = (select(Instance, Reg, Report.at, Report.body)
             .outerjoin(Reg, Reg.executor_id == Instance.instance_id)
             .outerjoin(Report, Report.id == latest)
             .where(or_(Instance.last_seen_at.between(now - timedelta(minutes=15), now),
                        Report.at.between(now - timedelta(minutes=30), now)))
             .execution_options(populate_existing=True))
    found = {}
    for inst, reg, at, body in await db.execute(query):
        info = inst.client_info or {}
        session = info.get("session") or inst.label
        if not isinstance(session, str) or not session:
            continue
        registered_recently = now - timedelta(minutes=15) <= inst.last_seen_at <= now
        model = info.get("executor_model") if registered_recently else None
        current = reg and reg.epoch == inst.epoch and reg.principal == inst.principal
        seen = max(inst.last_seen_at, reg.last_seen_at) if current else inst.last_seen_at
        if pm_presence.detached(info, inst.epoch, seen, now):
            continue
        if current:
            if (reg.status in {"disabled", "offline", "sleeping", "quota"}
                    or reg.quota_state == "exhausted" or (reg.paused_until and reg.paused_until > now)):
                continue
            if at and now - timedelta(minutes=30) <= at <= now and isinstance(reg.model, dict):
                declared = reg.model.get("declared")
                if declared and (body or {}).get("model") == reg.model:
                    model = declared
        if isinstance(model, str) and model:
            found[inst.instance_id] = (inst.principal, session, model)
        elif unknown:
            found[inst.instance_id] = (inst.principal, session, None)
    return found


async def policy_for(db, task) -> dict | None:
    if getattr(task, "created_by", None) != "office_dashboard" or task.room != office_room():
        return None
    item = await db.get(Item, ("office_pm", task.task_id))
    if not item or not item.body.get("models"):
        return None
    # New PM cards are linked by the server key. Editing task refs cannot drop access checks.
    if "access_required" not in item.body and not any(
            isinstance(ref, dict) and ref.get("ref") == "office_pm:" + task.task_id
            for ref in task.refs or []):
        return None
    if await owner_assigned(db, task):
        return {**item.body, "manual": task.responsible}
    return item.body


async def owner_assigned(db, task) -> bool:
    """Identify a human assignment without using the coordinator label as authorization."""
    if not task.responsible:
        return False
    last = await db.scalar(select(Event).where(
        Event.room == task.room, Event.task_id == task.task_id, Event.kind == "metadata_updated",
        Event.data["after"]["responsible"].as_string().is_not(None)
    ).order_by(Event.id.desc()).limit(1))
    if (last and last.source_kind == "human"
            and task.responsible == last.data["after"]["responsible"]
            and last.data.get("before", {}).get("responsible") != task.responsible):
        return True
    if task.waiting_reason == ASSIGNED:
        return True
    initial = await db.scalar(select(Event.data["assigned_to"].as_string()).where(
        Event.room == task.room, Event.task_id == task.task_id, Event.kind == "created"
    ).order_by(Event.id).limit(1))
    return initial == task.responsible


async def owner_chose_other(db, task, instance_id: str) -> bool:
    """The owner has named the executor, and this session does not belong to it."""
    if task.responsible in DISPATCHERS or not await owner_assigned(db, task):
        return False
    inst = await db.get(Instance, instance_id)
    return not inst or task.responsible not in (
        (inst.client_info or {}).get("session") or inst.label, inst.principal)


def waiting(private: bool = False) -> str:
    if private:
        return "Личные и семейные карточки берут только Дуэт и DOT. Нужна их свободная сессия, которая слушает Room."
    return "Нужен свободный зарегистрированный исполнитель. Подбор повторится автоматически."


async def eligible(db, task, now, ranked):
    if await device_route.requested_machine(db, task):
        return ()
    ranked = await admitted(db, task, ranked, now)
    policy = await policy_for(db, task)
    private = is_personal(task)
    if not policy and not private:
        return ranked
    # A personal card keeps its own rule: only Duet and DOT, nothing is judged.
    known = await profiles(db, now, unknown=True)
    manual = (policy or {}).get("manual")
    # The owner's own choice is not judged. Any other hand-out is ordered by the brief,
    # as in pm_routes.
    models = () if manual or private else (policy or {}).get("models") or ()
    result = []
    for ident in ranked:
        if ident not in known:
            continue
        principal, label, model = known[ident]
        if private and not private_recipient(principal, label):
            continue
        rank = BEST
        if models:
            verdict = await judge(db, ident, model, models, (task.room, task.task_id))
            if not verdict.ok:
                continue
            rank = verdict.rank
        if not manual or label == manual:
            result.append((rank, ident))
    # A stable sort: within one rank the order of the caller stays.
    return tuple(ident for _, ident in sorted(result, key=lambda entry: entry[0]))


async def private_refusal(db, task, agent, session, identity) -> str | None:
    """Who may hold a personal card, or be told about it."""
    if not is_personal(task) or task.room != office_room():
        return None
    # The account is shared, so the session name comes from the verified instance, not from the request.
    inst = await db.get(Instance, identity.instance_id) if identity else None
    label = ((inst.client_info or {}).get("session") if inst and inst.principal == agent
             and inst.epoch == identity.epoch and session in (None, "DOT") else None)
    if private_recipient(agent, label):
        return None
    return "Личный контур: такие карточки берут только Дуэт и DOT."


async def refusal(db, task, now, agent, session, identity, *, chosen: bool = False,
                  explicit: bool = False) -> str | None:
    # The lease boundary, whether the worker used next, an explicit claim, handoff or an offer.
    from vera_shared.office import common_pool

    # chosen: the owner handed the card over, which is an assignment. explicit: a claim by task_id.
    ident = identity.instance_id if identity else None
    if ident:
        reg = await db.get(Reg, ident, populate_existing=True)
        if (reg and reg.epoch == identity.epoch and reg.principal == agent
                and reg.paused_until and reg.paused_until > now):
            return "Этот экземпляр исполнителя на паузе; карточка доступна другим."
    if not chosen and await common_pool.device_refuses(db, task, agent, session, ident, now, explicit=explicit):
        return "common_pool_closed: " + common_pool.DEVICE
    if task.room == office_room() and await pm_access.server_barred(db, task.project, agent, ident, now):
        return "project_access_required: серверный исполнитель работает только в проектах, которые ему настроены."
    if private := await private_refusal(db, task, agent, session, identity):
        return private
    machine = await device_route.requested_machine(db, task)
    if machine and is_self_pickup(task.project):
        # Nobody hands the card out, so there is no binding. The registered computer decides.
        inst = await db.get(Instance, ident) if ident else None
        own = (inst.client_info or {}).get("session") if inst else None
        if not own or not await device_route.machine_access(
                db, task, machine, ident, identity.epoch, own, now):
            return "Нужна сессия на названном устройстве с подтверждённым доступом к проекту."
    elif machine:
        binding = await device_route.current_binding(db, task)
        if (not identity or not binding or binding["device_route"] != machine
                or binding.get("instance") != identity.instance_id
                or binding.get("epoch") != identity.epoch
                or binding.get("recipient") != agent
                or not session or session != task.responsible
                or session != binding.get("responsible")
                or binding.get("fence") != task.fencing_token
                or not binding.get("until") or now >= datetime.fromisoformat(binding["until"])
                or not await device_route.machine_access(
                    db, task, machine, identity.instance_id, identity.epoch, session, now)):
            return "Нужен назначенный исполнитель и действующий доступ к устройству."
    policy = await policy_for(db, task)
    if not policy:
        return None
    private = is_personal(task)
    known = await profiles(db, now, unknown=True)
    manual = policy.get("manual")
    choices = [ident for ident, (principal, label, _) in known.items()
               if principal == agent and (identity is None or identity.instance_id == ident)
               and (session == label or (identity is not None and not session))
               and (not manual or label == manual)]
    models = () if manual or private else policy.get("models") or ()
    if choices and models:
        # A self-pickup and an explicit claim follow the order of every other hand-out. A session
        # that suits the brief less leaves the card to a better free one, FALLBACK_AFTER at most.
        card, deferred = (task.room, task.task_id), False
        for ident in choices:
            verdict = await judge(db, ident, known[ident][2], models, card)
            if not verdict.ok:
                continue
            # The session the card was handed to keeps it: it was chosen by the same order.
            handed = known[ident][1] == task.responsible
            if (verdict.rank == BEST or handed or waited(task.created_at, now)
                    or not await _better_free(db, known, ident, verdict.rank, models, task, now)):
                return None
            deferred = True
        if not deferred:
            return "pm_requirements: " + lacking([QUOTA_LOW], models) + "."
        minutes = FALLBACK_AFTER.total_seconds() / 60
        return ("pm_requirements: свободна сессия, которая лучше подходит по ТЗ. "
                f"Карточка ждёт её не дольше {minutes:.0f} минут с создания.")
    if choices:
        return None
    if manual:
        return f"Владелец назначил {manual}. Подтвердите сессию через room_executor_register."
    return "Подтвердите сессию через room_executor_register или office_report."
