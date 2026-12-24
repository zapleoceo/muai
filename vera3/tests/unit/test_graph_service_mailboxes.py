"""Служебный ящик, записанный человеком: точное правило, план, откат, повторный приём."""
from __future__ import annotations

import json

import pytest
from sqlalchemy import select
from vera_shared.db.engine import get_session
from vera_shared.db.models_graph import EntityAliasRow, EntityRow
from vera_shared.graph.dupe_apply import apply_plan, plan_document, undo_report
from vera_shared.graph.dupe_detect import build_plan
from vera_shared.graph.dupe_snapshot import Ent, Snapshot, load_snapshot
from vera_shared.graph.identity_kind import entity_kind_for_email, tracker_brand
from vera_shared.graph.sender_entity import sender_entity
from vera_shared.graph.service_mailboxes import load_confirmed
from vera_shared.ingest import sync_author_entities

JIRA = "jira@acme.atlassian.net"
PUSH = "push@device.example"
CONFIRMED = {PUSH: "Device Alerts"}


def _ent(eid, name, *mails, type_="person", extra=(), **attrs):
    return Ent(eid, type_, name, attrs, [*(("gmail", m) for m in mails), *extra])


def _plan(*ents, confirmed=None):
    return build_plan(Snapshot({e.id: e for e in ents}), confirmed)


def _short(plan):
    return [(a["case"], a["action"], a.get("entity"), a.get("new_name"))
            for a in plan]


@pytest.mark.parametrize("addr", [
    "jira@acme.example", "jira@atlassian.net.example", "jira@notatlassian.net",
    "jira.doe@acme.atlassian.net", "jira+x@acme.atlassian.net", "jane@acme.atlassian.net", None,
])
def test_tracker_rule_is_exact(addr):
    assert tracker_brand(addr) is None
    assert entity_kind_for_email(addr) == "person"


def test_tracker_sender_takes_tool_name_not_colleague():
    spec = sender_entity("confluence@acme.atlassian.net", "Jane Doe (Confluence)")
    assert (spec["type"], spec["name"], spec["display_name"]) == (
        "organization", "Confluence", "Confluence")


def test_plan_retypes_and_renames_only_exact_addresses():
    plan = _plan(_ent(1, "Jane Doe (JIRA)", JIRA), _ent(2, "Push System", PUSH),
                 _ent(3, "Jane Doe", "jane@corp.example"),
                 _ent(4, "Push Person", "push@other.example"), confirmed=CONFIRMED)
    assert _short(plan) == [
        (6, "reclassify", 1, "Jira"), (6, "reclassify", 2, "Device Alerts")]
    assert {a["new_type"] for a in plan} == {"organization"}


def test_unlisted_address_stays_person():
    assert _plan(_ent(2, "Push System", PUSH)) == []


@pytest.mark.parametrize("other", [
    _ent(1, "Jane Doe", JIRA, "jane@corp.example"),
    _ent(1, "Jane Doe", JIRA, extra=[("slack", "user:U1")]),
    _ent(1, "Jane Doe", JIRA, tg_id=5),
])
def test_mixed_with_a_person_is_only_reported(other):
    assert _short(_plan(other)) == [(6, "skip", None, None)]


def test_mixed_person_still_counts_as_namesake():
    tg = _ent(2, "Jane Doe", extra=[("telegram", "user:7")], tg_id=7)
    work = _ent(3, "Jane Doe", extra=[("slack", "user:U2")])
    plan = _plan(_ent(1, "Jane Doe", JIRA, "jane@corp.example"), tg, work)
    assert {a["action"] for a in plan} == {"skip"}


@pytest.mark.parametrize("data", [
    ["a@b.example"], {"*@b.example": "X"}, {"@b.example": "X"}, {"b.example": "X"},
    {"a@b.example": " "},
])
def test_confirmed_list_rejects_patterns(tmp_path, data):
    path = tmp_path / "list.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError):
        load_confirmed(path)


def test_confirmed_list_is_normalised(tmp_path):
    path = tmp_path / "list.json"
    path.write_text(json.dumps({" Push@Device.example ": " Device Alerts "}), encoding="utf-8")
    assert load_confirmed(path) == CONFIRMED


async def _rows():
    async with get_session() as s:
        ents = (await s.execute(select(EntityRow).order_by(EntityRow.id))).scalars().all()
        aliases = (await s.execute(select(EntityAliasRow).order_by(EntityAliasRow.id))).scalars()
        return ([(e.id, e.type, e.name) for e in ents],
                [(a.entity_id, a.source, a.identifier) for a in aliases])


