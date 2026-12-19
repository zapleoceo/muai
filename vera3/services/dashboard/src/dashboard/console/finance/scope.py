"""Личный контур для Входящих и обзора: счета, подтверждённые в Финансах (vera_shared.finance.scope)."""
from __future__ import annotations

from vera_shared.finance import scope

from dashboard.console.finance import bybit


async def confirmed_refs() -> set[str]:
    return scope.confirmed_refs(await scope.mono_docs(), bybit.account_scope())
