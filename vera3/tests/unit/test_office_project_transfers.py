"""Office project consolidation never retags protected sources or rewrites access controls."""
import pytest
from console_kit import client, console_app
from dashboard.console import projects
from dashboard.console.inbox.rules_editor import rules_document, save_rules
from dashboard.console.project_filter import display_scope
from dashboard.console.project_transfers import MERGED
from dashboard.console.studio_team import state
from test_console_project_filters import _task
from test_inbox_dispatch import add
from test_office_project_profiles import ROOT
from vera_shared.db.models import EventRow, ProjectMembershipRow
from vera_shared.db.models_office_routing import OfficeProjectGrantRow
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
CREATE = {"key": "destination", "area": "personal", "label": "Получатель"}


async def _directory(owner):
    result = await owner.get(ROOT)
    assert result.status_code == 200
    return {row["key"]: row for row in result.json()["projects"]}


async def _preview(owner, source, target=None):
    response = await owner.post(ROOT + "/preview", json={"source": source, "target": target})
    assert response.status_code == 200, response.text
    data = response.json()
    return data, {key: data[key] for key in ("source", "target", "token")}


async def test_creation_empty_deletion_and_authorization(sqlite_db):
    app = console_app()
    async with client(app, signed_in=False) as guest:
        for name in ("create", "preview", "transfer"):
            assert (await guest.post(ROOT + "/" + name, json=CREATE)).status_code == 401
    async with client(app) as owner:
        url = ROOT + "/create"
        assert (await owner.post(url, json=CREATE, headers={"origin": "https://bad.invalid"})).status_code == 403
        for key in ("other", "muai", "x" * 25, "A/w"):
            assert (await owner.post(url, json=dict(CREATE, key=key))).status_code == 422
        assert (await owner.post(url, json=CREATE)).json() == {"key": "destination"}
        assert (await owner.post(url, json=CREATE)).status_code == 409
        assert (await owner.post(url, json=dict(CREATE, key="zzz"))).status_code == 409
        item = (await _directory(owner))["destination"]
        assert item["label"] == CREATE["label"] and item["rules"] == {"destination": ""}
        edit = {"rev": item["rev"], "area": "work", "description": "Описание", "rules": "", "expected_rules": ""}
        assert (await owner.put(ROOT + "/destination?scope=destination", json=edit)).status_code == 200
        assert (await _directory(owner))["destination"]["label"] == CREATE["label"]
        info, request = await _preview(owner, "destination")
        assert not any(info["counts"].values()) and not info["blockers"]
        assert (await owner.post(ROOT + "/transfer", json=request)).status_code == 200
        assert "destination" not in await _directory(owner)
        assert (await owner.put(ROOT + "/destination?scope=destination", json=edit)).status_code == 404
        assert (await owner.post(url, json=CREATE)).status_code == 409


async def test_preview_stale_and_chain_preserves_technical_identities(sqlite_db):
    await add(sqlite_db, _task("old", "SiNtOS"), _task("live", "IT STEP", "open"),
              EventRow(id=11, source="telegram", source_event_id="11", project="itstep", occurred_at=utc_naive_now()),
              ProjectMembershipRow(project="itstep", kind="chat", key="1", source="test"),
              OfficeProjectGrantRow(room="main", project="itstep", version=1, principals=["dot"],
                                    changed_by="owner", reason="synthetic"))
    await save_rules(rules_document("itstep"), "История проекта")
    await save_rules(rules_document("office"), "Правила получателя")
    async with client(console_app()) as owner:
        assert (await owner.post(ROOT + "/create", json=CREATE)).status_code == 200
        blocked, request = await _preview(owner, "itstep")
        assert blocked["blockers"]
        assert (await owner.post(ROOT + "/transfer", json=request)).status_code == 409
        info, request = await _preview(owner, "itstep", "destination")
        assert not info["blockers"] and info["counts"]["tasks"] == 2
        assert all(info["counts"][k] == 1 for k in ("events", "chats", "rules", "access"))
        await add(sqlite_db, _task("other", "itstep"))
        assert (await owner.post(ROOT + "/transfer", json=request)).status_code == 409
        _, request = await _preview(owner, "itstep", "destination")
        assert (await owner.post(ROOT + "/transfer", json=dict(request, target="office"))).status_code == 409
        assert (await owner.post(ROOT + "/transfer", json=request)).status_code == 200
        assert (await owner.post(ROOT + "/transfer", json=request)).status_code == 404
        info, request = await _preview(owner, "destination", "office")
        assert info["counts"]["tasks"] == 3
        assert (await owner.post(ROOT + "/transfer", json=request)).status_code == 200
        await add(sqlite_db, _task("later", "itstep", "open"))
        index = await _directory(owner)
        assert not {"itstep", "destination"} & index.keys()
        assert {"sintos", "itstep", "destination"} <= set(index["office"]["aliases"])
        assert index["office"]["active"] == 2
        assert index["office"]["rules"]["itstep"] == "История проекта"
        assert index["office"]["rules"]["office"] == "Правила получателя"
        scope = await display_scope("personal", "destination")
        assert scope.matches("SiNtOS") and scope.matches("IT STEP")
        board = await owner.get("/console/api/queue/completed", params={"project": "office"})
        assert board.json()["total"] == 2
    async with sqlite_db() as db:
        assert (await db.get(RoomTaskRow, ("main", "live"))).project == "IT STEP"
        assert (await db.get(EventRow, 11)).project == "itstep"
        assert await db.get(ProjectMembershipRow, ("itstep", "chat", "1"))
        assert not await db.get(OfficeProjectGrantRow, ("main", "office", 1))


async def test_rollback_after_writing_alias(sqlite_db, monkeypatch):
    async with client(console_app()) as owner:
        _, request = await _preview(owner, "vera", "office")
        original = state.put

        async def interrupted(*args):
            await original(*args)
            raise RuntimeError("rollback")

        with monkeypatch.context() as patch:
            patch.setattr(state, "put", interrupted)
            with pytest.raises(RuntimeError, match="rollback"):
                await projects.transfer_project(projects.ConfirmTransfer(**request))
        assert await state.find(MERGED, "vera") is None
        assert "vera" in await _directory(owner)
