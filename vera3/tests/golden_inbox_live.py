"""Golden inbox with the real models of the Broker. PAID CALLS: run by hand only, see docs/golden-inbox.md.

    BROKER_URL=… BROKER_PROJECT_KEY=… python tests/golden_inbox_live.py [case-id …]

The database is a temporary SQLite file. Production data is neither read nor written."""
from __future__ import annotations

import asyncio
import os
import sys
import tempfile
from dataclasses import replace
from pathlib import Path

_VERA3 = Path(__file__).resolve().parents[1]
for _src in (_VERA3 / "shared", *sorted(_VERA3.glob("services/*/src"))):
    if str(_src) not in sys.path:
        sys.path.insert(0, str(_src))
if __name__ == "__main__":
    # Read at import. Assigned, not defaulted: a production value from the shell must not be used.
    os.environ.update(DATABASE_URL="sqlite+aiosqlite:///:memory:", TOKEN_SECRET="0" * 44, INTERNAL_SECRET="golden",
                      SEARCH_URL="http://unused.invalid", TELEGRAM_BOT_TOKEN="1:golden", OFFICE_ROOM="golden",
                      INBOX_TRIAGE="one", INBOX_STORE="kv", DISPATCHER_MODE="live", GMAIL_MARK_READ="off")

import httpx  # noqa: E402
from golden_inbox_cases import OUTCOMES, Case, load_cases  # noqa: E402
from golden_inbox_kit import Seen, Thread, prepare_inbox, run_case  # noqa: E402
from server_dispatcher.queue_client import broker_http  # noqa: E402
from server_dispatcher.service import build_ports  # noqa: E402
from vera_shared.db import engine as database  # noqa: E402

Result = tuple[Case, Seen]


def choose(ids: list[str]) -> list[Case]:
    cases = {case.id: case for case in load_cases()}
    if unknown := [ident for ident in ids if ident not in cases]:
        raise SystemExit(f"Нет таких случаев: {', '.join(unknown)}")
    return [cases[ident] for ident in ids] or [case for case in cases.values() if not case.ci_only]


def _mark(case: Case, seen: Seen) -> str:
    if seen.outcome in case.expect:
        return "верно"
    return "НЕДОПУСТИМО" if seen.outcome in case.never else "неверно"


def report(results: list[Result]) -> str:
    """The table and the totals. The texts of the inputs are not printed."""
    lines = ["| Случай | Ожидали | Получили | Итог | Вызовов |", "|---|---|---|---|---|"]
    lines += [f"| {case.id} | {', '.join(case.expect)} | {seen.outcome} | {_mark(case, seen)} | {seen.calls} |"
              for case, seen in results]
    marks = [_mark(case, seen) for case, seen in results]
    calls = sum(seen.calls for _, seen in results)
    right = marks.count("верно")
    lines += ["", f"Всего {len(results)}: верно {right}, неверно {len(results) - right} "
                  f"(из них недопустимо {marks.count('НЕДОПУСТИМО')})",
              f"Модель: вызовов {calls}, на входящее {calls / max(1, len(results)):.2f}, "
              f"без ответа {sum(seen.failed_calls for _, seen in results)}", ""]
    lines += [f"{name}: {label}" for name, label in OUTCOMES.items()]
    return "\n".join(lines)


async def measure(cases: list[Case], folder: str) -> list[Result]:
    engine = await database.init_engine(f"sqlite+aiosqlite:///{Path(folder, 'golden.db').as_posix()}")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(database.Base.metadata.create_all)
        await prepare_inbox()
        async with httpx.AsyncClient() as unused, broker_http(os.environ["BROKER_PROJECT_KEY"]) as broker:
            ports = build_ports(unused, broker)
            return [(case, await run_case(case, n, replace(ports, context=Thread(case))))
                    for n, case in enumerate(cases, 1)]
    finally:
        await database.close_engine()


def main() -> None:
    if missing := [name for name in ("BROKER_URL", "BROKER_PROJECT_KEY") if not os.environ.get(name)]:
        raise SystemExit(f"Не заданы: {', '.join(missing)}")
    cases = choose(sys.argv[1:])
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        print(report(asyncio.run(measure(cases, folder))))


if __name__ == "__main__":
    main()
