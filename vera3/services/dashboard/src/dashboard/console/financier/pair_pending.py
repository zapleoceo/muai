"""Remember exact evidence candidates across daily passes and month boundaries."""
from __future__ import annotations

from collections import Counter
from uuid import uuid4

from dashboard.console.finance import bidv, budget_agent
from dashboard.console.financier import flag, pair_agent, pair_proof
from dashboard.console.financier import pair_sources as src
from dashboard.console.studio_team import state as st

EXACT_PENDING = "finance_exact_pending"


async def discover(month: str, book: list[dict]) -> set[str]:
    remembered = {row["id"] for row in await st.rows(EXACT_PENDING)}
    own = bidv.owned(book)
    cursor = ""
    while True:
        evidence = await budget_agent.BudgetAgent.review(month, before=cursor, rows=book)
        receipt_rows = [item for item in evidence["items"] if item.get("classification") == "receipt"
                        and item.get("kind") == "expense"]
        bank_refs = set()
        for row in book:
            if (row["id"] in remembered or row.get("account_key") not in own or not pair_proof._eligible_saved(row)
                    or not any(src.same_money(row, item) for item in receipt_rows)):
                continue
            ident = src.event_id(row["id"])
            sources = await src.sources({ident}, own)
            found = src.bank(sources[ident], own) if ident in sources else None
            if found and found[0]["id"] == row["id"]:
                bank_refs.add(row["id"])
        for ref in (bank_refs | set(evidence.get("merchant_evidence_refs", ()))) - remembered:
            await st.put(EXACT_PENDING, ref, {})
            remembered.add(ref)
        cursor = evidence.get("next")
        if not cursor:
            break
    return remembered


async def retries() -> dict[str, str]:
    """The mark of the last addressed repeat of each remembered purchase."""
    return {row["id"]: row["retry"] for row in await st.rows(EXACT_PENDING) if row.get("retry")}


async def remember_historical(ref: str) -> bool:
    """Check one private receipt and its nearby bank notices before queuing a retry.

    Each accepted call asks for one new investigation, also after a finished one over the same sources.
    A repeat before the daily pass took the previous mark changes nothing.
    """
    if not flag.enabled() or src.event_id(ref) is None:
        return False
    bundle = await pair_agent.load(ref, [])
    if bundle is None:
        return False
    mark = (await st.find(EXACT_PENDING, ref) or {}).get("retry")
    state = await st.find(pair_agent.STATE, pair_agent.state_key(ref)) or {}
    if not mark or state.get("retry") == mark:
        mark = uuid4().hex[:12]
    await st.put(EXACT_PENDING, ref, {"retry": mark})
    return True


async def progress() -> dict[str, int | dict[str, int]]:
    """Сколько запомненных покупок на каком шаге сверки. Только коды шагов и количества."""
    rows = await st.rows(EXACT_PENDING)
    stages: Counter[str] = Counter()
    for row in rows:
        state = await st.find(pair_agent.STATE, pair_agent.state_key(row["id"]))
        stages[pair_agent.stage_of(state, row.get("retry"))] += 1
    return {"remembered": len(rows), "stages": dict(sorted(stages.items()))}
