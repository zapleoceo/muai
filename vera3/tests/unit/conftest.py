"""Test-time env defaults for modules that read env at import.

Lives in unit/conftest.py so it runs BEFORE any test-module import,
keeping the test files themselves clean of stdlib/os env mutation
between import statements (which ruff I001 flags as broken ordering).

Здесь же в `sys.path` добавляются все `services/*/src` и `shared` — чтобы тесты
не зависели от того, какой `PYTHONPATH` собрал очередной шаг CI. Список путей
жил в трёх копиях в двух воркфлоу и разъехался: у шага diff-cover не было
`brain-triage`, и новый тест на импорте `brain_triage.project_override` валил
сборку тестов. Job quality краснел, деплой блокировался для ЧЕТЫРЁХ коммитов,
и никто не узнал — уведомление о падении живёт внутри job deploy, а тот при
красном гейте не запускается вовсе. Теперь список выводится из структуры
репозитория, поэтому новый сервис подхватывается сам.
"""
import os
import sys
from functools import cache
from importlib import import_module
from pathlib import Path

_VERA3 = Path(__file__).resolve().parents[2]
for _src in [_VERA3 / "shared", *sorted(_VERA3.glob("services/*/src"))]:
    if _src.is_dir() and str(_src) not in sys.path:
        sys.path.insert(0, str(_src))

os.environ.setdefault("INTERNAL_SECRET", "test-internal-secret")
os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///:memory:")
os.environ.setdefault("TOKEN_SECRET", "0" * 44)
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "1:test")
os.environ.setdefault("OWNER_TELEGRAM_ID", "169510539")
# фоновая доставка MCP Events в тестах выключена: они вызывают deliver_due сами
os.environ.setdefault("MCP_EVENTS_DELIVERY", "0")

import pytest  # noqa: E402
import pytest_asyncio  # noqa: E402


@pytest.fixture(autouse=True)
def _fresh_personal_keepers():
    """Копия списка «кто ведёт личное» живёт на процесс: чужой тест не должен давать прав."""
    from vera_shared.office import personal_keepers
    from vera_shared.room import personal

    personal.add_sessions(())
    personal_keepers._read_at = float("-inf")


@pytest.fixture(autouse=True)
def _fresh_vector_capability():
    """Кэш «есть ли таблица кусков / её индекс» живёт на процесс. В CI
    интеграционные тесты идут раньше юнит-тестов в том же процессе и оставляют
    в нём «таблица есть» (13.09.2026). Сбрасываем до и после каждого
    теста, а не только в фикстуре sqlite_db: многие тесты базу не берут."""
    from vera_shared.db.chunk_vectors import forget_chunk_capability
    from vera_shared.media_backlog import forget as forget_media_backlog
    forget_chunk_capability()
    forget_media_backlog()
    yield
    forget_media_backlog()
    forget_chunk_capability()


_EMPTY_DATABASES: dict[frozenset[str], bytes] = {}


@pytest_asyncio.fixture
async def sqlite_db(tmp_path):
    """Файловая SQLite со всеми таблицами Base + чистый глобальный engine.

    Забирает на себя гигиену engine-глобалов: engine, оставленный ЧУЖИМ
    тестом, disposed на текущем loop'е (иначе его aiosqlite-тред умирает на
    закрытом loop'е позже — flaky «Event loop is closed» в случайном тесте).
    Yields get_session."""
    import vera_shared.db.engine as engine_mod
    from vera_shared.db import (  # noqa: F401
        models,
        models_department,
        models_duet_pending,
        models_fx,
        models_graph,
        models_inbox,
        models_links,
        models_mcp,
        models_pair_roles,
        models_react,
        models_room,
        models_sources,
        models_voice,
    )
    from vera_shared.db.chunk_vectors import forget_chunk_capability
    from vera_shared.db.engine import Base, get_session, init_engine
    from vera_shared.llm.circuit import forget_cooldowns

    # Кэши, которые живут в процессе и переживают базу теста. Оба уже
    # ловились на протечке: чужой открытый circuit блокировал вызов, которого
    # тест не ждал, а «колонка vector есть» из pg-теста уводила SQLite-тест в
    # ветку, которой на SQLite нет вовсе. Новая база — новое состояние.
    forget_cooldowns()
    forget_chunk_capability()

    if engine_mod._engine is not None:
        import contextlib
        with contextlib.suppress(Exception):
            await engine_mod._engine.dispose()
    engine_mod._engine = None
    engine_mod.AsyncSessionLocal = None

    database = tmp_path / "test.db"
    # Создание всех таблиц стоило 1,5 с на тест, копия готового файла — миллисекунды. Ключ по таблицам:
    # модуль с новой моделью, загруженный позже, получит свою заготовку.
    tables = frozenset(Base.metadata.tables)
    ready = _EMPTY_DATABASES.get(tables)
    if ready is not None:
        database.write_bytes(ready)
    engine = await init_engine(f"sqlite+aiosqlite:///{database}")
    if ready is None:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        _EMPTY_DATABASES[tables] = database.read_bytes()
    yield get_session
    await engine.dispose()
    engine_mod._engine = None
    engine_mod.AsyncSessionLocal = None


