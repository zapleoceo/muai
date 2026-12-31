"""Remember exact evidence candidates across daily passes and month boundaries."""
from __future__ import annotations

from dashboard.console.finance import bidv, budget_agent, same_purchase
from dashboard.console.financier import flag, pair_agent
from dashboard.console.financier import pair_sources as src
from dashboard.console.studio_team import state as st

EXACT_PENDING = "finance_exact_pending"


async def discover(month: str, book: list[dict]) -> set[str]:
    remembered = {row["id"] for row in await st.rows(EXACT_PENDING)}
    cursor = ""
    while True:
        evidence = await budget_agent.BudgetAgent.review(month, before=cursor, rows=book)
        for ref in set(evidence.get("merchant_evidence_refs", ())) - remembered:
            await st.put(EXACT_PENDING, ref, {})
            remembered.add(ref)
        cursor = evidence.get("next")
        if not cursor:
            break
    return remembered


async def remember_historical(ref: str) -> bool:
    """Check one private receipt and its nearby bank notices before queuing a retry."""
    if not flag.enabled() or src.event_id(ref) is None:
        return False
    bundle = await pair_agent.load(ref, [])
    if bundle is None:
        return False
    own = bidv.owned(bundle.book)
    candidates = []
    for view in bundle.views:
        bank = src.bank(bundle.documents[view["event_id"]], own)
        if bank is not None:
            candidates.append(bank[0])
    exact = await same_purchase.for_evidence(bundle.book, candidates)
    if ref not in exact.values():
        return False
    await st.put(EXACT_PENDING, ref, {})
    return True
