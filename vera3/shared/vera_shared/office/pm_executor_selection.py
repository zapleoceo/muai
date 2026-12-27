"""Admit and rank executors for an automatic PM assignment."""
from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from typing import Any

from vera_shared.office import device_route, pm_executor_profiles, pm_model_fit, pm_owner_choice
from vera_shared.room.personal import is_personal, private_recipient


async def admitted(db: Any, task: Any, ranked: Iterable[str], now: datetime) -> tuple[str, ...]:
    """The sessions of `ranked` that an automatic hand-out of this card may reach, in their order:
    the device rule of the common pool, the owner's choice and what the card needs.

    One check for `eligible` and for `_better_free`: a session that would not get the card
    does not make another one wait for it."""
    from vera_shared.office import common_pool, fitness

    ranked = await common_pool.screen(db, task, tuple(ranked), now)
    return tuple([ident for ident in ranked if not (
        await pm_owner_choice.owner_chose_other(db, task, ident) or await fitness.withheld(db, task, ident))])


async def eligible(db, task, now, ranked):
    if await device_route.requested_machine(db, task):
        return ()
    ranked = await admitted(db, task, ranked, now)
    policy = await pm_owner_choice.policy_for(db, task)
    private = is_personal(task)
    if not policy and not private:
        return ranked
    # A personal card keeps its own rule: only Duet and DOT, nothing is judged.
    manual = (policy or {}).get("manual")
    bound = (policy or {}).get("executor_instance")
    epochs: dict[str, int] = {}
    known = await pm_executor_profiles.profiles(db, now, unknown=True, epochs=epochs)
    if target := pm_owner_choice.selected_target(task, policy or {}):
        if bound:
            if epochs.get(bound) != policy.get("executor_epoch"):
                return ()
            ranked = tuple(ident for ident in ranked if ident == bound)
        else:
            ranked = tuple(ident for ident in ranked if known.get(ident, ())[:2] == target)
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
        rank = pm_model_fit.BEST
        if models:
            verdict = await pm_model_fit.judge(db, ident, model, models, (task.room, task.task_id))
            if not verdict.ok:
                continue
            rank = verdict.rank
        if not manual or label == manual:
            result.append((rank, ident))
    # A stable sort: within one rank the order of the caller stays.
    return tuple(ident for _, ident in sorted(result, key=lambda entry: entry[0]))