@pytest.fixture(autouse=True)
def _fresh_broker_outage():
    """Брейкер сбоя брокера — состояние процесса: без сброса три отказа в
    одном тесте закрывали бы вызовы в следующих. Кэш записей агентов — тоже:
    запись из базы прошлого теста не должна уходить в задание следующего."""
    from vera_shared.llm.agent_registry import forget_agents
    from vera_shared.llm.outage import reset_outage
    reset_outage()
    forget_agents()
    yield
    forget_agents()
    reset_outage()


@pytest.fixture(autouse=True)
def _fresh_closed_sessions(monkeypatch):
    """Память закрытых входов живёт на процесс: «Выйти везде» одного теста закрыло бы входы следующих.
    У теста без базы закрытых входов нет."""
    import vera_shared.db.engine as engine_mod
    from dashboard import closed_sessions, closed_sessions_repo
    find = closed_sessions_repo.find

    async def found(key, console_sid=""):
        return (False, None) if engine_mod._engine is None else await find(key, console_sid)

    monkeypatch.setattr(closed_sessions_repo, "find", found)
    closed_sessions.forget()
    yield
    closed_sessions.forget()


@pytest_asyncio.fixture
async def ro_env(sqlite_db, monkeypatch):
    """`MCP_RO_DATABASE_URL` на той же SQLite, что у теста: sql_query ходит
    отдельным движком, а проверка роли на SQLite пропускается (роли там нет)."""
    import vera_shared.db.engine as engine_mod
    from vera_mcp.ro_engine import forget_ro_engine

    url = engine_mod._engine.url.render_as_string(hide_password=False)
    monkeypatch.setenv("MCP_RO_DATABASE_URL", url)
    await forget_ro_engine()
    yield
    await forget_ro_engine()


@pytest.fixture(autouse=True)
def _own_assignments():
    """Поручения Пульта живут в памяти процесса: незаписанные строки и задачи закрытого
    цикла чужого теста попадали бы в список следующего."""
    yield
    if module := sys.modules.get("dashboard.console.assignments"):
        module._live.clear()
        module._tasks.clear()


#: Reads of the Pult that keep their answer for a few seconds.
_KEPT_READS = (("dashboard.tasks_service", "_board"), ("dashboard.console.overview", "_snapshot"),
               ("dashboard.console.attention_summary", "_summary"), ("dashboard.console.queue_changes", "_changes"))


@cache
def _kept_reads() -> list:
    """Empty where the Pult is not installed: no test there reads it."""
    try:
        return [getattr(import_module(module), name) for module, name in _KEPT_READS]
    except ImportError:
        return []


@pytest.fixture(autouse=True)
def _reads_are_not_kept(monkeypatch):
    """A test writes and reads at once: a kept answer would be the one before the write. What is kept and for how
    long is checked by `test_shared_read` and `test_console_poll_reads`."""
    for read in _kept_reads():
        monkeypatch.setattr(getattr(read, "_read", read), "_ttl", 0)


@pytest.fixture(autouse=True)
def _fresh_pm_pauses():
    """Паузы проверок PM живут на процесс, а время события в SQLite хранится до секунды: быстрый тест получал чужую."""
    if module := sys.modules.get("dashboard.pm_waiting"):
        module._quiet.clear()


@pytest.fixture(autouse=True)
def _fresh_outbound_failures():
    """Свёртка повторов сбоев пульта (`dashboard.console.outbound`) живёт на процесс: без сброса
    одинаковый сбой прошлого теста прятал бы строку журнала, которую ждёт следующий."""
    if module := sys.modules.get("dashboard.console.outbound"):
        module.forget()
    yield
    if module := sys.modules.get("dashboard.console.outbound"):
        module.forget()


@pytest.fixture(autouse=True)
def _generic_triage_context(monkeypatch):
    """Разбор читает личный контекст из базы на каждый вызов; тестам разбора база не нужна.
    Настоящее чтение проверяет test_triage_owner_context.py."""
    async def _none():
        return None
    monkeypatch.setattr("brain_triage.triage_calls.load_owner_context", _none)


@pytest.fixture(autouse=True)
def _no_mcp_request_log_db(monkeypatch):
    """Журнал /mcp пишет в БД фоновой задачей; юнит-тестам middleware база не нужна."""
    async def _noop(row):
        return None
    monkeypatch.setattr("vera_mcp.request_log_repo.insert_request", _noop)
