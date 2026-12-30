from __future__ import annotations

import json
from unittest.mock import AsyncMock

import pytest
from dashboard.console.studio_team import torrent
from fastapi import HTTPException


@pytest.mark.asyncio
@pytest.mark.parametrize(("task", "query"), [
    ("Нужен Ubuntu 24.04.5 Server amd64", "ubuntu 24.04 server amd64"),
    ("Debian netinst до 800 МБ", "debian netinst"),
    ("Найди LibreOffice Windows x64", "libreoffice windows x64"),
    ("Нужен 7-Zip Windows x64", "7-zip windows x64"),
])
async def test_profile_queries_only_torrent(monkeypatch, task, query):
    data = {"results": [{"provenance": "unverified_index"}], "sources": []}
    call = AsyncMock(return_value={"isError": False, "content": [{"text": json.dumps(data)}]})
    monkeypatch.setattr(torrent.agent_tools, "call_tool", call)
    assert json.loads(await torrent.context(task))["results"] == []
    call.assert_awaited_once_with("persona:staff-torrent-search", torrent.TOOL, {"query": query})


@pytest.mark.asyncio
async def test_refused_grant_stops_run(monkeypatch):
    monkeypatch.setattr(torrent.agent_tools, "call_tool", AsyncMock(return_value={"isError": True}))
    with pytest.raises(HTTPException) as error:
        await torrent.context("Ubuntu Server")
    assert error.value.status_code == 503


def test_exact_release_and_missing_size() -> None:
    name = "ubuntu-24.04.5-live-server-amd64.iso"
    row = {"name": name, "source": "releases.ubuntu.com", "provenance": "official_distribution",
           "torrent_url": f"https://releases.ubuntu.com/24.04/{name}.torrent"}
    assert torrent.matches("Ubuntu 24.04.5 Server amd64", row)
    assert not torrent.matches("Ubuntu 24.04.99 Server amd64", row)
    assert not torrent.matches("Ubuntu 24.04.5 Server amd64 до 1 ГБ", row)


def test_publisher_download_reference() -> None:
    name = "debian-13.8.0-amd64-netinst.iso"
    row = {"name": name, "source": "cdimage.debian.org"}
    assert not torrent.download_reference(row)
    assert not torrent.download_reference({**row, "torrent_url": f"https://example.org/{name}.torrent"})
    assert torrent.download_reference({**row, "magnet_uri": "magnet:?xt=urn:btih:" + "a" * 40})


def test_debian_limit_uses_reported_payload_size() -> None:
    row = {"name": "debian-13.8.0-amd64-netinst.iso", "source": "cdimage.debian.org",
           "provenance": "official_distribution", "size": "800 MiB"}
    assert torrent.matches("Debian netinst до 800 МиБ", row)
    assert not torrent.matches("Debian netinst до 800 МБ", row)


def test_windows_publisher_requires_verified_origin() -> None:
    name = "LibreOffice-26.8-Windows-x64.msi"
    row = {"name": name, "source": "download.documentfoundation.org",
           "torrent_url": f"https://download.documentfoundation.org/stable/{name}.torrent"}
    assert not torrent.matches("LibreOffice Windows x64", row)
    assert torrent.matches("LibreOffice Windows x64", {**row, "provenance": "official_distribution"})


@pytest.mark.asyncio
async def test_delivery_uses_first_matched_reference_only_on_request(monkeypatch):
    name = "debian-13.8.0-amd64-netinst.iso"
    row = {"name": name, "source": "cdimage.debian.org", "provenance": "official_distribution",
           "torrent_url": f"https://cdimage.debian.org/debian-cd/current/amd64/bt-cd/{name}.torrent"}
    data = {"results": [row], "sources": []}
    reply = {"isError": False, "content": [{"text": json.dumps(data)}]}
    monkeypatch.setattr(torrent.agent_tools, "call_tool", AsyncMock(return_value=reply))
    submit = AsyncMock(return_value={"id": 7, "status": "queued"})
    monkeypatch.setattr(torrent, "queue_delivery", submit)
    await torrent.context("Debian netinst")
    submit.assert_not_awaited()
    result = json.loads(await torrent.context("В Download Station: Debian netinst"))
    assert result["delivery"] == {"id": 7, "status": "queued"}
    assert submit.await_args.args[0]["torrent_url"] == row["torrent_url"]
