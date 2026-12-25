"""Every command of docs/office-lease-identity.md from the copy to the clean-up, as written there, on Postgres."""
from __future__ import annotations

import asyncio
import os
import re
import shutil
import textwrap
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import select, text, update
from sqlalchemy.engine import make_url
from test_registration_recovery_pg import TEST_DB_URL, _dev, pg_db  # noqa: F401

pytestmark = [
    pytest.mark.skipif(not os.environ.get("RUN_INTEGRATION_TESTS"),
                       reason="Set RUN_INTEGRATION_TESTS=1 + provide TEST_DATABASE_URL"),
    pytest.mark.skipif(shutil.which("docker") is None and not os.environ.get("CI"),
                       reason="needs Postgres in a container, CI has it"),
    pytest.mark.asyncio,
]
DOC = Path(__file__).resolve().parents[2] / "docs" / "office-lease-identity.md"
# Same command in the container of the test base: the programs are of the server's version there, as on the server.
DOCKER = """#!/bin/bash
[ "$1" = compose ] && exit 0
shift; args=(exec); before=""
[ "$1" = -i ] && { args+=(-i); shift; }
shift; args+=("$CONTAINER")
for one in "$@"; do
  if [ "$before" = -d ] && [ "$one" = vera ]; then one="$REAL_DB"; fi
  args+=("$one"); before="$one"
done
exec "$REAL_DOCKER" "${args[@]}"
"""


def _commands() -> tuple[str, list[str]]:
    """The copy, then the steps of the recovery."""
    section = DOC.read_text(encoding="utf-8").split("**Копия и включение.**")[1].split("- **principal**")[0]
    blocks = [textwrap.dedent(found) for found in re.findall(r"^ *```bash\n(.*?)^ *```$", section, re.S | re.M)]
    assert "createdb" not in blocks[0] and len(blocks) == 6
    return blocks[0], blocks[1:]


async def _run(tmp_path: Path, *blocks: str) -> None:
    url, docker = make_url(TEST_DB_URL), shutil.which("docker")
    assert docker
    found = await asyncio.create_subprocess_exec(docker, "ps", "-q", "--filter", f"publish={url.port or 5432}",
                                                 stdout=asyncio.subprocess.PIPE)
    container = (await found.communicate())[0].decode().split()
    assert len(container) == 1, container
    binary = tmp_path / "bin" / "docker"
    binary.parent.mkdir(exist_ok=True)
    binary.write_bytes(DOCKER.encode())
    binary.chmod(0o755)
    env = {**os.environ, "PATH": f"{binary.parent}{os.pathsep}{os.environ['PATH']}", "REAL_DB": url.database or "",
           "REAL_DOCKER": docker, "CONTAINER": container[0]}
    script = "set -eo pipefail\n" + "\n".join(blocks).replace("/var/backups/vera-adhoc", tmp_path.as_posix())
    proc = await asyncio.create_subprocess_exec("bash", "-c", script, env=env, stdout=asyncio.subprocess.PIPE,
                                                stderr=asyncio.subprocess.STDOUT)
    out, _ = await asyncio.wait_for(proc.communicate(), timeout=120)
    assert proc.returncode == 0, out.decode()


async def _rows(pg_db):  # noqa: F811
    from vera_shared.db.models_room import RoomTaskRow
    from vera_shared.room.session_forget import TRACES
    found = {}
    async with pg_db() as db:
        for model, key in (*TRACES, (RoomTaskRow, RoomTaskRow.task_id)):
            for row in await db.scalars(select(model)):
                values = {column.name: getattr(row, column.name) for column in model.__table__.columns}
                found.setdefault(model.__tablename__, {}).setdefault(values[key.name], []).append(values)
    return found


