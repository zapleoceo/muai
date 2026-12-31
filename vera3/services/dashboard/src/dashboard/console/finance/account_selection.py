"""Persist account inclusion by identity across periods and browser sessions."""

from __future__ import annotations

from fastapi import HTTPException

from dashboard.console.finance import balances, overview


async def exclusions(change: balances.Selection, state: dict) -> list[str]:
    report = await overview.read(limit=None, balance_days=30)
    group = report["balances"]["currencies"].get(change.currency, {})
    accounts = {a["account_id"]: a["account"] for a in group.get("accounts", [])}
    accounts.update(
        {
            a["id"]: a["name"]
            for a in report["account_options"]
            if a["currency"] == change.currency and a.get("owner", "self") == "self"
        }
    )
    aliases: dict[str, set[str]] = {}
    for ident, name in accounts.items():
        aliases.setdefault(name.casefold(), set()).add(ident)
    selected = set()
    for value in change.excluded:
        matches = {value} if value in accounts else aliases.get(value.casefold(), set())
        if len(matches) != 1:
            raise HTTPException(
                409, "Список счетов изменился. Обновите страницу и выберите счёт"
            )
        selected.update(matches)
    # Migrate visible legacy names, retaining preferences for accounts absent from this read.
    previous = set(state.get("excluded", [])) - accounts.keys() - aliases.keys()
    return sorted(previous | selected)
