"""Чистое решение по действию: режимы ограничителей + каталог → Decision."""
from __future__ import annotations

from collections.abc import Mapping

from vera_shared.office.policy.action import (
    DEFAULT_MODE,
    Decision,
    GuardAction,
    GuardHit,
    GuardMode,
)
from vera_shared.office.policy.catalog import CATALOG, GuardSpec


def evaluate(action: GuardAction, modes: Mapping[str, GuardMode],
             catalog: tuple[GuardSpec, ...] = CATALOG) -> Decision:
    """Ключ без строки в modes — observe; enforce без доверенного адаптера — тоже observe."""
    if action.as_owner:
        return Decision(allowed=True)
    hits: list[GuardHit] = []
    for spec in catalog:
        if spec.server_side:
            continue
        mode = modes.get(spec.key, DEFAULT_MODE)
        if mode == "enforce" and not spec.enforceable:
            mode = "observe"
        if mode == "off":
            continue
        reason = spec.check(action)
        if reason is not None:
            hits.append(GuardHit(guard_key=spec.key, mode=mode, reason=reason))
    return Decision(allowed=not any(h.mode == "enforce" for h in hits), hits=tuple(hits))
