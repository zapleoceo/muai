# Python rules
Общие правила кода — в CLAUDE.md, здесь только то, чего там нет.

- Shared mutable state: `asyncio.Lock`. Never `asyncio.sleep` in a polling loop.
- `list[X]` / `dict[K, V]`, not `List` / `Dict`. Docstrings one line or none.
- Specific exceptions with clear messages. `WARNING` for expected transient failures, `ERROR`/`EXCEPTION` for unexpected.
- `session.execute(select(...))`, not `session.query(...)`.
- Routes: validate input → call service → return `dict` or Pydantic model, never ORM objects.
- Private names start with `_`; services use verb names. No `import *`, no mutable default arguments.
