"""Identify untouched Studio starter records without changing saved definitions."""
from __future__ import annotations

from dashboard.console.studio_team import seed
from dashboard.console.studio_team.state import Row


def templates(agents: list[Row], plans: list[Row], used: set[str], launched: set[str]) -> dict[str, list[str]]:
    """Keep edited, referenced by a working plan, or previously used records in the working lists."""
    examples = dict(seed.seed_plans())
    paused = set()
    for plan in plans:
        key = plan["id"]
        if key in launched or key not in examples or plan.get("next"):
            continue
        original = examples[key].model_dump()
        original["rev"] = 1
        for step in original["steps"]:
            step["policy"] = 1
        saved = {k: v for k, v in plan.items() if k not in {"id", "at", "next"}}
        # Plans saved before 2026-12-30 also keep the agent version in the step.
        saved["steps"] = [{"models": [], "read_only": False, **{k: v for k, v in step.items() if k != "version"}}
                          for step in plan["steps"]]
        if saved == original:
            paused.add(key)
    required = used | {step["agent"] for p in plans if p["id"] not in paused for step in p["steps"]}
    roles = {"staff-" + slug: (name, f"Зона ответственности: {zone}\n{prompt}")
             for slug, name, _, _, zone, prompt, *_ in seed.ROLES}
    policies = dict(seed.seed_policies())
    dormant = []
    for agent in agents:
        key = agent["agent_def_id"]
        if key in required or key not in roles or agent["version"] != 1 or not agent["active"]:
            continue
        if agent.get("connectors") or agent.get("used") or (agent["name"], agent["persona"]) != roles[key]:
            continue
        policy = {k: v for k, v in agent["policy"].items() if k != "at"}
        # The older r04 installation set eight requests a day. Later installations left it unset.
        if any(policy == {**policies[key].model_dump(), "id": key, "rev": 1, "limit": limit}
               for limit in (8, None)):
            dormant.append(key)
    return {"agents": sorted(dormant), "plans": sorted(paused)}
