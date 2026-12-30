"""Ссылки задачи (refs): только указатели, содержимое по ним не читается."""
from __future__ import annotations

from typing import Any

from vera_shared.text_limits import MAX_TEXT_CHARS

#: voice_event / voice_command / source — срочная просьба голосом
#: (`vera_shared.voice_help`): событие, строка очереди и место в записи.
REF_KINDS = ("jira", "url", "event", "chunk", "voice_event", "voice_command", "source")
MAX_REFS = 20
MAX_REF_LEN = 500
MAX_EXCERPT_LEN = MAX_TEXT_CHARS
REFS_FORMAT = (f"[{{kind: {'|'.join(REF_KINDS)}, ref: 1..{MAX_REF_LEN} chars, "
               f"excerpt?: <={MAX_EXCERPT_LEN} chars}}], at most {MAX_REFS} items, no other keys")


class InvalidRefs(ValueError):
    """Refs break the contract. The text goes to the client and never repeats the input."""


def _refused(where: str, rule: str) -> InvalidRefs:
    return InvalidRefs(f"{where}: {rule}. Allowed refs: {REFS_FORMAT}")


def validate_refs(refs: list[dict[str, Any]]) -> list[dict[str, str]]:
    if not isinstance(refs, list) or len(refs) > MAX_REFS:
        raise _refused("refs", f"refs must be a list of at most {MAX_REFS} items")
    clean: list[dict[str, str]] = []
    for index, item in enumerate(refs):
        at = f"refs[{index}]"
        if not isinstance(item, dict) or set(item) - {"kind", "ref", "excerpt"}:
            raise _refused(at, "ref must be an object with kind, ref, excerpt only")
        kind, ref, excerpt = item.get("kind"), item.get("ref"), item.get("excerpt", "")
        if kind not in REF_KINDS:
            raise _refused(f"{at}.kind", f"ref kind must be one of {', '.join(REF_KINDS)}")
        if not isinstance(ref, str) or not 1 <= len(ref) <= MAX_REF_LEN:
            raise _refused(f"{at}.ref", f"ref must be a string of 1..{MAX_REF_LEN} chars")
        if not isinstance(excerpt, str) or len(excerpt) > MAX_EXCERPT_LEN:
            raise _refused(f"{at}.excerpt", f"excerpt must be a string of at most {MAX_EXCERPT_LEN} chars")
        clean.append({"kind": kind, "ref": ref, "excerpt": excerpt})
    return clean
