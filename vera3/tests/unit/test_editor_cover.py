"""The cover is a picture of the week's story from the subscription image model. The Broker is synthetic."""
from __future__ import annotations

import io

import pytest
from dashboard.console import studio_broker
from dashboard.console.department import editor_cover, editor_media
from dashboard.console.studio_team import state as st
from editor_kit import EDITION, MODEL, ORDER, PLANNED, SCENE, STORY, drawn, install, png
from fastapi import HTTPException
from PIL import Image
from vera_shared.llm.employee_roles import READER_RULES

pytestmark = pytest.mark.asyncio


async def row() -> dict:
    return await st.require("editor_cover", EDITION)


async def test_story_reaches_the_image_model_and_the_picture_is_kept(sqlite_db, monkeypatch) -> None:
    broker = install(monkeypatch)
    assert (await editor_cover.cover(**ORDER, scheduled_at=PLANNED, request_id="r1"))["state"] == "queued"
    await editor_media.advance()
    [(request, _, target)] = broker.posts
    assert request["messages"][0]["content"].count(READER_RULES) == 1
    text = request["messages"][-1]["content"]
    assert all(part in text for part in (STORY, *ORDER["anchors"], SCENE, ORDER["headline"], "no recognizable person"))
    # Only this subscription model may answer, and the option that switches off its image tool is absent.
    assert request["key_tier"] == "subscription" and request["subscription_models"] == [request["model"]] == [MODEL["id"]]
    assert "no_shell" not in request and target == {"capability": "chat:fast"}
    await editor_media.advance()
    assert (await row())["state"] == "ready"
    with Image.open(io.BytesIO(await editor_cover.image(EDITION))) as image:
        assert image.size == (1080, 1080) and image.format == "JPEG"
    again = await editor_cover.cover(**ORDER, scheduled_at=PLANNED, request_id="r2")
    assert again["state"] == "ready" and len(broker.posts) == 1
    with pytest.raises(HTTPException) as conflict:
        await editor_cover.cover(**{**ORDER, "scene": SCENE + " at night"}, scheduled_at=PLANNED, request_id="r3")
    assert conflict.value.status_code == 409


@pytest.mark.parametrize("headline", ["Новости \u0418\u0418", "Релиз https://example.org"])
async def test_cover_checks_visible_headline_before_order(headline: str) -> None:
    with pytest.raises(ValueError, match="AI латиницей|адреса"):
        editor_cover.Order(**{**ORDER, "headline": headline})


async def test_lost_reply_and_restart_find_the_same_job(sqlite_db, monkeypatch) -> None:
    broker = install(monkeypatch)
    broker.lose = 1
    await editor_cover.cover(**ORDER, scheduled_at=PLANNED, request_id="r1")
    await editor_media.advance()
    assert (await row())["state"] == "sending"
    broker.models_ = []  # the repeat sends the stored request and does not choose again
    await editor_media.advance()
    assert broker.posts[0] == broker.posts[1] and len(broker.jobs) == 1
    assert (await row())["state"] == "running"


async def test_no_image_model_waits_with_the_reason(sqlite_db, monkeypatch) -> None:
    broker = install(monkeypatch)
    broker.models_ = [{**MODEL, "output_modalities": ["text"]},
                      {**MODEL, "id": "gemini/paid-image", "owned_by": "gemini", "eligible": False}]
    await editor_cover.cover(**ORDER, scheduled_at=PLANNED, request_id="r1")
    await editor_media.advance()
    assert (await row())["error"] == editor_cover.NO_MODEL and not broker.posts


@pytest.mark.parametrize("reply", [
    {"status": "error", "error_code": "quota_exhausted"}, {"status": "done", "files": [], "text": "done"},
    {**drawn(png((64, 64))), "files": [{**drawn(png((64, 64)))["files"][0], "sha256": "0" * 64}]}])
async def test_failed_drawing_repeats_and_then_stops(sqlite_db, monkeypatch, reply) -> None:
    broker = install(monkeypatch)
    broker.reply = reply
    await editor_cover.cover(**ORDER, scheduled_at=PLANNED, request_id="r1")
    for _ in range(10):
        await editor_media.advance()
    assert (await row())["state"] == "failed" and len(broker.jobs) == editor_cover.ATTEMPTS
    assert await editor_cover.image(EDITION) is None
    assert (await editor_cover.cover(**{**ORDER, "headline": "New try"}, scheduled_at=PLANNED, request_id="r2"))["state"] == "queued"


async def test_refused_request_is_not_sent_forever(sqlite_db, monkeypatch) -> None:
    broker = install(monkeypatch)

    async def refuse(*_args: object) -> dict:
        broker.posts.append(None)
        raise studio_broker.BrokerError(502, "Брокер отклонил запрос (400)", status=400)
    monkeypatch.setattr(studio_broker, "post_job", refuse)
    await editor_cover.cover(**ORDER, scheduled_at=PLANNED, request_id="r1")
    for _ in range(10):
        await editor_media.advance()
    assert (await row())["state"] == "failed" and len(broker.posts) == editor_cover.ATTEMPTS


@pytest.mark.parametrize("sees", [True, False])
async def test_approved_references_go_only_to_a_model_that_sees(sqlite_db, monkeypatch, sees) -> None:
    broker = install(monkeypatch)
    if sees:
        broker.models_ = [MODEL, {**MODEL, "id": "codex-sub/sees", "modalities": ["text", "image"]}]
    await st.put("editor_reference", "synthetic", {"image": "data:image/png;base64,QUJD"})
    await editor_cover.cover(**ORDER, scheduled_at=PLANNED, request_id="r1")
    await editor_media.advance()
    [(request, _, _)] = broker.posts
    content = request["messages"][-1]["content"]
    if sees:
        assert request["model"] == "codex-sub/sees" and "approved references" in content[0]["text"]
        assert content[1]["image_url"]["url"] == "data:image/png;base64,QUJD"
    else:
        assert "no recognizable person" in content
