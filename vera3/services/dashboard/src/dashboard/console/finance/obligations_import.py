"""Перенос «Я должен» / «Мне должны» из календаря в таблицы 101 (часть F7). KV только читается.

Запуск: python -m dashboard.console.finance.obligations_import [--apply | --undo <партия>]
Без FINANCE_OBLIGATIONS_IMPORT=apply и --apply — dry-run: отчёт без записи.
В журнал и в отчёт идут только числа строк и признаки совпадения — ни сумм, ни названий.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import uuid
from collections.abc import Awaitable, Callable
from datetime import date
from typing import Any

from vera_shared.db.engine import close_engine, init_engine
from vera_shared.finance import obligations, plan_repo, repo
from vera_shared.finance import obligations_import as importer

from dashboard.console.finance import calendar_api, ledger, scope
from dashboard.console.studio_team import state as st

log = logging.getLogger(__name__)
RefsProvider = Callable[[], Awaitable[set[str]]]


async def _write(plan: importer.ImportPlan, refs: RefsProvider, today: date) -> dict[str, Any]:
    batch = f"f7-{today.isoformat()}-{uuid.uuid4().hex[:8]}"
    # Контур перечитывается прямо перед записью: счёт, снятый с подтверждения после отбора, не попадёт.
    fresh = await refs()
    written = out_of_scope = repaired = 0
    for draft in plan.drafts:
        result = await obligations.upsert_obligation(draft, fresh, batch)
        if result is None:
            out_of_scope += 1
            continue
        ident, created = result
        written += created
        # Пересчёт и для уже перенесённых: если прошлый запуск оборвался между записью
        # обязательства и его планом, повтор достроит план. Правки владельца пересчёт не трогает.
        change = await plan_repo.rebuild_plan(ident, today)
        repaired += not created and change["inserted"] > 0
    tables = importer.parity(importer.legacy_totals(plan.legacy), await obligations.migrated_totals())
    return {"batch": batch, "written": written, "repaired": repaired, "out_of_scope_at_write": out_of_scope,
            "parity_tables": tables}


async def run(apply: bool = False, today: date | None = None, refs: RefsProvider = scope.confirmed_refs) -> dict[str, Any]:
    current = importer.mode()
    today = today or ledger.today()
    plan = importer.build(await st.rows(ledger.STORE), await st.find(calendar_api._SNAPSHOT, "latest"),
                          await repo.account_refs(), await refs())
    report: dict[str, Any] = {
        "mode": "apply" if apply and current == "apply" else "dry-run",
        "candidates": len(plan.drafts), "skipped": plan.skipped, "written": 0,
        "parity": importer.parity(importer.legacy_totals(plan.legacy), importer.draft_totals(plan.drafts)),
    }
    if report["mode"] == "apply":
        report.update(await _write(plan, refs, today))
    log.info("obligations import: mode=%s candidates=%d skipped=%s written=%d", report["mode"],
             report["candidates"], report["skipped"], report["written"])
    return report


async def _main(apply: bool, undo: str) -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    await init_engine()
    try:
        report = await obligations.undo_import(undo) if undo else await run(apply)
        print(json.dumps(report, ensure_ascii=False, indent=1))
    finally:
        await close_engine()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Перенос обязательств из календаря (F7)")
    parser.add_argument("--apply", action="store_true", help="записать (нужен ещё FINANCE_OBLIGATIONS_IMPORT=apply)")
    parser.add_argument("--undo", default="", help="точно откатить партию переноса")
    args = parser.parse_args()
    asyncio.run(_main(args.apply, args.undo))
