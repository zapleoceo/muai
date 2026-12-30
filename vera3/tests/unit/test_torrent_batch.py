from __future__ import annotations

import json
from unittest.mock import AsyncMock

import pytest
from dashboard.console.studio_team import torrent, torrent_batch
from fastapi import HTTPException


def row(product: str = "debian", size: str | None = "700 MB") -> dict:
    name = f"{product}-13.8.0-amd64-netinst.iso"
    return {"name": name, "source": "cdimage.debian.org", "size": size,
            "provenance": "official_distribution",
            "torrent_url": f"https://cdimage.debian.org/current/{name}.torrent"}


def reply(rows: list[dict], statuses: tuple[str, ...] = ("ok",)) -> dict:
    return {"isError": False, "content": [{"text": json.dumps({"results": rows,
            "sources": [{"source": str(i), "status": status}
                        for i, status in enumerate(statuses)]})}]}


@pytest.mark.asyncio
async def test_order_duplicates_and_independent_limits(monkeypatch):
    call = AsyncMock(return_value=reply([row()]))
    monkeypatch.setattr(torrent_batch.agent_tools, "call_tool", call)
    requests = ["Debian netinst до 600 МБ", "Debian netinst до 800 МБ",
                "Debian netinst до 600 МБ"]
    data = json.loads(await torrent.context(requests))
    assert data["schema_version"] == 2
    assert [item["request"] for item in data["items"]] == requests
    assert [item["index"] for item in data["items"]] == [0, 1, 2]
    assert [item["status"] for item in data["items"]] == ["not_found", "found", "not_found"]
    assert call.await_count == 3


@pytest.mark.asyncio
@pytest.mark.parametrize(("rows", "statuses", "status"), [
    ([row()], ("ok",), "found"),
    ([row()], ("ok", "timeout"), "partial"),
    ([{**row(), "torrent_url": None}], ("ok",), "partial"),
    ([], ("empty",), "not_found"),
    ([], ("empty", "error"), "partial"),
    ([], ("error", "timeout"), "error"),
])
async def test_item_statuses(monkeypatch, rows, statuses, status):
    monkeypatch.setattr(torrent_batch.agent_tools, "call_tool",
                        AsyncMock(return_value=reply(rows, statuses)))
    item = json.loads(await torrent.context("Debian netinst"))["items"][0]
    assert item["status"] == status


@pytest.mark.asyncio
async def test_both_addresses_and_metadata_without_fabrication(monkeypatch):
    candidate = {**row(), "magnet_uri": "magnet:?xt=urn:btih:" + "a" * 40}
    monkeypatch.setattr(torrent_batch.agent_tools, "call_tool",
                        AsyncMock(return_value=reply([candidate])))
    item = json.loads(await torrent.context("Debian netinst"))["items"][0]
    assert item["candidate"]["torrent_url"] == candidate["torrent_url"]
    assert item["candidate"]["magnet_uri"] == candidate["magnet_uri"]
    assert item["candidate"]["version"] is None
    assert item["candidate"]["seeders"] is None
    assert item["download_reference"] == candidate["torrent_url"]


@pytest.mark.parametrize("candidate", [row(), {**row(), "magnet_uri": "magnet:invalid"},
                                       {**row(), "magnet_uri": "https://[invalid"}])
def test_invalid_or_missing_magnet_does_not_hide_torrent(candidate):
    assert torrent.download_reference(candidate) == {
        "magnet_uri": None, "torrent_url": candidate["torrent_url"],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [TimeoutError(), RuntimeError("private detail"),
                                     {"isError": True}, reply([], ()),
                                     {"isError": False, "content": [{"text": "not JSON"}]}])
async def test_error_isolation(monkeypatch, failure):
    call = AsyncMock(side_effect=[failure, reply([row()])])
    monkeypatch.setattr(torrent_batch.agent_tools, "call_tool", call)
    items = json.loads(await torrent.context("Ubuntu Server\nDebian netinst"))["items"]
    assert [item["status"] for item in items] == ["error", "found"]
    assert "private detail" not in json.dumps(items)


@pytest.mark.asyncio
async def test_validation_error_is_local(monkeypatch):
    call = AsyncMock(return_value=reply([row()]))
    monkeypatch.setattr(torrent_batch.agent_tools, "call_tool", call)
    items = json.loads(await torrent.context(["???", "Debian netinst"]))["items"]
    assert [item["status"] for item in items] == ["error", "found"]
    assert call.await_count == 1


@pytest.mark.parametrize("task", [[], [""], ["Debian"] * 21, '["Debian", 1]', '[broken'])
def test_invalid_batch(task):
    with pytest.raises(HTTPException):
        torrent_batch.requests(task)


def test_supported_input_formats():
    assert torrent_batch.requests("1. Ubuntu server\n2. Debian netinst") == [
        "Ubuntu server", "Debian netinst",
    ]
    assert torrent_batch.requests('["Debian netinst", "Ubuntu server"]') == [
        "Debian netinst", "Ubuntu server",
    ]


@pytest.mark.asyncio
async def test_one_candidate_with_reference_and_no_unverified_download(monkeypatch):
    candidates = [{**row(), "torrent_url": None}, row(), row("ubuntu"),
                  {**row(), "provenance": "unverified_index"}]
    monkeypatch.setattr(torrent_batch.agent_tools, "call_tool",
                        AsyncMock(return_value=reply(candidates)))
    item = json.loads(await torrent.context("Debian netinst"))["items"][0]
    assert item["status"] == "found"
    assert item["candidate"]["torrent_url"] == row()["torrent_url"]
    assert item["candidate"]["magnet_uri"] is None


@pytest.mark.asyncio
async def test_unavailable_addresses_are_null(monkeypatch):
    monkeypatch.setattr(torrent_batch.agent_tools, "call_tool", AsyncMock(return_value=reply([
        {**row(), "torrent_url": "https://untrusted.example/file.torrent"},
    ])))
    item = json.loads(await torrent.context("Debian netinst"))["items"][0]
    assert item["status"] == "partial"
    assert item["candidate"]["torrent_url"] is None
    assert item["candidate"]["magnet_uri"] is None
    assert item["download_reference"] is None
