"""Resolve a server-confirmed Room binding, never a client_info claim."""

from dataclasses import dataclass

from vera_shared.db.models_hub import HubAgentRow
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow


@dataclass(frozen=True)
class ConfirmedBinding:
    instance_id: str
    epoch: int
    agent_id: int
    access_generation: int


def current_client(
    session: RoomLeaseInstanceRow,
    agent: HubAgentRow | None,
    binding: ConfirmedBinding | None,
    *,
    same_owner: bool,
    online: bool,
) -> int | None:
    """Use only trusted server records. This check does not authorize writes."""
    if not (same_owner and online and agent and agent.enabled and binding):
        return None
    current = ConfirmedBinding(
        session.instance_id, session.epoch, agent.id, agent.access_generation
    )
    return agent.id if current == binding else None


def unique_bindings(proofs: list[ConfirmedBinding]) -> dict[tuple[str, int], ConfirmedBinding]:
    """Index trusted records once per dashboard read. Ambiguous registrations stay read-only."""
    result = {}
    ambiguous = set()
    for proof in proofs:
        key = (proof.instance_id, proof.epoch)
        if key in ambiguous:
            continue
        if key in result and result[key] != proof:
            del result[key]
            ambiguous.add(key)
        else:
            result[key] = proof
    return result
