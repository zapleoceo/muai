"""Published GitHub releases for explicitly granted editorial duties."""
from __future__ import annotations

from typing import Annotated
from urllib.parse import quote

import httpx
from fastapi import HTTPException
from pydantic import Field
from vera_shared.redact_view import redact_view

from dashboard.console.studio_team.plans import Form


class ReleaseQuery(Form):
    repository: Annotated[str, Field(pattern=r"^[A-Za-z0-9-]{1,39}/[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}$")]
    limit: Annotated[int, Field(ge=1, le=8)] = 5


async def releases(repository: str, limit: int, *, stable_only: bool = False) -> list[dict[str, str]]:
    async with httpx.AsyncClient(base_url="https://api.github.com", timeout=10,
                                 headers={"Accept": "application/vnd.github+json"}) as client:
        try:
            response = await client.get(f"/repos/{repository}/releases", params={"per_page": limit})
            if response.status_code == 404:
                raise HTTPException(404, "Публичный репозиторий не найден")
            response.raise_for_status()
            entries = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise HTTPException(502, "Не удалось прочитать публичные релизы GitHub") from exc
    if not isinstance(entries, list):
        raise HTTPException(502, "GitHub вернул неожиданный формат релизов")
    notes = []
    for entry in entries[:limit]:
        if not isinstance(entry, dict) or entry.get("draft") is not False:
            continue
        if stable_only and entry.get("prerelease") is not False:
            continue
        tag, published = entry.get("tag_name"), entry.get("published_at")
        if not isinstance(tag, str) or not tag or not isinstance(published, str) or not published:
            continue
        title, body = entry.get("name"), entry.get("body")
        notes.append({"tag": redact_view(tag), "published_at": published,
                      "title": redact_view(title if isinstance(title, str) else tag)[:240],
                      "summary": redact_view(body)[:2400] if isinstance(body, str) else "",
                      "url": f"https://github.com/{repository}/releases/tag/{quote(tag, safe='')}"})
    return notes
