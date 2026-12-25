"""Copy the owner's private triage context from the RUNNING old code into the database, before the release.

    ssh hetzner-root 'docker exec -i vera3-brain-triage-1 python -' < vera3/scripts/seed_triage_owner_context.py

Uses only modules the old image already has. One transaction: the record is written, read back and committed, or
nothing is written. A repeated run changes nothing. Values are never printed, not even in an error.
See docs/brain.md, the section on the private triage context.
"""
from __future__ import annotations

import asyncio
import contextlib
from importlib.util import find_spec

from brain_triage import prompts
from vera_shared.db.engine import close_engine, get_session
from vera_shared.db.models_console import ConsoleStudioItemRow

KEY = ("triage_owner", "context")
FAMILY_RULE = "family \u2014 "


class Refused(Exception):
    """The text is ours and holds no values, so it is safe to print."""


def running_values() -> dict[str, str]:
    if find_spec("brain_triage.owner_context"):
        raise Refused("this container already runs the new code, its prompt has no values to copy")
    _, _, tail = prompts._TRIAGE_RULES.partition(FAMILY_RULE)
    family, end, _ = tail.partition(";")
    if not (prompts._TRIAGE_CONTEXT.strip() and family.strip() and end):
        raise Refused("the running prompt has an unexpected shape")
    return {"context": prompts._TRIAGE_CONTEXT, "family": family}


async def seed(body: dict[str, str]) -> str:
    async with get_session() as s:
        row = await s.get(ConsoleStudioItemRow, KEY)
        if row is not None:
            if row.body == body:
                return "OK: already in the database, confirmed"
            raise Refused("the database holds a different record")
        s.add(ConsoleStudioItemRow(kind=KEY[0], id=KEY[1], body=body))
        await s.flush()
        s.expunge_all()
        saved = await s.get(ConsoleStudioItemRow, KEY)
        if saved is None or saved.body != body:
            raise Refused("the record read back differs")
    return "OK: written and confirmed"


async def main() -> int:
    try:
        print(await seed(running_values()))
        return 0
    except Refused as exc:
        print(f"NOTHING WRITTEN: {exc}")
    except Exception as exc:  # a database error quotes the parameters, that is the private values
        print(f"NOT CONFIRMED: {type(exc).__name__}. Run the same command again, it is safe")
    finally:
        with contextlib.suppress(Exception):  # the result is already known and printed
            await close_engine()
    return 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
