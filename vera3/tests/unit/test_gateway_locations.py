"""gateway.locations — приём точек: только вымышленные координаты (#10835)."""
from __future__ import annotations

import base64
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from gateway import locations as loc
from gateway import locations_repo


class FakeStore:
    def __init__(self):
        self.devices: dict[str, dict] = {}
        self.points: dict[tuple, tuple] = {}

    async def get_device(self, device_id):
        return self.devices.get(device_id)

    async def create_device(self, device_id, kind, label, token_sha256):
        if device_id in self.devices:
            return False
        self.devices[device_id] = {"device_id": device_id, "token_sha256": token_sha256,
                                   "enabled": False, "revoked_at": None}
        return True

    async def add_point(self, device_id, ts, lat, lon, acc_m):
        key = (device_id, ts)
        if key in self.points:
            return False
        self.points[key] = (lat, lon, acc_m)
        return True

    async def set_enabled(self, device_id, enabled):
        if device_id not in self.devices:
            return False
        self.devices[device_id]["enabled"] = enabled
        return True

    async def revoke(self, device_id):
        if device_id not in self.devices:
            return False
        self.devices[device_id]["revoked_at"] = object()
        self.devices[device_id]["enabled"] = False
        return True

    async def delete_points(self, device_id):
        keys = [k for k in self.points if k[0] == device_id]
        for k in keys:
            del self.points[k]
        return len(keys)

    async def purge_expired(self, now):
        return 0


def basic(user, pwd):
    return "Basic " + base64.b64encode(f"{user}:{pwd}".encode()).decode()


def point(tst=1_800_000_000, lat=10.0, lon=20.0):
    return {"_type": "location", "tst": tst, "lat": lat, "lon": lon, "acc": 12}


async def make(store, device_id, enable=True):
    r = await loc.register_device(store, loc.DeviceIn(device_id=device_id, kind="owntracks"))
    assert r["enabled"] is False
    store.devices[device_id]["enabled"] = enable
    return r["token"]


@pytest.mark.asyncio
async def test_new_device_is_disabled_until_owner_enables():
    st = FakeStore()
    tok = await make(st, "phone", enable=False)
    with pytest.raises(HTTPException) as e:
        await loc.receive_point(st, basic("phone", tok), point())
    assert e.value.status_code == 403 and not st.points


@pytest.mark.asyncio
async def test_revoking_one_device_does_not_affect_other():
    st = FakeStore()
    t1, t2 = await make(st, "phone"), await make(st, "scooter")
    st.devices["phone"]["revoked_at"] = object()
    with pytest.raises(HTTPException) as e:
        await loc.receive_point(st, basic("phone", t1), point())
    assert e.value.status_code == 401
    assert (await loc.receive_point(st, basic("scooter", t2), point()))["stored"] is True


@pytest.mark.asyncio
async def test_repeated_point_does_not_double_history():
    st = FakeStore()
    tok = await make(st, "phone")
    assert (await loc.receive_point(st, basic("phone", tok), point()))["stored"] is True
    assert (await loc.receive_point(st, basic("phone", tok), point()))["stored"] is False
    assert len(st.points) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("auth", [None, "Bearer x", "Basic !!!", basic("phone", "wrong"),
                                  basic("ghost", "x")])
async def test_bad_credentials_rejected(auth):
    st = FakeStore()
    await make(st, "phone")
    with pytest.raises(HTTPException) as e:
        await loc.receive_point(st, auth, point())
    assert e.value.status_code == 401 and not st.points


@pytest.mark.asyncio
async def test_token_stored_only_as_hash():
    st = FakeStore()
    tok = await make(st, "phone")
    assert tok not in str(st.devices) and loc.hash_token(tok) == st.devices["phone"]["token_sha256"]


@pytest.mark.asyncio
async def test_duplicate_device_and_unknown_kind_rejected():
    st = FakeStore()
    await make(st, "phone")
    with pytest.raises(HTTPException) as e:
        await loc.register_device(st, loc.DeviceIn(device_id="phone", kind="owntracks"))
    assert e.value.status_code == 409
    with pytest.raises(HTTPException) as e:
        await loc.register_device(st, loc.DeviceIn(device_id="x", kind="drone"))
    assert e.value.status_code == 422


@pytest.mark.parametrize("body", [
    {"_type": "lwt"}, {"_type": "location", "lat": 91, "lon": 0, "tst": 1},
    {"_type": "location", "lat": 0, "lon": 181, "tst": 1}, {"_type": "location", "lat": "a"},
])
def test_non_points_and_bad_coordinates_ignored(body):
    assert loc.parse_owntracks(body) is None


def test_no_read_route_exposed():
    methods = {(r.path, m) for r in loc.router.routes for m in r.methods}
    assert not [m for _, m in methods if m == "GET"]
    assert ("/v1/location/owntracks", "POST") in methods


