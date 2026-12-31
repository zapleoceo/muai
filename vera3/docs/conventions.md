# Conventions

## Repo instructions for coding agents

The top-level [AGENTS.md](../../AGENTS.md) is the short muai-specific entry point:
project layout, documentation, exact checks and production verification. [CLAUDE.md](../../CLAUDE.md)
contains only `@AGENTS.md`, so Claude, Codex and OpenCode do not need duplicate files.
General development rules live only in Пульт «Агенты → Разработка»; long muai details
stay in [VERA.md](../../VERA.md) and the profile documents in `vera3/docs/`.

## Python

- 3.12 baseline. `from __future__ import annotations` at the top of every file.
- Type hints on every function signature. `X | None`, `list[X]`, `dict[K, V]`.
- Async everywhere for I/O. `asyncio.Lock` for shared mutable state.
- One responsibility per file. Hard ceiling ~200 lines, soft ~150.
- Layer order: routes → services → repository → models. No business logic
  in routes; no SQL outside the repository layer.

## Comments

- No comments that explain *what* — let names do that.
- Comments only for *why*: workaround, constraint, invariant, surprising
  behavior. Reference the trigger ("after the 2026-06-01 incident…") so
  future-you knows when to revisit.
- One-line docstrings or none.

## Errors

- Specific exception types with actionable messages.
- `log.warning` for expected transient (rate limits, network blips).
- `log.error` / `log.exception` only for unexpected.
- Never silently swallow.
- Pause before a retry: `vera_shared.backoff.exp_backoff(attempt, base, *, cap,
  max_exponent, jitter)` — `base * 2^(attempt-1)` (attempts `<= 1` give `base`),
  exponent clipped by `max_exponent`, delay clipped by `cap`, then multiplied by
  `jitter` (a factor the caller draws itself, so units and distribution stay with
  the caller). Callers keep their own names: `dispatcher.backoff_s` (seconds,
  ±20% `random.uniform`, `int`), `events_deliver.backoff_delay` (cap 900 s, factor
  0.5..1), `pair_roles_store.backoff` (hours, exponent ≤ 12, cap 7 days),
  `voice_commands.retry_delay` (30 s, no cap). Proven bit-for-bit against the
  old formulas in `tests/unit/test_backoff.py`.
- Field-level output redaction: `vera_shared.redact_view.redact_fields` (see
  `security.md`), not a local loop over keys.

## Naming

- `snake_case` for functions, variables, modules.
- `PascalCase` for classes.
- Private (module-internal) prefixed `_`.
- Service verbs: `get_`, `create_`, `update_`, `delete_`, `fetch_`, `record_`.

## Coverage floors are per package

`vera3/scripts/check_coverage.py` runs after pytest in both workflows and
holds a floor for **each** package, plus a repo-wide one.

The old gate was a single `--cov-fail-under=70` measured over `vera_shared`
and `gateway` only — two packages of twelve, 38.8% of production code. Not
only did dashboard, triage, search, the bot and every ingestor have no floor
at all; a single average also hides zeroes *inside* what it does measure —
`vera_shared/tools` sat at 0% and rode along on well-tested neighbours.

When per-package floors were introduced the repo measured **70.8%**, not
the 88% the old gate reported. The current numbers live only in
`check_coverage.py` (`FLOORS`, `TOTAL_FLOOR`; on 25.12.2026 the repo-wide
floor is 92% and the lowest package floor is 79%) — this doc does not copy
them.

The floors are a ratchet: set from the actual numbers with a few points of
slack, so ordinary churn doesn't turn them red. Raising one is routine;
lowering one has to be its own line in a diff, with a reason.

Live telethon/Gmail plumbing that a unit test cannot reach is lifted by
extracting pure logic, not by mocking half the file.

## Tests: SQLite for logic, Postgres for SQL

Unit tests run on `sqlite+aiosqlite` — fast, no service, and it is a *real*
database, which is why the dedup path and the schema are exercised against
it rather than a mock.

What it cannot do is run this project's SQL. Production is Postgres and the
hot paths are raw `text()`: `to_tsvector('russian')`, `FOR UPDATE SKIP
LOCKED`, `COUNT(*) FILTER (WHERE …)`, `metadata->>`, `= ANY(:ids)`, `NOW()`.
On SQLite most of those are a syntax or missing-function error, so the
bodies of `brain_triage.claim._claim_batch`, `dashboard.stats._compute_stats`
and `brain_search.search` were never executed by any test — coverage showed
0% across their lines, and the "test" for the claim query compared
`inspect.getsource()` against a string.

So: **anything that writes raw SQL needs a test in `tests/integration/`**,
which runs against a live Postgres (`pgvector/pgvector:pg16`, the production
image) started as a service container in both workflows. Those tests skip
themselves unless `RUN_INTEGRATION_TESTS=1` and `TEST_DATABASE_URL` are set,
so a local `pytest tests/` still works with no Postgres — but CI sets both,
and CI is the binding gate.

