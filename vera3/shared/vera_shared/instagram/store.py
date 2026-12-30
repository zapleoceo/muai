"""Encrypted session shared by the console and hub, serialized across processes."""

from __future__ import annotations

import fcntl
import json
import os
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from vera_shared.hub.secrets import seal, unseal

ROOT = Path("/data/instagram")


@contextmanager
def locked() -> Iterator[None]:
    with (ROOT / "lock").open("a") as handle:
        os.chmod(handle.name, 0o600)
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def load() -> dict:
    path = ROOT / "session"
    return json.loads(unseal(path.read_text())) if path.exists() else {"state": "new"}


def save(data: dict) -> None:
    encrypted = seal(json.dumps(data))
    fd, name = tempfile.mkstemp(dir=ROOT)
    try:
        with os.fdopen(fd, "w") as handle:
            handle.write(encrypted)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(name, ROOT / "session")
    finally:
        if os.path.exists(name):
            os.unlink(name)
