"""Compose the Dispatcher container with the shared inbox operations."""
from __future__ import annotations

import asyncio
from functools import partial

from server_dispatcher.runtime import InboxRuntime
from server_dispatcher.service import main


def build_runtime() -> InboxRuntime:
    from vera_shared.inbox.runtime_delivery import run_one
    from vera_shared.inbox.runtime_rapid.rapid import process_event

    return InboxRuntime(process_event, partial(run_one, server_dispatcher=True))


if __name__ == "__main__":
    asyncio.run(main(build_runtime))
