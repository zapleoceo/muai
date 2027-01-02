"""Reuse exact proof from a Finance pair decision while source scope and monetary facts remain unchanged."""
from __future__ import annotations

from dashboard.console.finance import bidv
from dashboard.console.financier import pair_receipt
from dashboard.console.financier import pair_sources as src

BY = "agent:financier"


async def fields(docs: list[dict], book: list[dict], candidates: list[dict]) -> dict[str, dict]:
    # Imported here to avoid a module cycle; ordinary pair decisions are unchanged.
    from dashboard.console.finance import same_purchase

    rows = {r["id"]: r for r in [*candidates, *book]}
    result: dict[str, dict] = {}
    for doc in docs:
        proof = doc.get("agent_evidence")
        if not proof or not doc.get("same") or doc.get("by") != BY:
            continue
        pair = doc.get("pair", [])
        if (len(pair) != 2 or any(k not in rows or rows[k].get("archived") or rows[k].get("reopened")
                                 or rows[k].get("conflict") or "other" in (rows[k].get("payer"), rows[k].get("account_owner"))
                                 or same_purchase.facts(rows[k]) != doc.get("seen", {}).get(k) for k in pair)):
            continue
        proof_fields = proof.get("fields", {})
        if set(proof_fields) != set(pair) or any(
                rows[k].get(name) not in (None, "", value) for k, values in proof_fields.items() for name, value in values.items()):
            continue
        chosen = proof.get("sources", {})
        ids = {int(n) for n in chosen}
        own = bidv.owned(book)
        actual = await src.sources(ids, own)
        if set(actual) != ids or any(src.mark(row) != chosen[str(n)] for n, row in actual.items()):
            continue
        receipt_key = next((k for k, value in proof_fields.items() if value.get("merchant_side") == "receipt"), "")
        bank_key = next((k for k, value in proof_fields.items() if value.get("merchant_side") == "bank"), "")
        # A receipt of a posted bank purchase may not name its payer: the proof matched its card with the own bank card.
        if (not receipt_key or not bank_key or src.event_id(bank_key) not in actual
                or proof.get("relation") != "total" and any(rows[receipt_key].get(k) != "self" for k in ("payer", "account_owner"))):
            continue
        anchor = bank_key if proof.get("relation") == "total" else receipt_key
        if proof.get("relation") == "total":
            receipt_id = src.event_id(receipt_key)
            if receipt_id not in actual or any(src.event_id(row["id"]) == receipt_id for row in book):
                continue
            total = pair_receipt.total(actual[receipt_id], rows[bank_key], own)
            if (not total or total["id"] != receipt_key
                    or any(proof.get(key, []) != total.get(key, []) for key in ("components", "repeated_totals"))):
                continue
        near = await src.near_ids(rows[anchor], own)
        if near is None or not near <= ids:
            continue  # the candidate set has expanded; never silently reuse an incomplete proof
        bank = src.bank(actual[src.event_id(bank_key)], own)
        if not bank or bank[0]["id"] != bank_key or bank[0]["account_key"] not in own:
            continue
        if bank[0]["classification"] == "unverified" and not same_purchase.proven_account(rows[receipt_key], bank[0]):
            continue
        if any(k in result and result[k] != v for k, v in proof_fields.items()):
            continue
        result.update(proof_fields)
    return result
