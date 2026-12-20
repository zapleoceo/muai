"""Личный контур для Входящих и обзора: счета, подтверждённые в Финансах (vera_shared.finance.scope)."""
from __future__ import annotations

from vera_shared.finance import scope

from dashboard.console.finance import bybit, bybit_setup


async def confirmed_refs() -> set[str]:
    mono = await scope.mono_docs()
    async with bybit_setup.active(optional=True):
        return scope.confirmed_refs(mono, bybit.account_scope())