# --- SQL-слой и маршруты (сессия подменяется, как в test_gateway_events) ---

class _Ctx:
    def __init__(self, session):
        self._s = session

    async def __aenter__(self):
        return self._s

    async def __aexit__(self, *exc):
        return False


def _session(get=None, scalar=None):
    s = MagicMock()
    s.get = AsyncMock(return_value=get)
    s.execute = AsyncMock(return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=scalar)))
    return s


@pytest.mark.asyncio
async def test_sql_get_device_missing_and_present():
    repo = locations_repo.SqlLocationStore()
    with patch.object(locations_repo, "get_session", lambda: _Ctx(_session(get=None))):
        assert await repo.get_device("x") is None
    row = SimpleNamespace(device_id="phone", token_sha256="h", enabled=True, revoked_at=None)
    with patch.object(locations_repo, "get_session", lambda: _Ctx(_session(get=row))):
        assert await repo.get_device("phone") == {
            "device_id": "phone", "token_sha256": "h", "enabled": True, "revoked_at": None}


@pytest.mark.asyncio
@pytest.mark.parametrize("returned,expected", [("phone", True), (None, False)])
async def test_sql_create_device_and_add_point_report_insert_or_conflict(returned, expected):
    repo = locations_repo.SqlLocationStore()
    with patch.object(locations_repo, "get_session", lambda: _Ctx(_session(scalar=returned))):
        assert await repo.create_device("phone", "owntracks", None, "h") is expected
        assert await repo.add_point("phone", datetime(2027, 1, 1), 10.0, 20.0, None) is expected


@pytest.mark.asyncio
async def test_routes_delegate_to_store_and_guard_registration():
    st = FakeStore()
    with patch.object(loc, "_store", lambda: st), \
            patch.object(loc, "check_internal_secret", lambda s: None):
        r = await loc.create_device(loc.DeviceIn(device_id="phone", kind="owntracks"), "secret")
        st.devices["phone"]["enabled"] = True
        out = await loc.owntracks(point(), basic("phone", r["token"]))
        assert out == {"stored": True}
        out = await loc.owntracks({"_type": "lwt"}, basic("phone", r["token"]))
        assert out["stored"] is False
    with pytest.raises(HTTPException) as e:
        await loc.create_device(loc.DeviceIn(device_id="x", kind="tracker"), "wrong")
    assert e.value.status_code == 401


def test_store_factory_returns_sql_store():
    assert isinstance(loc._store(), locations_repo.SqlLocationStore)


@pytest.mark.asyncio
async def test_owner_controls_enable_revoke_delete_and_purge():
    st = FakeStore()
    tok = await make(st, "phone", enable=False)
    await make(st, "scooter")
    with patch.object(loc, "_store", lambda: st), \
            patch.object(loc, "check_internal_secret", lambda s: None):
        assert await loc.set_enabled("phone", loc.EnabledIn(enabled=True), "s") == {"ok": True}
        assert (await loc.receive_point(st, basic("phone", tok), point()))["stored"] is True
        assert await loc.delete_points("phone", "s") == {"deleted": 1}
        assert await loc.revoke_device("phone", "s") == {"ok": True}
        with pytest.raises(HTTPException) as e:
            await loc.receive_point(st, basic("phone", tok), point())
        assert e.value.status_code == 401
        assert st.devices["scooter"]["revoked_at"] is None
        assert await loc.purge("s") == {"deleted": 0}
        for call in (loc.revoke_device("ghost", "s"),
                     loc.set_enabled("ghost", loc.EnabledIn(enabled=True), "s")):
            with pytest.raises(HTTPException) as e:
                await call
            assert e.value.status_code == 404


@pytest.mark.asyncio
async def test_sql_owner_controls_use_session():
    repo = locations_repo.SqlLocationStore()
    s = MagicMock()
    s.execute = AsyncMock(return_value=MagicMock(
        scalar_one_or_none=MagicMock(return_value="phone"), rowcount=3,
        all=MagicMock(return_value=[("phone", 90)])))
    with patch.object(locations_repo, "get_session", lambda: _Ctx(s)):
        assert await repo.set_enabled("phone", True) is True
        assert await repo.revoke("phone") is True
        assert await repo.delete_points("phone") == 3
    s2 = MagicMock()
    first = MagicMock(all=MagicMock(return_value=[("phone", 90), ("scooter", 30)]))
    later = MagicMock(rowcount=2)
    s2.execute = AsyncMock(side_effect=[first, later, later])
    with patch.object(locations_repo, "get_session", lambda: _Ctx(s2)):
        assert await repo.purge_expired(datetime(2027, 1, 1)) == 4
