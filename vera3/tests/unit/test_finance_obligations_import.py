"""Перенос обязательств F7 из календаря: личный контур по списку, сопоставление, сверка без сумм, dry-run по умолчанию."""
from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest
from vera_shared.finance import obligations_import as importer
from vera_shared.finance.obligations import MANUAL_SELF

ACCOUNTS = {"mono · мои": "mono:k1", "mono · мамины": "mono:k2", "наличные": None}
REFS = {"mono:k1"}


def rec(ident: str, kind: str = "payable", **kw) -> dict:
    return {"id": ident, "kind": kind, "day": "2026-12-10", "amount": "100", "currency": "USD", "title": "Т " + ident,
            "account": "", "payer": "self", "account_owner": "self", "archived": False, **kw}


def test_flag_off_by_default_is_dry_run(monkeypatch):
    monkeypatch.delenv(importer.FLAG, raising=False)
    assert importer.mode() == "dry-run"
    monkeypatch.setenv(importer.FLAG, "apply")
    assert importer.mode() == "apply"
    monkeypatch.setenv(importer.FLAG, "yes")
    with pytest.raises(ValueError):
        importer.mode()


def test_scope_is_an_explicit_allowlist():
    assert importer.record_scope(rec("a"), ACCOUNTS, REFS) == MANUAL_SELF
    assert importer.record_scope(rec("a", account="Наличные"), ACCOUNTS, REFS) == MANUAL_SELF
    assert importer.record_scope(rec("a", account="Mono · Мои"), ACCOUNTS, REFS) == "mono:k1"
    assert importer.record_scope(rec("a", account="Mono · Мамины"), ACCOUNTS, REFS) is None
    assert importer.record_scope(rec("a", payer="other"), ACCOUNTS, REFS) is None
    missing = rec("a")
    del missing["account_owner"]
    assert importer.record_scope(missing, ACCOUNTS, REFS) is None


def test_mapping_of_ledger_kinds():
    once = importer.record_draft(rec("p"), MANUAL_SELF)
    assert (once.direction, once.kind, once.total_amount, once.remaining_amount, once.status) == (
        "i_owe", "debt", Decimal(100), Decimal(100), "active")
    assert once.origin_ref == "ledger:p" and once.schedule == {"period": "once", "due_on": "2026-12-10", "amount": "100"}
    paid = importer.record_draft(rec("r", "receivable", settled="2026-12-11"), MANUAL_SELF)
    assert (paid.direction, paid.status, paid.remaining_amount) == ("owed_to_me", "closed", 0)
    assert [(p.slot, p.amount) for p in paid.paid] == [("once", Decimal(100))]
    bill = importer.record_draft(rec("b", "bill", repeat="monthly", day="2026-10-31",
                                     payments={"2026-11": "2026-11-29"}), MANUAL_SELF)
    assert bill.schedule == {"period": "monthly", "day": 31, "start": "2026-10", "amount": "100"}
    assert [(p.slot, p.due_on) for p in bill.paid] == [("2026-11", date(2026, 11, 30))]
    assert bill.total_amount is None


def test_build_skips_and_counts_and_parity_has_no_amounts():
    rows = [rec("p"), rec("b", "bill"), rec("x", archived=True), rec("o", payer="other"), rec("e", "expense"),
            rec("m", account="Mono · Мамины"), rec("g", "receivable", currency="UAH", amount="7.5")]
    snapshot = {"month": "2026-12", "incomes": [
        {"key": "projection-1", "title": "Зарплата", "currency": "USD", "category": "salary", "end": "2026-12-12",
         "min": "900", "status": "forecast"},
        {"key": "salary-date-only", "title": "Зарплата", "currency": None, "min": None, "status": "forecast"},
        {"key": "r1", "title": "Пришло", "currency": "USD", "min": None, "status": "received"}]}
    plan = importer.build(rows, snapshot, ACCOUNTS, REFS)
    assert plan.skipped == {"archived": 1, "scope": 2, "forecast": 2}
    assert [d.origin_ref for d in plan.drafts] == ["ledger:p", "ledger:b", "ledger:g", "calendar:2026-12:projection-1"]
    forecast = plan.drafts[-1]
    assert (forecast.direction, forecast.kind, forecast.schedule["due_text"]) == (
        "owed_to_me", "salary", "крайний срок 12.12.2026")
    report = importer.parity(importer.legacy_totals(plan.legacy), importer.draft_totals(plan.drafts))
    assert report == [{"kind": "bill", "currency": "USD", "legacy": 1, "migrated": 1, "match": True},
                      {"kind": "payable", "currency": "USD", "legacy": 1, "migrated": 1, "match": True},
                      {"kind": "receivable", "currency": "UAH", "legacy": 1, "migrated": 1, "match": True}]
    assert "100" not in repr(report) and "7.5" not in repr(report)
    broken = importer.parity({("bill", "USD"): (1, Decimal(100))}, {("bill", "USD"): (1, Decimal(99))})
    assert broken[0]["match"] is False
    assert importer.build([], None, ACCOUNTS, REFS).drafts == []