async def _receive(addr, name):
    await sync_author_entities([{}], source="gmail", author_of=lambda _: sender_entity(addr, name))


async def _seed():
    async with get_session() as s:
        for name, addr in (("Jane Doe (JIRA)", JIRA), ("Push System", PUSH),
                           ("Jane Doe", "jane@corp.example")):
            ent = EntityRow(type="person", name=name, attributes={"email": addr})
            s.add(ent)
            await s.flush()
            s.add(EntityAliasRow(entity_id=ent.id, source="gmail", identifier=addr))


async def _db_plan():
    return plan_document(build_plan(await load_snapshot(), CONFIRMED), "test")


async def _edit(entity_id, **values):
    async with get_session() as s:
        ent = await s.get(EntityRow, entity_id)
        for key, value in values.items():
            setattr(ent, key, value)


async def _add_alias(entity_id):
    async with get_session() as s:
        s.add(EntityAliasRow(entity_id=entity_id, source="slack", identifier="user:U9"))


@pytest.mark.asyncio
@pytest.mark.usefixtures("sqlite_db")
class TestInDatabase:
    async def test_new_mail_does_not_bring_the_person_back(self, tmp_path):
        await _seed()
        before = await _rows()
        report = tmp_path / "rollback.json"
        result = await apply_plan(await _db_plan(), report, cases={6})
        assert (len(result["entries"]), result["skipped"]) == (2, [])
        fixed = await _rows()
        assert [r[1:] for r in fixed[0]] == [
            ("organization", "Jira"), ("organization", "Device Alerts"), ("person", "Jane Doe")]

        await _receive(JIRA, "John Roe (JIRA)")
        await _receive(PUSH, "Push System")
        assert await _rows() == fixed
        assert build_plan(await load_snapshot(), CONFIRMED) == []

        assert await undo_report(report) == 2
        assert await _rows() == before
        assert await undo_report(report) == 0

    async def test_new_tracker_site_starts_as_organization(self):
        await _receive("jira@other.atlassian.net", "Jane Doe (JIRA)")
        assert [r[1:] for r in (await _rows())[0]] == [("organization", "Jira")]

    @pytest.mark.parametrize("change", [
        {"name": "Jane Doe"}, {"type": "bot"}, {"attributes": {"email": JIRA, "tg_id": 5}}, None])
    async def test_any_change_after_plan_skips_the_whole_action(self, tmp_path, change):
        await _seed()
        plan = await _db_plan()
        first = plan["actions"][0]["entity"]
        await (_add_alias(first) if change is None else _edit(first, **change))
        before = await _rows()
        result = await apply_plan(plan, tmp_path / "r.json", cases={6})
        assert [s["action_id"] for s in result["skipped"]] == [1]
        assert json.loads((tmp_path / "r.json").read_text("utf-8")) == result
        assert (await _rows())[0][0] == before[0][0]
        assert (await _rows())[0][1][1:] == ("organization", "Device Alerts")

    async def test_undo_keeps_an_edit_made_after_apply(self, tmp_path):
        await _seed()
        plan, report = await _db_plan(), tmp_path / "r.json"
        await apply_plan(plan, report, cases={6})
        first = plan["actions"][0]["entity"]
        await _edit(first, name="Issue tracker")
        assert await undo_report(report) == 1
        rows = (await _rows())[0]
        assert [r[1:] for r in rows[:2]] == [
            ("organization", "Issue tracker"), ("person", "Push System")]
        assert json.loads(report.read_text("utf-8"))["entries"][0]["conflict"]
        # конфликт разобран — тот же отчёт доводит откат до конца
        await _edit(first, name="Jira")
        assert await undo_report(report) == 1
        entry = json.loads(report.read_text("utf-8"))["entries"][0]
        assert entry["undone"] and "conflict" not in entry

    async def test_deleted_entity_does_not_stop_undo_of_the_rest(self, tmp_path):
        await _seed()
        plan, report = await _db_plan(), tmp_path / "r.json"
        await apply_plan(plan, report, cases={6})
        async with get_session() as s:
            await s.delete(await s.get(EntityRow, plan["actions"][1]["entity"]))
        assert await undo_report(report) == 1
        assert (await _rows())[0][0][1:] == ("person", "Jane Doe (JIRA)")
