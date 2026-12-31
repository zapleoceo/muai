"""`duet_http.py` was split by duty without changing the userbot adapter's addresses or outer functions.

Every outer function still exists once, with the same parameters, in the module that owns it.
The HTTP module keeps no adapter for moved names, the modules import each other without a cycle,
and a patch of the send lands where the router really calls it.
"""
from __future__ import annotations

import ast
import importlib
import inspect
from pathlib import Path
from typing import get_args

import httpx
import pytest
from fastapi import FastAPI
from ingestor_telegram import (
    duet_approved,
    duet_check,
    duet_file,
    duet_http,
    duet_requests,
)

SERVICE = Path(__file__).resolve().parents[2] / "services" / "ingestor-telegram"
PACKAGE = SERVICE / "src" / "ingestor_telegram"
SPLIT = ("duet_http", "duet_requests", "duet_read", "duet_send_state", "duet_approved")

#: Home module and parameters of every outer function the adapter had before the split.
FUNCTIONS = {
    "duet_http": {"router": "client"},
    "duet_approved": {"execute_approved": "async client, pending_id"},
    "duet_read": {"answer": "async client, args, pages, grant"},
    "duet_send_state": {
        "status": "async pending_id, grant",
        "queued": "async args, preview, family",
        "replayed": "async args, family",
    },
    "duet_requests": {},
}
#: The old private names; none may survive in `duet_http`, in any spelling.
MOVED = {"_execute", "_view", "_status", "_next", "_queued", "_replayed", "_Voided", "_MODELS",
         "_Arguments", "_Chats", "_History", "_Search", "_Prepare", "_Status", "_NEXT", "_NEXT_CHECK",
         "Peer", "Limit", "Query", "Cursor", "MessageId", "PREPARE_UNITS", "execute_approved",
         "answer", "status", "queued", "replayed", "Chats", "History", "Search"}
#: Which split modules each one may import; anything else would be a cycle or a detour.
IMPORTS = {
    "duet_http": {"duet_approved", "duet_read", "duet_requests", "duet_send_state"},
    "duet_read": {"duet_requests", "duet_send_state"},
    "duet_send_state": {"duet_requests"},
    "duet_requests": set(),
    "duet_approved": set(),
}


def module(name):
    return importlib.import_module(f"ingestor_telegram.{name}")


def shape(function):
    out = [p.name if p.default is p.empty else f"{p.name}={p.default!r}"
           for p in inspect.signature(function).parameters.values()]
    prefix = "async " if inspect.iscoroutinefunction(function) else ""
    return (prefix + ", ".join(out)).strip()


def own_functions(name):
    m = module(name)
    return {key: value for key, value in vars(m).items()
            if not key.startswith("_") and inspect.isfunction(value) and value.__module__ == m.__name__}


def split_imports(name):
    tree = ast.parse((PACKAGE / f"{name}.py").read_text(encoding="utf-8"))
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "ingestor_telegram":
            found |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and (node.module or "").startswith("ingestor_telegram."):
            found.add(node.module.removeprefix("ingestor_telegram."))
    return found & set(SPLIT)


def test_the_http_addresses_are_the_same():
    routes = [(route.path, sorted(route.methods)) for route in duet_http.router(object()).routes]
    assert routes == [("/duet/execute", ["POST"]), ("/duet/{operation}", ["POST"]),
                      ("/hub/{operation}", ["POST"])]
    assert get_args(duet_requests.Operation) == (
        "chats", "history", "search", "prepare", "status", "check", "file")


def test_each_operation_keeps_its_request_model_and_limits():
    assert duet_requests.MODELS == {
        "scheduled": duet_requests.Scheduled,
        "chats": duet_requests.Chats, "history": duet_requests.History,
        "search": duet_requests.Search, "prepare": duet_requests.Prepare,
        "status": duet_requests.Status, "check": duet_check.CheckSend, "file": duet_file.ReadFile,
        "upload_part": duet_requests.Upload}
    assert duet_requests.PREPARE_UNITS == 3500
    for model in (duet_requests.Chats, duet_requests.History, duet_requests.Search,
                  duet_requests.Prepare, duet_requests.Status):
        assert model.model_config.get("extra") == "forbid", model


def test_the_outer_functions_are_the_same_and_each_has_one_home():
    for name, expected in FUNCTIONS.items():
        assert {key: shape(value) for key, value in own_functions(name).items()} == expected, name


def test_the_http_module_keeps_no_adapter_for_moved_names():
    assert not {key for key in MOVED if hasattr(duet_http, key)}


def test_modules_import_each_other_without_a_cycle():
    assert {name: split_imports(name) for name in SPLIT} == IMPORTS


def test_each_module_has_at_most_200_lines():
    for name in SPLIT:
        lines = (PACKAGE / f"{name}.py").read_text(encoding="utf-8").splitlines()
        assert len(lines) <= 200, name


def test_the_new_modules_go_into_the_service_image():
    dockerfile = (SERVICE / "Dockerfile").read_text(encoding="utf-8")
    assert "COPY services/ingestor-telegram/src/ ./src/" in dockerfile
    assert 'packages = ["src/ingestor_telegram"]' in (SERVICE / "pyproject.toml").read_text(encoding="utf-8")
    assert all((PACKAGE / f"{name}.py").is_file() for name in SPLIT)


@pytest.mark.asyncio
async def test_a_patched_send_is_the_one_the_router_calls(monkeypatch):
    calls = []

    async def fake(client, pending_id):
        calls.append((client, pending_id))
        return {"pending_id": pending_id, "status": "sent", "message_id": 7}

    monkeypatch.setenv("DUET_APPROVAL_SECRET", "approval-secret")
    monkeypatch.setattr(duet_approved, "execute_approved", fake)
    client = object()
    app = FastAPI()
    app.include_router(duet_http.router(client))
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        response = await http.post("/duet/execute", json={"pending_id": "a" * 32},
                                   headers={"x-duet-approval": "approval-secret"})
    assert response.status_code == 200
    assert response.json() == {"pending_id": "a" * 32, "status": "sent", "message_id": 7}
    assert calls == [(client, "a" * 32)]
