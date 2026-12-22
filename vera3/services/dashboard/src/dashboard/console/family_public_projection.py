"""Explicit read-only projection of the current family register."""
from __future__ import annotations

import base64
import io
import ipaddress
import re
from functools import lru_cache
from typing import Any
from urllib.parse import urlsplit

from PIL import Image, ImageOps

_REVOKED = "Отозвано владельцем"
_INLINE = re.compile(r"^Фото профиля: data:image/(?:jpeg|png|webp);base64,([A-Za-z0-9+/=]+)$", re.M)
_PRIVATE_LINE = re.compile(
    r"(?:Фото профиля:|https?://|blob:|data:|/_blob/|/console/|/events/|/api/|"
    r"(?:password|passwd|token|secret|authorization|пароль)\s*[:=]|Bearer\s|BEGIN .*PRIVATE KEY|"
    r"(?:sk-(?:proj-)?|gh[pousr]_|xox[baprs]-)[A-Za-z0-9_-]{16,})",
    re.I,
)
_PRIVATE_HOSTS = (
    "zapleo.com", "veranda.my", "chatgpt.com", "openai.com", "google.com", "googleusercontent.com",
    "slack.com", "telegram.org", "t.me", "dropbox.com", "notion.so", "sharepoint.com",
    "office.com", "onedrive.live.com", "icloud.com",
)


def _revoked(row: dict[str, Any]) -> bool:
    return str(row.get("confidence") or "").startswith(_REVOKED)


def _display(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return "\n".join(line for line in value.splitlines() if not _PRIVATE_LINE.search(line)).strip()


def _source_url(value: Any) -> str:
    if not isinstance(value, str) or not value.isascii() or "\\" in value or any(c.isspace() for c in value):
        return ""
    try:
        url = urlsplit(value)
        host = (url.hostname or "").rstrip(".").lower()
        if (url.scheme != "https" or not host or url.username is not None
                or url.port not in (None, 443) or url.query or url.fragment or "." not in host):
            return ""
    except ValueError:
        return ""
    try:
        ipaddress.ip_address(host)
    except ValueError:
        if re.fullmatch(r"(?:[a-z0-9-]+\.)+[a-z][a-z0-9-]+", host) and not any(
            host == domain or host.endswith("." + domain)
            for domain in (*_PRIVATE_HOSTS, "localhost", "local", "internal", "lan", "test", "invalid")
        ):
            return value
    return ""


@lru_cache(maxsize=128)
def _portrait(encoded: str) -> str:
    # Never forward attachment URLs or original file bytes/metadata.
    try:
        payload = base64.b64decode(encoded, validate=True)
        with Image.open(io.BytesIO(payload)) as picture:
            if picture.format not in {"JPEG", "PNG", "WEBP"} or picture.width * picture.height > 4_000_000:
                return ""
            clean = ImageOps.exif_transpose(picture).convert("RGB")
            clean.thumbnail((384, 384))
            output = io.BytesIO()
            clean.save(output, format="JPEG", quality=85)
    except (ValueError, SyntaxError, OSError, Image.DecompressionBombError):
        return ""
    return "data:image/jpeg;base64," + base64.b64encode(output.getvalue()).decode("ascii")


def public_projection(tree: dict[str, list[dict[str, Any]]]) -> dict[str, list[dict[str, Any]]]:
    """Allow-list display fields; keep history, identities, blobs and source archives private."""
    people = []
    for row in tree["people"]:
        if _revoked(row):
            continue
        person = {key: _display(row.get(key)) for key in ("name", "gender", "birth", "death", "place",
                                                         "confidence", "notes", "questions")}
        raw_notes = str(row.get("notes") or "")
        photo_match = _INLINE.search(raw_notes)
        photo = _portrait(photo_match[1]) if photo_match and len(photo_match[1]) <= 10_000 else ""
        people.append({
            "id": row["id"], **person, "photo": photo,
            "photo_unavailable": not photo and bool(photo_match or "/_blob/" in raw_notes),
            "source_ids": row.get("source_ids", []),
        })

    allowed = {row["id"] for row in people}
    relations = [
        {**{key: row[key] for key in ("id", "from_id", "to_id", "kind")},
         **{key: _display(row.get(key)) for key in ("confidence", "notes", "questions")},
         "source_ids": row.get("source_ids", [])}
        for row in tree["relations"]
        if not _revoked(row) and row["from_id"] in allowed and row["to_id"] in allowed
    ]
    referenced = {ident for row in [*people, *relations] for ident in row["source_ids"]}
    sources = [
        {"id": row["id"], "title": _display(row.get("title")), "url": url}
        for row in tree["sources"]
        if row["id"] in referenced and (url := _source_url(row.get("url")))
    ]
    visible_sources = {row["id"] for row in sources}
    for row in [*people, *relations]:
        row["source_ids"] = [ident for ident in row["source_ids"] if ident in visible_sources]
    return {"people": people, "relations": relations, "sources": sources}
