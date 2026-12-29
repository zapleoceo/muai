"""Synthetic edition of BEER AI: a planned Saturday, a generated picture, a caption of the right length."""
from __future__ import annotations

import base64
import hashlib
import io
from datetime import datetime
from typing import Any

import pytest
from dashboard.console import studio_broker
from dashboard.console.department import editor_cover, editor_media
from dashboard.console.studio_team import state as st
from PIL import Image
from vera_shared.beer_ai import ICT

PLANNED = datetime(2026, 12, 26, 11, tzinfo=ICT)
EDITION = "2026-12-26"
SCENE = "A barista checks an AI ordering agent on a laptop beside a busy counter"
STORY = "A startup let an AI agent take the orders of a coffee shop"
ORDER = {"story": STORY, "anchors": ["a laptop with an order chat", "a barista"], "scene": SCENE,
         "headline": "Agents at work"}
LINK = "[OpenAI](https://openai.com/index/launch)"
CAPTION = f"{LINK} 🍺 " + "a" * 900
MODEL = {"id": "codex-sub/draws", "owned_by": "codex-sub", "eligible": True, "chat": "chat:fast",
         "output_modalities": ["text", "image"], "modalities": ["text"]}


def png(size: tuple[int, int] = (1536, 1024)) -> bytes:
    out = io.BytesIO()
    Image.effect_noise(size, 90).convert("RGB").save(out, format="PNG")
    return out.getvalue()


def drawn(data: bytes) -> dict[str, Any]:
    return {"status": "done", "files": [{"path": "out/call.png", "content_b64": base64.b64encode(data).decode(),
                                         "sha256": hashlib.sha256(data).hexdigest()}]}


class Broker:
    """Jobs by idempotency ticket. No model runs."""

    def __init__(self) -> None:
        self.models_, self.posts, self.jobs, self.reply, self.lose = [MODEL], [], {}, drawn(png()), 0

    async def models(self) -> list[dict]:
        return self.models_

    async def post_job(self, payload: dict, ticket: str, target: dict) -> dict:
        self.posts.append((payload, ticket, target))
        job = self.jobs.setdefault(ticket, len(self.jobs) + 1)
        if self.lose:
            self.lose -= 1
            raise studio_broker.BrokerError(502, "Брокер не ответил")
        return {"job_id": job}

    async def job(self, job_id: int) -> dict:
        assert job_id in self.jobs.values()
        return self.reply


def install(monkeypatch: pytest.MonkeyPatch, now: str = "2026-12-26T04:05:00+00:00") -> Broker:
    broker = Broker()
    for name in ("models", "post_job", "job"):
        monkeypatch.setattr(studio_broker, name, getattr(broker, name))
    monkeypatch.setattr(st, "clock", lambda: now)
    for module in (editor_cover, editor_media):
        monkeypatch.setattr(module, "after", lambda _seconds: now)
    monkeypatch.setenv("OWNER_TELEGRAM_ID", "123456")
    monkeypatch.setenv("BEER_AI_CHANNEL_ID", "-22")
    return broker


async def ready_cover() -> None:
    await st.put("editor_cover", EDITION, {**ORDER, "edition": EDITION, "state": "ready"})
    await st.put("editor_image", EDITION, {"jpeg": base64.b64encode(jpeg()).decode()})


def jpeg() -> bytes:
    out = io.BytesIO()
    Image.effect_noise((1080, 1080), 90).convert("RGB").save(out, format="JPEG", quality=90)
    return out.getvalue()


async def post(target: str = "owner", caption: str = CAPTION, request_id: str = "r1") -> dict:
    return await editor_media.queue(target, caption, PLANNED, request_id)


async def stored(target: str = "owner") -> dict:
    return await st.require("editor_post", f"{EDITION}:{target}")
