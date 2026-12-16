"""gateway.locations — приём точек: только вымышленные координаты (#10835)."""
from __future__ import annotations

import base64

import pytest
from fastapi import HTTPException
from gateway import locations as loc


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
    assert methods == {("/v1/location/owntracks", "POST"), ("/v1/location/devices", "POST")}
