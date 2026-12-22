"""Hand the model part of a review to the department engine. Rules, cursors and queues stay where they are."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from dashboard.console.department import store
from dashboard.console.financier import suggestions
from dashboard.console.financier.deps import has_table
from dashboard.console.studio_team import state as st

ID = "finance"
TRANSACTION, EVENT = "transaction", "event"
ATTEMPT = "Попытка записана. "  # the role ended the event itself and counted the attempt


class NotReviewed(RuntimeError):
    """The engine event of this input ended without a review. A person checks it in the department."""


@dataclass(frozen=True)
class Handoff:
    """Stands where the passes expect `Ask`. The answer is applied by the role, not by the pass."""

    backlog: bool = False

    async def put(self, kind: str, key: str, payload: dict[str, Any]) -> None:
        """One event per input. If the event is over and its input still waits, a successor takes it.

        An event the engine could not finish has none: its Broker job may be unconfirmed.
        """
        # Not at the top: this import loads the whole console, `vera3-finance` must start without it.
        from dashboard.console.department import roles

        key = f"{'backlog' if self.backlog else 'review'}:{key}"
        ref, payload = key, {**payload, "backlog": self.backlog}
        while _over(row := await roles.enqueue(ID, "finance", kind, ref, payload)):
            ref = f"{key}:{row['id']}"
        if row["state"] not in st.ACTIVE:
            raise NotReviewed(row["state"])


def _over(row: dict[str, Any]) -> bool:
    return row["state"] == "done" or (row["state"] == "failed" and (row.get("error") or "").startswith(ATTEMPT))


async def unfinished(*, backlog: bool) -> list[int]:
    """Operations whose engine events are not finished. After a rollback the old pass picks them up from here."""
    if not await has_table("department_runs"):
        return []
    found = []
    for row in await store.rows(states=st.ACTIVE):
        if row["agent"] != ID or row["kind"] != TRANSACTION or row["data"]["payload"]["backlog"] != backlog:
            continue
        tx_id = row["data"]["payload"]["tx_id"]
        memory = await suggestions.seen(await suggestions.failure_subject(tx_id))
        done = await suggestions.seen(f"tx:{tx_id}")
        created = datetime.fromisoformat(row["created"]).astimezone(UTC).replace(tzinfo=None)
        if all(m is None or m["updated_at"] < created for m in (memory, done)):
            found.append(tx_id)
    return found
