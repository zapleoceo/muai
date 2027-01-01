"""Read-only projection of validated bank evidence; evidence never becomes a posting."""
from __future__ import annotations

from dashboard.console.finance import agent_pair_evidence, bidv, same_purchase
from dashboard.console.financier import pair_receipt
from dashboard.console.financier import pair_sources as src


async def read(book: list[dict], docs: list[dict]) -> list[tuple[dict, dict, dict]]:
    rows = {r["id"]: r for r in book}
    own = bidv.owned(book)
    result = []
    for doc in docs:
        if not doc.get("same") or not doc.get("agent_evidence"):
            continue
        pair = doc.get("pair", [])
        missing = [k for k in pair if k not in rows]
        if len(pair) != 2 or len(missing) != 1:
            continue
        peer = missing[0]
        ident = src.event_id(peer)
        if ident is None:
            continue
        sources = await src.sources({ident}, own)
        kept = next(k for k in pair if k != peer)
        bank = src.bank(sources[ident], own) if ident in sources else None
        candidate = bank[0] if bank else None
        if ident in sources and doc["agent_evidence"].get("relation") == "total":
            candidate = pair_receipt.total(sources[ident], rows[kept], own)
        if candidate is None or candidate["id"] != peer:
            continue
        fields = await agent_pair_evidence.fields([doc], book, [candidate])
        if kept in fields and peer in fields:
            result.append((rows[kept], candidate, doc))
    return result


async def show(operations: list[dict], book: list[dict], docs: list[dict]) -> None:
    shown = {same_purchase.ref(row): row for row in operations}
    for saved, bank, doc in await read(book, docs):
        if saved["id"] not in shown:
            continue
        row = shown[saved["id"]]
        pair = row.setdefault("pair", {"counted": True, "links": []})
        pair["links"].append({**same_purchase.brief(bank), "by": doc["by"], "basis": doc["basis"]})
