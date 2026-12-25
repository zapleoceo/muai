"""vera-restore-drill.sh с настоящими Docker и Postgres: копия, обрыв копии, уборка за собой."""
from __future__ import annotations

import os
import shutil
import subprocess
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy.engine import make_url

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "vera-restore-drill.sh"
URL = make_url(os.environ.get("TEST_DATABASE_URL", "postgresql+asyncpg://vera@localhost:5432/vera_test"))

pytestmark = [
    pytest.mark.skipif(not os.environ.get("RUN_INTEGRATION_TESTS"),
                       reason="Set RUN_INTEGRATION_TESTS=1 + provide TEST_DATABASE_URL"),
    pytest.mark.skipif(shutil.which("docker") is None and not os.environ.get("CI"),
                       reason="needs Postgres in a container, CI has it"),
]
SOURCE = """
CREATE EXTENSION vector;
CREATE TABLE events (id bigint PRIMARY KEY, body text);
CREATE TABLE event_embeddings (event_id bigint REFERENCES events (id), embedding vector(3));
CREATE INDEX ON event_embeddings USING hnsw (embedding vector_l2_ops);
INSERT INTO events SELECT i, md5(random()::text) FROM generate_series(1, 20000) i;
INSERT INTO event_embeddings SELECT id, '[1,2,3]' FROM events LIMIT 10;
"""


def _docker(*args: str) -> bytes:
    return subprocess.run(["docker", *args], check=True, capture_output=True, timeout=90).stdout


@pytest.fixture
def source(tmp_path: Path) -> Iterator[dict[str, str]]:
    (container,) = _docker("ps", "-q", "--filter", f"publish={URL.port or 5432}").decode().split()
    user, db = URL.username or "vera", f"drill_{uuid.uuid4().hex[:12]}"
    _docker("exec", container, "createdb", "-U", user, db)
    try:
        _docker("exec", container, "psql", "-U", user, "-d", db, "-v", "ON_ERROR_STOP=1", "-qc", SOURCE)
        (tmp_path / "vera.dump").write_bytes(_docker(
            "exec", container, "pg_dump", "-U", user, "-d", db, "-Fc",
            "--exclude-table-data=event_embeddings"))
        yield {**os.environ, "DRILL_LIVE_CONTAINER": container, "DRILL_USER": user,
               "DRILL_LIVE_DB": db, "DRILL_TABLES": "events", "DRILL_MEMORY_RESERVE_MB": "256",
               "DRILL_DISK_RESERVE_MB": "512", "DRILL_LOCK": str(tmp_path / "lock")}
    finally:
        _docker("exec", container, "dropdb", "-U", user, "--force", db)


def _drill(dump: Path, env: dict[str, str]) -> subprocess.CompletedProcess:
    return subprocess.run(["bash", str(SCRIPT), "--dump", str(dump), "--no-report"], env=env,
                          capture_output=True, text=True, encoding="utf-8", timeout=240)


def test_real_copy_is_restored_and_nothing_is_left(source: dict[str, str], tmp_path: Path) -> None:
    volumes = set(_docker("volume", "ls", "-q").split())
    r = _drill(tmp_path / "vera.dump", source)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "events 20000/20000; event_embeddings 0 (не сверяется)" in r.stdout

    whole = (tmp_path / "vera.dump").read_bytes()
    (tmp_path / "half.dump").write_bytes(whole[:len(whole) // 2])
    r = _drill(tmp_path / "half.dump", source)
    assert r.returncode == 1 and "вид archive" in r.stdout, r.stdout + r.stderr

    assert _docker("ps", "-aq", "--filter", "label=vera.restore-drill=1") == b""
    assert set(_docker("volume", "ls", "-q").split()) <= volumes
