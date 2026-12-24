from dataclasses import replace
from decimal import Decimal

from dashboard.console.finance.enrichment import Evidence, inspect


def receipt():
    return Evidence(provider="fixture", scope="owner-1", movement_id="native-20", settled=True,
                    owner_verified=True, account="Card", currency="USD", signed_amount=Decimal("-12"),
                    day="2026-01-01", category="Travel", category_verified=True)


def test_repeat_file_is_seen_by_provider_movement_not_file_name():
    row = receipt()
    assert inspect(row, set()) == ("eligible", ())
    known = {(row.provider, row.scope, row.movement_id)}
    assert inspect(row, known) == ("replay", ())
    assert inspect(replace(row, scope="owner-2"), known) == ("eligible", ())


def test_unverified_category_and_other_missing_facts_never_pass():
    row = replace(receipt(), category_verified=False, owner_verified=False, transfer_or_reversal=True)
    assert inspect(row, set()) == ("review", ("owner", "category", "counterpart"))
