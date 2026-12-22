"""Explicit read-only projection of the current family register."""
from __future__ import annotations

import base64
import io
import re
from functools import lru_cache
from typing import Any
from urllib.parse import unquote, urlsplit

from PIL import Image, ImageOps

_REVOKED = "Отозвано владельцем"
_INLINE = re.compile(r"^Фото профиля: data:image/(?:jpeg|png|webp);base64,([A-Za-z0-9+/=]+)$", re.M)
_PRIVATE_BLOCK = re.compile(r"-----BEGIN [^-]+-----[\s\S]*?(?:-----END [^-]+-----|\Z)")
_PRIVATE_LINE = re.compile(
    r"(?:Фото профиля:|[a-z][a-z0-9+.-]{1,20}://|(?<!\w)(?:blob|data|mailto):|"
    r"/(?:_blob|console|events|api)/|(?:[a-z0-9-]+\.)+[a-z]{2,24}/|"
    r"[\w.+-]+@[\w.-]+\.[a-z]{2,24}|(?:password|passwd|token|secret|authorization|пароль)\s*[:=]|"
    r"Bearer\s|(?:sk-(?:proj-)?|gh[pousr]_|xox[baprs]-)[A-Za-z0-9_-]{16,})",
    re.I,
)
# These origins AND path families denote known public archives, not generic URL hosting.
_PUBLIC_ARCHIVES = {
    "uk.wikisource.org": re.compile(r"/wiki/Архів:[^?#]+"),
    "upload.wikimedia.org": re.compile(r"/wikipedia/commons/[a-f0-9]/[a-f0-9]{2}/[^/]+"),
    "archivzp.gov.ua": re.compile(r"/images/opisi/[^/]+\.pdf", re.I),
    "archives.kh.gov.ua": re.compile(r"/"),
    "1418museum.ru": re.compile(r"/heroes/[0-9]+/?"),
}



def _revoked(row: dict[str, Any]) -> bool:
    return str(row.get("confidence") or "").startswith(_REVOKED)


def _display(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    cleaned = _PRIVATE_BLOCK.sub("", value)
    return "\n".join(line for line in cleaned.splitlines() if not _PRIVATE_LINE.search(line)).strip()


def _source_url(value: Any) -> str:
    if not isinstance(value, str) or "\\" in value or any(c.isspace() for c in value):
        return ""
    try:
        url = urlsplit(value)
        host = (url.hostname or "").lower()
        pattern = _PUBLIC_ARCHIVES.get(host)
        if (url.scheme != "https" or pattern is None or url.username is not None
                or url.port not in (None, 443) or url.fragment):
            return ""
        path = unquote(url.path, errors="strict")
    except ValueError:
        return ""
    if any(ord(c) < 32 or c in "\\?#%" for c in path) or any(p in {".", ".."} for p in path.split("/")):
        return ""
    if not pattern.fullmatch(path):
        return ""
    if url.query and not (host == "archives.kh.gov.ua" and re.fullmatch(r"page_id=[0-9]+", url.query)):
        return ""
    return value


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


def _portraits(notes: str) -> list[str]:
    images = []
    input_left, output_left = 16_000, 160_000
    for match in _INLINE.finditer(notes):
        encoded = match[1]
        if len(encoded) > min(10_000, input_left):
            continue
        input_left -= len(encoded)
        image = _portrait(encoded)
        if image and len(image) <= output_left and image not in images:
            images.append(image)
            output_left -= len(image)
            if len(images) == 4:
                break
    return images


def public_projection(tree: dict[str, list[dict[str, Any]]]) -> dict[str, list[dict[str, Any]]]:
    """Allow-list display fields; keep history, identities, blobs and source archives private."""
    people = []
    for row in tree["people"]:
        if _revoked(row):
            continue
        person = {key: _display(row.get(key)) for key in ("name", "gender", "birth", "death", "place",
                                                         "confidence", "notes")}
        raw_notes = str(row.get("notes") or "")
        photos = _portraits(raw_notes)
        has_portrait_reference = "Фото профиля:" in raw_notes or "/_blob/" in raw_notes
        people.append({
            "id": row["id"], **person, "photos": photos,
            "photo_unavailable": not photos and has_portrait_reference,
            "source_ids": row.get("source_ids", []),
        })

    allowed = {row["id"] for row in people}
    relations = [
        {**{key: row[key] for key in ("id", "from_id", "to_id", "kind")},
         **{key: _display(row.get(key)) for key in ("confidence", "notes")},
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
