"""Перенос обязательств из нынешнего календаря (записи bill/payable/receivable и снимок) в 101: чистое сопоставление.

По умолчанию — dry-run: запись только при FINANCE_OBLIGATIONS_IMPORT=apply и явном --apply.
Сверка сравнивает число и суммы по (вид, валюта), а наружу отдаёт только числа строк и «совпало».
"""

from __future__ import annotations

import os
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any

from vera_shared.finance.obligations import MANUAL_SELF, ObligationDraft, PaidSlot
from vera_shared.finance.plan_rules import due_day, floating_text, month_key

FLAG = "FINANCE_OBLIGATIONS_IMPORT"
MODES = ("dry-run", "apply")
LEDGER = {"bill": ("i_owe", "bill"), "payable": ("i_owe", "debt"), "receivable": ("owed_to_me", "debt")}
LEDGER_KIND = {value: key for key, value in LEDGER.items()}
FORECASTS = ("forecast", "awaiting_evidence")

Totals = dict[tuple[str, str], tuple[int, Decimal]]


def mode() -> str:
    value = os.getenv(FLAG, "dry-run").strip().lower() or "dry-run"
    if value not in MODES:
        raise ValueError(f"{FLAG}={value!r}: ожидается dry-run или apply")
    return value


@dataclass
class ImportPlan:
    drafts: list[ObligationDraft] = field(default_factory=list)
    legacy: list[dict[str, Any]] = field(default_factory=list)
    skipped: dict[str, int] = field(default_factory=lambda: defaultdict(int))


def record_scope(row: dict[str, Any], accounts: dict[str, str | None], refs: set[str]) -> str | None:
    """Только явно личные записи: payer и account_owner = self; счёт провайдера — из confirmed_refs."""
    if row.get("payer") != "self" or row.get("account_owner") != "self":
        return None
    name = str(row.get("account") or "").strip().casefold()
    ref = accounts.get(name) if name else None
    if ref is None:
        return MANUAL_SELF
    return ref if ref in refs else None


def record_draft(row: dict[str, Any], scope_ref: str) -> ObligationDraft:
    direction, kind = LEDGER[row["kind"]]
    amount, day = Decimal(str(row["amount"])), date.fromisoformat(row["day"])
    common = {"direction": direction, "kind": kind, "title": row["title"], "currency": row["currency"],
              "scope_ref": scope_ref, "source": "migration", "confidence": 1.0, "origin_ref": "ledger:" + row["id"]}
    if row.get("repeat") == "monthly":
        paid = tuple(PaidSlot(month, due_day(month, day.day), amount) for month in sorted(row.get("payments") or {}))
        schedule = {"period": "monthly", "day": day.day, "start": month_key(day), "amount": str(amount)}
        return ObligationDraft(**common, schedule=schedule, paid=paid)
    schedule = {"period": "once", "due_on": day.isoformat(), "amount": str(amount)}
    if row.get("settled"):
        return ObligationDraft(**common, schedule=schedule, total_amount=amount, remaining_amount=Decimal(0),
                               status="closed", paid=(PaidSlot("once", day, amount),))
    return ObligationDraft(**common, schedule=schedule, total_amount=amount, remaining_amount=amount)


def forecast_draft(month: str, entry: dict[str, Any]) -> ObligationDraft | None:
    """Ожидаемый приход из снимка — «Мне должны» с плавающим сроком и ориентировочной суммой."""
    if entry.get("status") not in FORECASTS or not entry.get("currency") or entry.get("min") is None:
        return None
    latest = date.fromisoformat(entry["end"])
    schedule = {"period": "once", "due_latest": latest.isoformat(), "due_text": floating_text(latest),
                "amount": str(entry["min"]), "estimate": True}
    return ObligationDraft(
        direction="owed_to_me", kind="salary" if entry.get("category") == "salary" else "other",
        title=entry["title"], currency=entry["currency"], scope_ref=MANUAL_SELF, source="migration",
        confidence=0.5, schedule=schedule, origin_ref=f"calendar:{month}:{entry['key']}")


def build(rows: Iterable[dict[str, Any]], snapshot: dict[str, Any] | None,
          accounts: dict[str, str | None], refs: set[str]) -> ImportPlan:
    plan = ImportPlan()
    for row in rows:
        if row.get("kind") not in LEDGER:
            continue
        if row.get("archived") or row.get("reopened"):
            plan.skipped["archived"] += 1
            continue
        scope_ref = record_scope(row, accounts, refs)
        if scope_ref is None:
            plan.skipped["scope"] += 1
            continue
        plan.legacy.append(row)
        plan.drafts.append(record_draft(row, scope_ref))
    for entry in (snapshot or {}).get("incomes", []):
        draft = forecast_draft(snapshot["month"], entry)  # type: ignore[index]
        if draft is None:
            plan.skipped["forecast"] += 1
        else:
            plan.drafts.append(draft)
    plan.skipped = dict(plan.skipped)
    return plan


def legacy_totals(rows: Iterable[dict[str, Any]]) -> Totals:
    totals: dict[tuple[str, str], list] = defaultdict(lambda: [0, Decimal(0)])
    for row in rows:
        bucket = totals[row["kind"], row["currency"]]
        bucket[0] += 1
        bucket[1] += Decimal(str(row["amount"]))
    return {key: (count, amount) for key, (count, amount) in totals.items()}


def draft_totals(drafts: Iterable[ObligationDraft]) -> Totals:
    return legacy_totals(
        {"kind": LEDGER_KIND[d.direction, d.kind], "currency": d.currency, "amount": d.schedule["amount"]}  # type: ignore[index]
        for d in drafts if (d.origin_ref or "").startswith("ledger:"))


def parity(legacy: Totals, migrated: Totals) -> list[dict[str, Any]]:
    """Без сумм: число строк с обеих сторон и признак совпадения сумм."""
    return [{"kind": kind, "currency": currency, "legacy": legacy.get((kind, currency), (0, 0))[0],
             "migrated": migrated.get((kind, currency), (0, 0))[0],
             "match": legacy.get((kind, currency)) == migrated.get((kind, currency))}
            for kind, currency in sorted({*legacy, *migrated})]
