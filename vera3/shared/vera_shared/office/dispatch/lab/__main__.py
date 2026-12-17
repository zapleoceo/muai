"""Run a fixture worker against an already provisioned, isolated Room database."""

import asyncio
import os

from vera_shared.db.engine import close_engine, init_engine

from .service import serve


async def main() -> None:
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        raise SystemExit("Set TEST_DATABASE_URL for an isolated local test database")
    await init_engine(url)
    try:
        await serve()
    finally:
        await close_engine()


if __name__ == "__main__":
    asyncio.run(main())
