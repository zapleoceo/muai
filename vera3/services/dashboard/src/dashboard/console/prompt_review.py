"""Two-stage review. The analyst chooses references only from the current page."""
from __future__ import annotations

import asyncio

from vera_shared.inbox.project_rules import inbox_project_key
from vera_shared.llm.nightly_analyst import ask

FIELDS = ("id", "kind", "project", "agents", "feedback")
INDEX = ("key", "label", "kind")


def _allowed(prompt: dict, row: dict) -> bool:
    key = prompt["key"]
    if not prompt["text"].strip() or "nightly-analyst" in key.split(":"):
        return False
    return not key.startswith("project:") or key[8:] == inbox_project_key(row["project"])


def _fields(row: dict, keys: tuple[str, ...]) -> dict:
    return {k: row[k] for k in keys}


async def select(prompts: list[dict], batch: dict[str, dict]) -> dict[str, list[str]]:
    index = {p["key"]: p for p in prompts if any(_allowed(p, row) for row in batch.values())}
    if not index:
        return {}
    async with asyncio.timeout(600):
        result = await ask("select", {"prompts": [_fields(p, INDEX) for p in index.values()],
                                      "feedback": [_fields(r, FIELDS) for r in batch.values()]})
    targets: dict[str, list[str]] = {}
    for target in result["targets"]:
        key = target["key"]
        if key in index:
            targets.setdefault(key, []).extend(i for i in target["ids"] if i in batch and _allowed(index[key], batch[i]))
    return {key: list(dict.fromkeys(ids)) for key, ids in targets.items() if ids}


async def draft(prompt: dict | None, ids: list[str], rows: dict[str, dict],
                progress: dict) -> tuple[bool, dict | None]:
    """Advance one group of distinct remarks. Never submit partial proposals."""
    if not prompt:
        return False, None
    if progress.get("rev") != prompt["rev"]:
        progress.clear()
        progress.update(rev=prompt["rev"], seen=[], reasons=[])
    seen = set(progress["seen"])
    unique: dict[tuple, dict] = {}
    evidence = []
    more = False
    for i in ids:
        row = rows.get(i)
        if not row or not _allowed(prompt, row) or not row["evidence"].startswith("#"):
            continue
        evidence.append(row["evidence"])
        if i not in seen:
            signature = (row["feedback"], row["context"], row["kind"], row["project"], tuple(row["agents"]))
            if signature not in unique and len(unique) == 50:
                more = True
                continue
            unique.setdefault(signature, row)
            seen.add(i)
    if unique:
        current = {**_fields(prompt, INDEX), "text": progress.get("after", prompt["text"])}
        async with asyncio.timeout(600):
            result = await ask("propose", {"prompt": current,
                                           "feedback": [_fields(r, (*FIELDS, "context")) for r in unique.values()]})
        if result["text"].strip() and result["reason"].strip():
            progress["after"] = result["text"].strip()
            progress["reasons"].append(result["reason"].strip())
        progress["seen"] = sorted(seen)
        if more:
            return True, None
    after = progress.get("after")
    if not after or after == prompt["text"].strip() or not evidence:
        return False, None
    return False, {"key": prompt["key"], "rev": prompt["rev"], "after": after,
                   "reason": " ".join(dict.fromkeys(progress["reasons"]))[:400],
                   "evidence": list(dict.fromkeys(evidence)), "prompt": prompt}