async def _fill(pg_db, issued, task):  # noqa: F811
    from vera_shared.db.models_office_access import (
        OfficeAccessProbeRow,
        OfficeAccessResultRow,
    )
    from vera_shared.db.models_office_offers import OfficeOfferRow
    from vera_shared.db.models_office_registry import (
        OfficeExecutorEventRow,
        OfficeExecutorReportRow,
        OfficeExecutorRow,
        OfficeProbeRow,
    )
    from vera_shared.db.models_room import RoomTaskRow
    from vera_shared.db.models_room_lease import RoomLeaseInstanceRow
    from vera_shared.room import tasks
    from vera_shared.timeutil import utc_naive_now
    ident, now = issued["instance_id"], utc_naive_now()
    await tasks.claim(room="main", task_id=task, agent="codex", title="Работа", lease_seconds=600, session=task,
                      instance=issued["instance"])
    binding = {"room": "main", "project_key": "muai", "workspace_id": "w", "repo": "r", "principal": "codex",
               "instance_id": ident, "machine": "m", "epoch": 1, "grant_version": 1, "nonce_sha256": ident}
    binding = {name: value for name, value in binding.items() if name in OfficeAccessProbeRow.__table__.columns}
    async with pg_db() as db:
        await db.execute(update(RoomTaskRow).where(RoomTaskRow.task_id == task).values(
            lease_until=now - timedelta(days=3)))
        db.add(OfficeExecutorRow(executor_id=ident, principal="codex", epoch=1, runtime="r", machine="m",
                                 status="offline"))
        await db.flush()
        db.add_all([
            OfficeExecutorEventRow(executor_id=ident, kind="hello", data={"note": "Строка 'с кавычкой'\nи переносом"}),
            OfficeExecutorReportRow(executor_id=ident, body={"модель": "x"}),
            OfficeProbeRow(probe_id=f"p-{task}", executor_id=ident, epoch=1, challenge_sha256="0", expires_at=now),
            OfficeOfferRow(offer_id=f"o-{task}", room="main", task_id=task, executor_id=ident, round=1, offer_epoch=1,
                           state="expired", expires_at=now),
            OfficeAccessProbeRow(**binding, issued_at=now, expires_at=now),
            OfficeAccessResultRow(**binding, verified_at=now, expires_at=now)])
        for model in (OfficeExecutorRow, RoomLeaseInstanceRow):
            await db.execute(update(model).values(last_seen_at=now - timedelta(days=3)))
        await db.commit()


async def test_the_documented_copy_brings_back_what_was_removed(pg_db, tmp_path, monkeypatch):  # noqa: F811
    from vera_shared.db.models_office_registry import (
        OfficeExecutorEventRow,
        OfficeExecutorRow,
    )
    from vera_shared.room.session_forget import TRACES, count_silent, forget_step
    copy, recovery = _commands()
    dev, back = await _dev(session="Dev"), await _dev(session="Back")
    await _fill(pg_db, dev, "Dev")
    await _fill(pg_db, back, "Back")
    before, tables = await _rows(pg_db), [model.__tablename__ for model, _ in TRACES]
    assert all(set(before[name]) == {dev["instance_id"], back["instance_id"]} for name in tables)
    try:
        await _run(tmp_path, copy)
        counted = await count_silent()
        assert [counted[name] for name in tables] == [2] * len(tables) and counted["kept"] == 0
        monkeypatch.setenv("OFFICE_FORGET_SESSIONS", "on")
        assert await forget_step() == {"sessions": 2, "cards": 2}
        assert set(await _rows(pg_db)) == {"room_tasks"}

        again = await _dev(session="Back")  # It came back on its own before the recovery.
        async with pg_db() as db:
            db.add(OfficeExecutorRow(executor_id=again["instance_id"], principal="codex", epoch=1, runtime="r",
                                     machine="m", status="offline"))
            await db.flush()
            db.add(OfficeExecutorEventRow(executor_id=again["instance_id"], kind="hello"))
            await db.commit()
        now = await _rows(pg_db)

        monkeypatch.setenv("OFFICE_FORGET_SESSIONS", "off")
        copied = f"D={next(tmp_path.glob('*.dump')).as_posix()}"
        await _run(tmp_path, copied, *recovery)
        after = await _rows(pg_db)
        for name in tables:
            expected = {dev["instance_id"]: before[name][dev["instance_id"]], **now.get(name, {})}
            assert after[name] == expected, name
        assert after["room_tasks"] == now["room_tasks"]
        assert await forget_step() == {} and await _rows(pg_db) == after
        async with pg_db() as db:  # The counter was not turned back: a new event gets a free number.
            db.add(OfficeExecutorEventRow(executor_id=dev["instance_id"], kind="hello"))
            await db.commit()
            assert not await db.scalar(text("SELECT count(*) FROM pg_database WHERE datname = 'vera_restore'"))
    finally:
        await _run(tmp_path, "docker exec vera3-postgres dropdb -U vera --if-exists vera_restore")
