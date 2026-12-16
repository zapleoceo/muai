"""Synthetic installation proofs only. Never start or connect a real Listener."""
from __future__ import annotations

import hashlib
import time
from datetime import UTC, datetime, timedelta

import pytest
from console_kit import BASE, client, console_app
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from dashboard.console import listener_devices as devices

pytestmark = pytest.mark.asyncio
LIST = "/console/api/connectors"
PATH = LIST + "/listener"
SIGNAL = "/console/listener/signal"


def approval(key, name="Notebook"):
    code = hashlib.sha256(key.public_key().public_bytes_raw()).hexdigest()[:32]
    return {"name": name, "model": "Demo", "code": code, "confirmed": True}


def proof(key, delay=1000):
    sent = time.time_ns() // 1_000_000 + delay
    msg = f"vera-listener/v1|{sent}|Windows|11|0.1.1"
    return {"sent": sent, "system": "Windows", "release": "11", "client": "0.1.1",
            "public": key.public_key().public_bytes_raw().hex(),
            "signature": key.sign(msg.encode()).hex()}


async def test_identical_names_offline_rename_and_reconnect(sqlite_db, monkeypatch):
    monkeypatch.setenv("CONSOLE_BASE_URL", BASE)
    a, b = Ed25519PrivateKey.generate(), Ed25519PrivateKey.generate()
    app = console_app()
    async with client(app) as owner, client(app, signed_in=False) as laptop:
        async def rows():
            response = await owner.get(LIST)
            assert all(approval(key)["code"] not in response.text for key in [a, b])
            assert "public" not in response.text and "signature" not in response.text
            return {r["id"]: r for r in response.json() if r["key"] == "listener"}

        async def connect(key):
            result = await owner.post(PATH + "/approve", json=approval(key))
            assert result.status_code == 200
            return result.json()["id"]

        one, two = await connect(a), await connect(b)
        assert one != two and not (await rows())[one]["trusted"]
        assert (await owner.post(PATH + "/approve", json=approval(a))).status_code == 409
        signal = proof(a)
        assert (await laptop.post(SIGNAL, json=signal)).status_code == 204
        assert (await laptop.post(SIGNAL, json=signal)).status_code == 403
        assert (await laptop.post(SIGNAL, json=proof(b))).status_code == 204
        both = await rows()
        for uid in [one, two]:
            assert both[uid]["title"] == "Listener · Notebook · " + uid[:8]
            assert both[uid]["trusted"] and both[uid]["state"] == "connected"
            assert both[uid]["model"] == "Demo" and both[uid]["os"] == "Windows 11"
        url = f"{PATH}/{one}"
        assert (await owner.post(url + "/rename", json={"name": "Desktop"})).status_code == 200
        assert (await laptop.post(SIGNAL, json=proof(a, 3000))).status_code == 204
        renamed = await rows()
        assert renamed[one]["title"] == "Listener · Desktop" and renamed[one]["trusted"]
        assert renamed[two]["title"] == "Listener · Notebook"
        row = await devices.st.require(devices.KIND, one)
        old = (datetime.now(UTC) - timedelta(minutes=8)).isoformat()
        await devices.st.put(devices.KIND, one, {**row, "seen": old})
        assert (await rows())[one]["state"] == "stale"
        assert (await laptop.post(SIGNAL, json=proof(a, 5000))).status_code == 204
        assert (await rows())[one]["state"] == "connected"
        assert (await owner.post(url + "/disable", json={"confirmed":False})).status_code == 400
        assert (await owner.post(url + "/disable", json={"confirmed":True})).status_code == 200
        assert (await laptop.post(SIGNAL, json=proof(a, 6000))).status_code == 403
        off = await rows()
        assert off[one]["state"] == "inactive" and not off[one]["trusted"]
        assert off[two] == renamed[two]
        wrong = {**approval(b), "expected":one}
        assert (await owner.post(PATH + "/approve", json=wrong)).status_code == 409
        assert await connect(a) == one
        assert not (await rows())[one]["trusted"]
        assert (await laptop.post(SIGNAL, json=proof(a, 7000))).status_code == 204
        assert (await rows())[one]["trusted"]


async def test_no_trust_by_name_or_metadata(sqlite_db, monkeypatch):
    monkeypatch.setenv("CONSOLE_BASE_URL", BASE)
    app = console_app()
    key, other = Ed25519PrivateKey.generate(), Ed25519PrivateKey.generate()
    body = approval(key)
    url = PATH + "/approve"
    async with client(app) as owner, client(app, signed_in=False) as guest:
        assert (await guest.post(url, json=body)).status_code == 401
        assert (await owner.post(url, json=body, headers={"origin":"https://example.org"})).status_code == 403
        assert (await owner.post(url, json={**body, "confirmed":False})).status_code == 400
        for bad in [{"name":"  "}, {"model":"00-11-AA-BB-11-22"}, {"serial":"ignored"}]:
            assert (await owner.post(url, json={**body, **bad})).status_code == 422
        uid = (await owner.post(url, json=body)).json()["id"]
        correct = proof(key)
        for invalid in [proof(other), {**proof(other), "name":body["name"]},
                        {**proof(other), "public":correct["public"]},
                        {**correct, "release":"10"}, proof(key, -200000), {}]:
            assert (await guest.post(SIGNAL, json=invalid)).status_code == 403
        assert (await guest.post(SIGNAL, content=b"x" * 1100)).status_code == 413
        assert (await devices.devices())[0]["id"] == uid
        assert not (await devices.devices())[0]["trusted"]
        assert len(await devices.devices()) == 1
