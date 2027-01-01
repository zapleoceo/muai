"""Правила плана платежей F7: места по правилу, плавающий срок, остаток долга, правка владельца не затирается."""
from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest
from vera_shared.finance import plan_rules
from vera_shared.finance.plan_rules import Existing, Slot, desired, merge

TODAY = date(2026, 12, 19)
MONTHLY = {"period": "monthly", "day": 31, "start": "2026-11", "amount": "40"}


def test_monthly_slots_clamp_day_and_stop_at_horizon():
    slots = desired(MONTHLY, None, TODAY)
    assert [s.slot for s in slots] == ["2026-11", "2026-12", "2027-01", "2027-02", "2027-03"]
    assert slots[0].due_on == date(2026, 11, 30) and slots[3].due_on == date(2027, 2, 28)
    assert all(s.amount == Decimal(40) and not s.amount_is_estimate for s in slots)
    assert [s.slot for s in desired({**MONTHLY, "until": "2026-12"}, None, TODAY)] == ["2026-11", "2026-12"]


def test_debt_remainder_caps_last_payment_and_skips_held_slots():
    slots = desired(MONTHLY, Decimal(90), TODAY, skip=frozenset({"2026-11"}))
    assert [(s.slot, s.amount) for s in slots] == [("2026-12", 40), ("2027-01", 40), ("2027-02", 10)]
    assert desired(MONTHLY, Decimal(0), TODAY) == []


def test_monthly_debt_ends_with_the_remainder_however_far_the_horizon():
    rule = {"period": "monthly", "day": 15, "start": "2027-01", "amount": "120"}
    slots = desired(rule, Decimal(500), TODAY, horizon=24)
    assert [(s.slot, s.amount) for s in slots] == [
        ("2027-01", 120), ("2027-02", 120), ("2027-03", 120), ("2027-04", 120), ("2027-05", 20)]
    assert [s.amount for s in desired({**rule, "until": "2027-02"}, Decimal(500), TODAY, horizon=24)] == [120, 120]


def test_floating_due_is_text_and_sorts_by_latest_day():
    [slot] = desired({"period": "once", "due_latest": "2027-01-15", "amount": "100", "estimate": True}, None, TODAY)
    assert slot.due_on is None and slot.due_text == "крайний срок 15.01.2027"
    assert slot.sort_day == date(2027, 1, 15) and slot.amount_is_estimate
    [fixed] = desired({"period": "once", "due_on": "2026-12-01", "amount": "100"}, Decimal(30), TODAY)
    assert (fixed.due_on, fixed.amount) == (date(2026, 12, 1), Decimal(30))
    assert desired({"period": "once", "due_on": "2026-12-01"}, Decimal(0), TODAY) == []
    assert desired({"period": "once", "due_on": "2026-12-01"}, None, TODAY, skip=frozenset({"once"})) == []
    assert desired(None, None, TODAY) == []


def test_unknown_period_and_bad_day_are_refused():
    with pytest.raises(ValueError):
        desired({"period": "weekly"}, None, TODAY)
    with pytest.raises(ValueError):
        desired({**MONTHLY, "day": 0}, None, TODAY)


def test_status_by_due_day():
    assert [plan_rules.status_for(d, TODAY) for d in (date(2026, 12, 18), TODAY, date(2026, 12, 20))] == [
        "overdue", "due", "planned"]
    assert plan_rules.add_months("2026-12", 1) == "2027-01" and plan_rules.add_months("2027-01", -1) == "2026-12"


def _item(ident: int, slot: Slot, status: str = "planned", by: str = "rule") -> Existing:
    return Existing(ident, slot, status, by)


def test_rebuild_is_idempotent_and_never_touches_owner_or_paid_rows():
    want = desired(MONTHLY, None, TODAY)
    first = merge([], want, TODAY)
    assert len(first.insert) == 5 and not first.update and not first.cancel
    existing = [_item(i, slot, status) for i, (slot, status) in enumerate(first.insert)]
    assert merge(existing, want, TODAY).empty
    owner_slot = Slot("2027-01", date(2027, 1, 5), None, None, Decimal(1), False)
    existing[2] = _item(2, owner_slot, by="owner")
    existing[0] = _item(0, existing[0].slot, "paid")
    change = merge(existing, [], TODAY)
    assert change.cancel == [1, 3, 4] and not change.update and not change.insert


def test_rule_change_updates_open_rows_and_revives_cancelled():
    old = desired(MONTHLY, None, TODAY)[1]
    new = desired({**MONTHLY, "amount": "50"}, None, TODAY)[1]
    assert merge([_item(7, old, "due")], [new], TODAY).update == [(7, new, "planned")]
    assert merge([_item(7, new, "cancelled")], [new], TODAY).update == [(7, new, "planned")]
    assert merge([_item(7, new, "cancelled", by="owner")], [new], TODAY).empty


def test_explicit_month_wide_schedule_has_no_exact_payment_day():
    slots = desired({"period": "monthly", "window": "month", "start": "2027-01",
                     "until": "2027-02", "amount": "100"}, None, TODAY)
    assert [(slot.due_on, slot.due_latest, slot.amount) for slot in slots] == [
        (None, date(2027, 1, 31), Decimal("100")),
        (None, date(2027, 2, 28), Decimal("100"))]
    [once] = desired({"period": "once", "due_earliest": "2027-01-01",
                      "due_latest": "2027-01-31", "amount": "200"}, None, TODAY)
    assert once.due_on is None and once.due_latest == date(2027, 1, 31)
    existing = [_item(1, slots[0], "paid"), _item(2, slots[1])]
    assert merge(existing, slots, TODAY).empty

    with pytest.raises(ValueError):
        desired({"period": "once", "due_earliest": "2027-02-01", "due_latest": "2027-01-31"}, None, TODAY)
    with pytest.raises(ValueError):
        desired({"period": "monthly", "window": "month", "day": 15, "start": "2027-01"}, None, TODAY)