They must call the **production function**, not a copy of its query. The old
integration test inlined its own `UPDATE … SKIP LOCKED` that had drifted
from the real one (no `content_text != ''`, `ORDER BY id` instead of
`occurred_at DESC`, hardcoded `LIMIT 10`, `RETURNING id` instead of eleven
columns) — it proved that Postgres implements SKIP LOCKED, not that this
codebase uses it correctly.

Local Postgres for the same run:

```bash
docker run --rm -p 5433:5432 -e POSTGRES_PASSWORD=test pgvector/pgvector:pg16
RUN_INTEGRATION_TESTS=1 \
TEST_DATABASE_URL=postgresql+asyncpg://postgres:test@localhost:5433/postgres \
  pytest tests/integration
```

## Tests

- Mirror layout: `tests/unit/test_<module>.py` for a `src/.../<module>.py`.
- Pytest-asyncio mode "auto".
- In-memory SQLite for unit tests via `conftest.py` fixture.
- Integration tests in `tests/integration/` — they boot real services.
- Coverage gate: per-package floors above (`check_coverage.py`).

## SQLAlchemy

- `async with get_session() as s:` — every time; never reuse sessions across calls.
- `session.execute(select(...))` — never legacy `session.query(...)`.
- Explicit commits via the `get_session` context manager.

## FastAPI

- Pydantic v2 for request/response models.
- Thin handlers: validate → call → return.
- Auth via `Depends(...)` — never reimplement in the body.

## Forbidden

- `from module import *`
- Mutable default arguments
- Bare `except:`
- Committing `.env`, `.session`, secrets in any form
- Comments in commit messages — write a real message
- TODO/FIXME with no owner or date

## Pre-push hook

`git config core.hooksPath vera3/scripts/hooks` enables it once per repository, see
[deploy-ops.md](deploy-ops.md#проверка-перед-отправкой-git-хук-pre-push).

Строгий ruff в CI закреплён на версии из `vera3/scripts/ci_install.sh`
(`RUFF`, сейчас 0.7.4). Локально проверяй той же версией: свежий ruff и
0.7.4 расходятся в правилах (03.10.2026 локально было чисто, а CI упал на
C416). Коммит без изменений файлов (`--allow-empty`) конвейер не запускает —
перезапуск деплоя делается коммитом с реальной правкой.

Перед пушем хук гоняет связанные тесты, полный набор — только CI: на ноутбуке он забивает процессор.

## Process

- One logical change per commit.
- Commit message starts with `feat:` / `fix:` / `refactor:` / `chore:` / `docs:` / `test:`.
- Push to `master` runs the single `deploy.yml` workflow (docs → quality →
  test → build → deploy); PRs run it without deploy. If the docs gate blocks
  you, update the right `vera3/docs/*.md` file. New MCP tools, environment
  variables and tables must also be named there
  (`vera3/scripts/ci_gate_docs.sh`, see [README](README.md#docs-gate)).

### Объём проверки по риску (0–3)

Риск задаёт, сколько шагов нужно сверх обязательного минимума. Минимум общий для
всех уровней и не снимается: CI (docs → quality → test), docs-гейт для правок в
`vera3/services/` и `vera3/shared/`, независимое ревью не-автором перед merge,
merge по точному head.

| Риск | Что это | Сверх минимума |
|---|---|---|
| 0 | текст, CSS, конфиг без логики | ничего: правка, ruff, PR |
| 1 | условие или лимит, известный баг | тест на изменённое условие и весь `tests/unit` модуля |
| 2 | endpoint, поле, миграция, новый инструмент комнаты | план в PR, тесты нового (PG — если трогает SQL), короткая дока; миграцию накатывает сама выкладка (`infra/deploy.sh` → `apply_pending_migrations.sh`), опасной нужна метка `destructive-ok` / `breaks-previous-ok` ([deploy-ops.md](deploy-ops.md#миграции-учёт-и-дрейф)) |
| 3 | общий код (`vera_shared`), секреты/доступы/деньги, несколько сервисов или репо | плюс тесты всех потребителей и полный прогон `tests/` в CI с проверкой лога |

- Ревью — не больше 2 кругов на одну правку; не сошлось — эскалация владельцу или
  координатору, а не третий круг.
- Тесты — по изменению; доку — по размеру изменения.
- Неизвестный баг: сначала воспроизвести, гипотеза без воспроизведения не правится.
- Рефактор: доказательство — прежние тесты проходят без изменений.

Проверка синхронизации имён при удалении символа проверяет ссылки на код в обратных кавычках.
Общее имя, которое осталось определено в другом модуле, не считается удалённым из проекта;
обычные слова в тексте не считаются ссылками на код. Это позволяет удалять старые проверки расхода.
