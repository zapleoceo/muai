"""One reproducible editorial cover per edition, stored as a small drawing recipe."""
from __future__ import annotations

import hashlib
import io
import json
from datetime import datetime
from typing import Literal

from fastapi import HTTPException
from PIL import Image, ImageDraw, ImageFont
from pydantic import BaseModel, ConfigDict, Field
from vera_shared.db import studio_state
from vera_shared.llm.broker_client import chat_async_via_broker

from dashboard.console.department.public_news import ICT, edition_end


class Design(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    accent: Literal["amber", "lime", "coral"]
    rings: int = Field(ge=2, le=8)


def render(edition: str, design: Design) -> bytes:
    color = {"amber": "#edba59", "lime": "#adcb63", "coral": "#ec866c"}[design.accent]
    image = Image.new("RGB", (1080, 1080), "#152729")
    draw = ImageDraw.Draw(image)
    for i in range(design.rings):
        radius = 65 + i * 44
        draw.ellipse((775-radius, 325-radius, 775+radius, 325+radius), outline=color, width=12)
    draw.text((64, 640), "BEER AI", fill="white", font=ImageFont.load_default(size=148))
    draw.text((72, 872), edition, fill=color, font=ImageFont.load_default(size=60))
    out = io.BytesIO()
    image.save(out, format="PNG")
    return out.getvalue()


async def cover(request_id: str) -> dict:
    edition = edition_end(datetime.now(ICT)).date().isoformat()
    key = f"beer-ai-cover:{edition}"
    record = await studio_state.find("editor_cover", edition)
    if record is None:
        reply, _ = await chat_async_via_broker(
            agent="studio", workflow="beer-ai-cover", idempotency_key=key,
            free_only=True, no_shell=True, max_tokens=50, temperature=0,
            response_format={"type": "json_object"},
            messages=[{"role": "user", "content": (
                f"Design the BEER AI weekly cover for {edition}. Return JSON with only "
                "accent (amber, lime or coral) and rings (integer from 2 to 8)."
            )}],
        )
        try:
            design = Design.model_validate(json.loads(reply))
        except ValueError as exc:
            raise HTTPException(502, "Брокер вернул неверный макет") from exc
        async with studio_state.atomic():
            record = await studio_state.find("editor_cover", edition)
            if record is None:
                record = await studio_state.put("editor_cover", edition, design.model_dump())
    data = render(edition, Design.model_validate({k: record[k] for k in Design.model_fields}))
    return {"edition": edition, "width": 1080, "height": 1080, "sha256": hashlib.sha256(data).hexdigest()}
