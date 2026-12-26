"""Opt-in Office broker workers. No second dispatcher or direct unassigned-task scan."""
from __future__ import annotations

import asyncio
import logging
import os
from urllib.parse import urlsplit

from sqlalchemy import text
from vera_shared import flags
from vera_shared.db.engine import get_engine, get_session
from vera_shared.office.dispatch.canary import executor_projects
from vera_shared.office.dispatch.mode import dispatch_mode
from vera_shared.office.executors import broker_config as config
from vera_shared.office.executors.broker_http import KEY_ENV, URL_ENV, HttpBrokerJobs
from vera_shared.office.executors.broker_runner import TICK_S, BrokerExecutors
from vera_shared.office.executors.broker_scale_settings import configured_settings
from vera_shared.office.intake_common import office_room
from vera_shared.office.ports.router import DEFAULT_TASK_TYPE
from vera_shared.office.registry.tiers import UNRANKED, tier_of
from vera_shared.office.routing import policy_repo
from vera_shared.office.routing.pg_policy import rule_of

log = logging.getLogger(__name__)
# PostgreSQL session lock. Dedicated connection must never return to the pool locked.
LOCK_ID = 0x42524F4B4552
RETRY_S = 30


def configured() -> bool:
    """No implicit use of generic credentials or the old dispatch mode."""
    if not os.getenv(config.ENV, "").strip():
        return False
    try:
        workers = config.configured_workers()
    except ValueError as exc:
        log.error("Office broker executors will not start: %s", exc)
        return False
    try:
        configured_settings()  # OFFICE_BROKER_AUTOSCALE и его числа, как и записи выше
    except ValueError as exc:
        log.error("Office broker executors will not start: %s", exc)
        return False
    try:
        projects = executor_projects()
        url = urlsplit(os.getenv(URL_ENV, ""))
        key = os.getenv(KEY_ENV, "").strip()
        return bool(
            workers and dispatch_mode() == "shadow" and office_room() == config.ACCESS_ROOM
            and projects and not projects.intersection({"personal", "family"})
            and flags.mode(config.ACCESS_ENV) == "attested"
            and all(tier_of(w.principal) != UNRANKED for w in workers)
            and len({(w.capability, w.account_id) for w in workers}) == len(workers)
            and key and key != os.getenv("BROKER_PROJECT_KEY", "").strip()
            and url.scheme == "https" and url.hostname and not url.username and not url.password
            and not url.query and not url.fragment
        )
    except (ValueError, NotImplementedError):
        return False


async def _authorized() -> bool:
    # Coarse readiness check only. The authoritative access decision stays in office_accept.
    async with get_session() as db:
        rules = await policy_repo.active_rules(db, DEFAULT_TASK_TYPE)
        if len(rules) != 1:
            return False
        rule = rule_of(DEFAULT_TASK_TYPE, rules[0].version, rules[0].candidates)
        allowed: set[str] = set()
        for project in executor_projects():
            grant = await policy_repo.current_grant(db, config.ACCESS_ROOM, project)
            allowed.update(policy_repo.principals_of(grant))
        return all(w.principal in allowed and tier_of(w.principal) in rule.tiers
                   for w in config.configured_workers())


async def _serve(conn) -> None:
    if not await conn.scalar(text("SELECT pg_try_advisory_lock(:key)"), {"key": LOCK_ID}):
        return
    await conn.commit()
    workers = config.configured_workers()
    if not await _authorized():
        return
    runner = BrokerExecutors(HttpBrokerJobs)
    try:
        while configured() and workers == config.configured_workers():
            # A disconnected backend loses the lock. Never continue on a new connection.
            if conn.invalidated:
                return
            await conn.execute(text("SELECT 1"))
            await conn.commit()
            await runner.tick()
            await asyncio.sleep(TICK_S)
    finally:
        await runner.stop()


async def run_forever() -> None:
    """Retry elected leadership on rolling deployments. Keep bot polling independent."""
    while configured():
        try:
            async with get_engine().connect() as conn:
                try:
                    await _serve(conn)
                finally:
                    # Close the physical connection even on a cancelled, half-acquired lock.
                    await conn.invalidate()
        except Exception as exc:  # noqa: BLE001 - isolate optional service without logging credentials
            log.warning("Office broker loop unavailable (%s)", type(exc).__name__)
        await asyncio.sleep(RETRY_S)
