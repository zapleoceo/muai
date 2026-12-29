"""Shared for Studio tests: the r04 department on a test DB and a Broker without network."""
from __future__ import annotations

import asyncio
from typing import Any

from dashboard.console import studio_broker
from dashboard.console.studio_team import plans, seed, sources
from dashboard.console.studio_team import state as st
from vera_shared.office.agents import builder
from vera_shared.office.agents.draft import AgentDraft
from vera_shared.office.ports.model_gateway import ModelInfo

MODEL_ID = "codex-sub/test"
CATALOG = (ModelInfo(MODEL_ID, True, ("interactive", "batch")),)


async def install_staff() -> None:
    """What studio_team.seed.install did in r04: six active profiles, policies, paused plans."""
    for slug, name, _role, _dept, zone, prompt, *_ in seed.ROLES:
        draft = AgentDraft("staff-" + slug, name, MODEL_ID, "vera",
                           persona=f"Зона ответственности: {zone}\n{prompt}", active=True)
        await builder.save_agent_def(draft, expected_version=0, changed_by="test", catalog=CATALOG)
    agents = await plans.roster()
    for key, form in seed.seed_policies():
        await plans.save_policy(key, form, agents)
    for key, form in seed.seed_plans():
        await plans.save(key, form, agents)


class FakeBroker:
    """`calls` are POST /jobs; `hold_detail` / `hold_model` pause the next read until released."""

    def __init__(self) -> None:
        self.calls: list[tuple[dict[str, Any], str]] = []
        self.cancelled: list[int] = []
        self.status: dict[int, str] = {}
        self.hold_detail: asyncio.Event | None = None
        self.hold_model: asyncio.Event | None = None
        self.waiting = asyncio.Event()

    async def resolve_model(self, model_id: str) -> dict[str, Any]:
        if self.hold_model is not None:
            self.waiting.set()
            await self.hold_model.wait()
        return {"id": model_id, "chat": "chat:fast", "owned_by": "codex-sub"}

    async def submit(self, agent: dict[str, Any], model: dict[str, Any], prompt: str,
                     priority: str, request_id: str,
                     before_post: studio_broker.Hold | None = None) -> dict[str, Any]:
        if before_post:
            await before_post({"messages": [{"role": "user", "content": prompt}]}, {"capability": model["chat"]})
        self.calls.append((agent, prompt))
        return {"job_id": len(self.calls)}

    async def job_detail(self, job_id: int, *, cancel: bool = False) -> dict[str, Any]:
        if cancel:
            self.cancelled.append(job_id)
            return {"state": "cancel_requested"}
        if self.hold_detail is not None:
            self.waiting.set()
            await self.hold_detail.wait()
        return {"agent": self.calls[job_id - 1][0]["agent_def_id"],
                "status": self.status.get(job_id, "done"), "text": f"RESULT-{job_id}"}


def patch_broker(monkeypatch: Any, fake: FakeBroker) -> None:
    async def collect(keys: list[str]) -> dict[str, Any]:
        return dict.fromkeys(keys, "counts")

    monkeypatch.setattr(studio_broker, "resolve_model", fake.resolve_model)
    monkeypatch.setattr(studio_broker, "submit", fake.submit)
    monkeypatch.setattr(studio_broker, "job_detail", fake.job_detail)
    monkeypatch.setattr(sources, "collect", collect)


async def edit_agent(key: str, persona: str) -> int:
    """The owner saves a new version of the agent. Returns its number."""
    agent = await builder.get_agent_view(key)
    draft = AgentDraft(key, agent["name"], MODEL_ID, "vera", persona=persona, active=True)
    return (await builder.save_agent_def(draft, expected_version=agent["version"], changed_by="test",
                                         catalog=CATALOG))["version"]


async def policy(key: str, **params: Any) -> plans.Policy:
    current = await st.policy(key)
    return plans.Policy(**{**{k: v for k, v in current.items() if k in plans.Policy.model_fields},
                           **params})
