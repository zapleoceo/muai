"""Read the current Studio definition without importing private context."""

from vera_shared.office.agents import builder

from dashboard.console.studio_team import state

AGENT_ID = "staff-stepan"


async def public_role() -> tuple[str, str]:
    try:
        agent = await builder.get_agent_view(AGENT_ID)
    except builder.AgentNotFound:
        raise RuntimeError("Missing public role") from None
    if (agent.get("app") != "vera" or not agent.get("active")
            or agent.get("agent_def_id") != AGENT_ID or agent.get("connectors") != []):
        raise RuntimeError("Public role unavailable")
    policy = await state.policy(AGENT_ID)
    if any(policy.get(k) for k in ("sources", "peers", "lead")):
        raise RuntimeError("Public role is not isolated")
    persona = (agent.get("persona") or "").strip()
    if not persona:
        raise RuntimeError("Empty role")
    return (persona + "\n" + (policy.get("rules") or "")).strip(), agent.get("model") or ""
