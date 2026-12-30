"""Renew Threads access under the existing owner and pause protocol of Pult loops."""
from __future__ import annotations

import logging

import httpx
from cryptography.fernet import InvalidToken
from vera_shared.hub.secrets import HubKeyMissing
from vera_shared.threads.api import ThreadsAPI, ThreadsError
from vera_shared.threads.service import refresh

from dashboard.loops import pause

log = logging.getLogger(__name__)


async def loop() -> None:
    while True:
        try:
            async with httpx.AsyncClient(trust_env=False) as http:
                await refresh(ThreadsAPI(http))
        except (ThreadsError, HubKeyMissing, InvalidToken) as exc:
            log.warning("Threads refresh: %s", type(exc).__name__)
        await pause(3600)
