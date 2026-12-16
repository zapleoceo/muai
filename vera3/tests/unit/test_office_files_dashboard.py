from __future__ import annotations

import hashlib

import pytest
import pytest_asyncio
from dashboard.auth import issue_session
from dashboard.office_files_routes import router
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from vera_mcp import room_tools
from vera_shared.db.engine import get_session
from vera_shared.db.models_office import OfficeImageRow
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office import images
from vera_shared.office.acl import DASHBOARD_UPLOAD_RECEIVER
from vera_shared.room import messages, tasks

_ROOM = "office-dashboard-files-test"
_DATA = b"Office dashboard verification synthetic file.\n"
_KEY = "1667eb76-5cf5-4602-a15a-c7f34a75e091"
_HEADERS = {"Origin": "https://dashboard.test", "X-Office-Upload-Id": _KEY,
            "Content-Type": "text/plain"}


@pytest_asyncio.fixture
async def client(monkeypatch, sqlite_db):
    monkeypatch.setenv("OFFICE_ROOM", _ROOM)
    monkeypatch.setenv("ROOM_NAMES", _ROOM)
    monkeypatch.setenv("OFFICE_AUTO_PICKUP", "1")
    monkeypatch.setenv("OFFICE_DASHBOARD_FILE_UPLOADS", "1")
    app = FastAPI()
    app.include_router(router)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://dashboard.test") as value:
        yield value


@pytest.mark.asyncio
async def test_private_file_path_checks_owner_origin_and_size(client, monkeypatch):
    path = "/office/files"
    assert (await client.get(path)).is_redirect
    assert (await client.post(path, headers=_HEADERS, content=_DATA)).status_code == 401
    client.cookies.set("vera3_session", issue_session()[0])
    assert (await client.get(path)).status_code == 200
    assert (await client.post(path, headers={**_HEADERS, "Origin": "https://unrelated.invalid"},
                              content=_DATA)).status_code == 403
    assert (await client.post(path, headers=_HEADERS, content=b"")).status_code == 422
    assert (await client.post(path, headers=_HEADERS, content=b"a" * (4 * 1024 * 1024 + 1))).status_code == 413
    monkeypatch.delenv("OFFICE_DASHBOARD_FILE_UPLOADS")
    assert (await client.get(path)).status_code == 404
    assert (await client.post(path, headers=_HEADERS, content=_DATA)).status_code == 404


@pytest.mark.asyncio
async def test_private_file_is_ready_and_only_named_executor_reads_it(client, monkeypatch):
    client.cookies.set("vera3_session", issue_session()[0])
    real_put = images.put_image

    async def observe_before_put(principal, task_id, index, content):
        assert not await messages.history(room=_ROOM, task_id=task_id, limit=10)
        return await real_put(principal, task_id, index, content)

    monkeypatch.setattr(images, "put_image", observe_before_put)
    created = await client.post("/office/files", headers=_HEADERS, content=_DATA)
    assert created.status_code == 201
    task_id = created.json()["task_id"]
    digest = hashlib.sha256(_DATA).hexdigest()
    assert created.json() == {"task_id": task_id, "ready": True, "sha256": digest}
    assert _DATA.decode().strip() not in created.text
    monkeypatch.setattr(images, "put_image", real_put)
    replay = await client.post("/office/files", headers=_HEADERS, content=_DATA)
    assert replay.status_code == 200
    assert replay.json() == created.json()
    conflict = await client.post("/office/files", headers=_HEADERS, content=b"Different")
    assert conflict.status_code == 409

    history = await messages.history(room=_ROOM, task_id=task_id, limit=10)
    assert len(history) == 1
    assert history[0]["to"] == DASHBOARD_UPLOAD_RECEIVER
    assert _DATA.decode().strip() not in history[0]["body"]

    async with get_session() as db:
        pending = await db.get(RoomTaskRow, (_ROOM, task_id))
        assert pending.waiting_reason and not pending.auto_pickup
        assert pending.responsible == DASHBOARD_UPLOAD_RECEIVER
    other = await tasks.claim(room=_ROOM, task_id=task_id, agent="codex", lease_seconds=300)
    assert not other["auto_pickup"] and other["waiting_reason"] is None
    assert other["responsible"] == DASHBOARD_UPLOAD_RECEIVER
    with pytest.raises(LookupError, match="not available"):
        await images.read_attachment("codex", _ROOM, task_id, 0)
    await tasks.release(room=_ROOM, task_id=task_id, agent="codex",
                        fencing_token=other["fencing_token"], status="open")

    monkeypatch.setattr(room_tools, "client_of", lambda ctx: DASHBOARD_UPLOAD_RECEIVER)
    assert "attachments" not in await room_tools.room_message_get(history[0]["id"], _ROOM, task_id, object())
    await tasks.claim(room=_ROOM, task_id=task_id, agent=DASHBOARD_UPLOAD_RECEIVER, lease_seconds=300)
    result = await room_tools.room_message_get(history[0]["id"], _ROOM, task_id, object())
    attachment = result["attachments"][0]
    assert attachment["content"].encode() == _DATA
    assert attachment["sha256"] == digest

    # A leased task whose Room provenance disagrees with the upload origin
    # cannot be read, even by the named actor.
    async with get_session() as session:
        task = await session.get(RoomTaskRow, (_ROOM, task_id))
        task.created_by = "different_source"
    with pytest.raises(LookupError, match="not available"):
        await images.read_attachment(DASHBOARD_UPLOAD_RECEIVER, _ROOM, task_id, 0)


