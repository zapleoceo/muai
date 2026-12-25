"""Refresh four audited Vera overrides after deploying the matching templates.

Run in the new Vera environment. Dry-run unless --apply is supplied. The old
prefixes are identified by code-template fingerprints from 2febd7d1. No
owner instructions, project data, credentials or full prompts are logged.
"""
from __future__ import annotations

import argparse
import asyncio
from hashlib import sha256

from sqlalchemy import select, text
from vera_shared.db.engine import close_engine, get_session
from vera_shared.llm import agent_registry as registry

# Characters and SHA-256 of the previous source templates, not the private suffixes.
BASE = {
    "dispatcher": (191, "8b40e150c7d830f869bbf78ef80b78028c69721717799f4606357c8c2a683b33"),
    "legacy-dispatcher": (1874, "964a320558fd8787714e9d4147a23d23e349ffd13bf3713b541504613343da68"),
    "triage": (70, "974c472e1e37dfb00b41911f0c252a275ae758817007ae09d886efcd782e182a"),
    "triage-batch": (178, "6b5065fe3ad275e8690f16758897dec0c0acb131b042ead3786be1ab84b8d1c6"),
}


def _replacement(key: str, body: dict) -> str | None:
    length, prefix = BASE[key]
    target = registry.TEMPLATES[key]
    if sha256(target.encode()).hexdigest() == prefix:
        raise RuntimeError(f"{key}: deploy the revised templates first")
    if (set(body) - {"base"} != {"prompt", "version"} or type(body["version"]) is not int
            or not isinstance(body["prompt"], str)):
        raise RuntimeError(f"{key}: unexpected document")
    old = body["prompt"]
    if body["version"] == 2 and old.startswith(target + "\n"):
        return None
    if (body["version"] != 1 or sha256(old[:length].encode()).hexdigest() != prefix
            or not old[length:].startswith("\n") or not old[length:].strip()):
        raise RuntimeError(f"{key}: version or prefix changed, review required")
    revised = target + old[length:]
    if (len(revised) > 20000 or "\0" in revised or (key in registry.DYNAMIC
            and registry._fields(revised) != registry._fields(target))):
        raise RuntimeError(f"{key}: incompatible prompt")
    return revised


async def refresh(*, apply: bool = False) -> dict[str, str]:
    doc = registry.Document
    async with get_session() as db:
        if not apply and db.get_bind().dialect.name == "postgresql":
            await db.execute(text("SET TRANSACTION READ ONLY"))
        rows = await db.execute(select(doc.id, doc.body).where(doc.kind == registry.KIND, doc.id.in_(BASE)))
        originals = dict(rows.all())
        if originals.keys() != BASE.keys():
            raise RuntimeError("Missing override, review required")
        changes = {key: _replacement(key, originals[key]) for key in BASE}
        result = {}
        for key, prompt in changes.items():
            result[key] = "current v2"
            if prompt is not None:
                result[key] = "would update v1 -> v2"
                if apply:
                    await registry.save_prompt(key, prompt, expected_version=1, session=db, from_current=True)
                    result[key] = "updated v1 -> v2"
        return result


async def _main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    try:
        for agent, state in (await refresh(apply=parser.parse_args().apply)).items():
            print(agent, state)
    except Exception as exc:
        raise SystemExit(f"Refresh aborted ({type(exc).__name__}). Check deployment and versions.") from None
    finally:
        await close_engine()


if __name__ == "__main__":
    asyncio.run(_main())
