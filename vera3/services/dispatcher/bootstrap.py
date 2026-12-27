"""Compose the Dispatcher container with the existing inbox operations."""
from __future__ import annotations

import asyncio
from functools import partial

from server_dispatcher.runtime import InboxRuntime
from server_dispatcher.service import main
from vera_shared.inbox.limits import DELIVERY


def build_runtime() -> InboxRuntime:
    from dashboard.console.inbox import rapid, server

    return InboxRuntime(rapid.process_event, partial(server.run_one, DELIVERY, server_dispatcher=True))


if __name__ == "__main__":
    asyncio.run(main(build_runtime))