@pytest.mark.asyncio
async def test_fixed_probe_same_private_route_only_one_constant(client, monkeypatch):
    from dashboard.office_files_routes import _PROBE_BYTES, _PROBE_KEY
    path = "/office/files"
    headers = {"Origin": _HEADERS["Origin"], "X-Office-Fixed-Probe": "1"}
    monkeypatch.delenv("OFFICE_DASHBOARD_FILE_UPLOADS")
    monkeypatch.delenv("OFFICE_DASHBOARD_FIXED_FILE_PROBE", raising=False)
    assert (await client.get(path)).is_redirect
    assert (await client.post(path, headers=headers)).status_code == 401
    client.cookies.set("vera3_session", issue_session()[0])
    assert (await client.post(path, headers=headers)).status_code == 404
    monkeypatch.setenv("OFFICE_DASHBOARD_FIXED_FILE_PROBE", "1")
    page = await client.get(path)
    assert page.status_code == 200 and 'type="file"' not in page.text
    assert (await client.post(path, headers=_HEADERS, content=_DATA)).status_code == 404
    assert (await client.post(path, headers={**headers, "Origin": "https://else.invalid"})).status_code == 403
    assert (await client.post(path, headers=headers, content=b"custom bytes")).status_code == 422
    assert (await client.post(path + "?receiver=other", headers=headers)).status_code == 422
    assert (await client.post(path, headers={**_HEADERS, **headers})).status_code == 422
    first = await client.post(path, headers=headers)
    assert first.status_code == 201
    task_id = first.json()["task_id"]
    async with get_session() as session:
        original_expiry = (await session.get(OfficeImageRow, (_ROOM, task_id, 0))).expires_at
    second = await client.post(path, headers=headers)
    assert second.status_code == 200
    async with get_session() as session:
        unchanged_expiry = (await session.get(OfficeImageRow, (_ROOM, task_id, 0))).expires_at
    assert unchanged_expiry == original_expiry and original_expiry is not None
    assert first.json() == second.json()
    assert first.json()["sha256"] == hashlib.sha256(_PROBE_BYTES).hexdigest()
    history = await messages.history(room=_ROOM, task_id=task_id, limit=5)
    assert len(history) == 1 and history[0]["to"] == DASHBOARD_UPLOAD_RECEIVER
    with pytest.raises(LookupError):
        await images.read_attachment(DASHBOARD_UPLOAD_RECEIVER, _ROOM, task_id, 0)
    await tasks.claim(room=_ROOM, task_id=task_id, agent=DASHBOARD_UPLOAD_RECEIVER, lease_seconds=60)
    monkeypatch.setattr(room_tools, "client_of", lambda ctx: DASHBOARD_UPLOAD_RECEIVER)
    msg = await room_tools.room_message_get(history[0]["id"], _ROOM, task_id, object())
    att = msg["attachments"][0]
    assert att["content"].encode() == _PROBE_BYTES and att["sha256"] == first.json()["sha256"]
    monkeypatch.delenv("OFFICE_DASHBOARD_FIXED_FILE_PROBE")
    assert (await client.post(path, headers=headers)).status_code == 404
    monkeypatch.setenv("OFFICE_DASHBOARD_FILE_UPLOADS", "1")
    assert (await client.post(path, headers={**_HEADERS, "X-Office-Upload-Id": _PROBE_KEY},
                              content=b"custom bytes")).status_code == 422
