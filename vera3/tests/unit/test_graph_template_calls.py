"""Capture real graph requests up to the redaction boundary, with no external calls."""
import json
from string import Formatter
from unittest.mock import AsyncMock

import pytest
from vera_shared.graph import clusters, identity, pair_roles, rel_extract, rel_verify
from vera_shared.graph.pair_roles_types import Evidence, PackMessage, PairSide
from vera_shared.graph.rel_extract_schema import BODY_POINTER
from vera_shared.llm import client
from vera_shared.llm.templates_graph import TEMPLATES


@pytest.mark.asyncio
async def test_graph_template_calls(monkeypatch):
    calls = {}

    async def capture(*, messages, agent, template_vars, **kwargs):
        calls[agent] = template_vars
        template = TEMPLATES[agent]
        assert {k for _, k, _, _ in Formatter().parse(template) if k} == set(template_vars)
        assert all(isinstance(v, str) for v in template_vars.values())
        if agent == "rel-extract":   # правила системой, текст сообщения — данными пользователя
            assert messages[0] == {"role": "system", "content": template.format(**template_vars)}
            assert [m["role"] for m in messages] == ["system", "user"]
            calls["rel-extract-user"] = messages[1]["content"]
        else:
            assert messages == [{"role": "user", "content": template.format(**template_vars)}]
        return {"graph-clusters": '{"label":"test"}', "identity": '{"verdict":"unsure"}',
                "pair-roles": '{"roles":[]}', "rel-extract": '{"relationships":[]}',
                "rel-verify": '{"verdict":"no"}'}[agent], {}

    for module in (client, pair_roles, rel_extract, rel_verify):
        monkeypatch.setattr(module, "chat_async", capture)
    monkeypatch.setattr(clusters, "get_int_setting", AsyncMock(return_value=1))
    nodes = [{"id": i, "name": "{name}", "type": "person"} for i in range(clusters.MIN_LABELED_SIZE)]
    await clusters.name_clusters_llm({node["id"]: 1 for node in nodes}, nodes)
    monkeypatch.setattr(identity, "get_entity_dossiers", AsyncMock(return_value={1: {}, 2: {}}))
    await identity.judge_pair(1, 2, "{signal}")
    messages = (PackMessage("1", "today", "message", "A", "{pack}"),) * pair_roles.MIN_MESSAGES
    evidence = Evidence(PairSide("A", 1, "Alice"), PairSide("B", 2, "Bob"), {}, messages, "test")
    monkeypatch.setattr(pair_roles, "stats_within", AsyncMock(return_value={}))
    monkeypatch.setattr(pair_roles, "build_pair_evidence", AsyncMock(return_value=evidence))
    monkeypatch.setattr(pair_roles, "last_run", AsyncMock(return_value=None))
    await pair_roles.infer_pair(1, 2, dry_run=True)
    await rel_extract.extract_and_store(1, "{body}" * 500)
    await rel_verify.verify_edge(rel_verify.EdgeQuery(1, "Alice", "boss", "Bob"), "Alice works for Bob.")
    user = calls.pop("rel-extract-user")
    assert set(calls) == set(TEMPLATES) == {"graph-clusters", "identity", "pair-roles", "rel-extract", "rel-verify"}
    assert calls["identity"]["signal"] == "{signal}"
    assert calls["rel-extract"]["body"] == BODY_POINTER
    assert json.loads(user.split("\n", 1)[1].rsplit("\n", 2)[0]) == {"text": "{body}" * 333 + "{b"}
