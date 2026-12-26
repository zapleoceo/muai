"""Тест без базы не видит базу, оставленную другим тестом того же процесса.

`get_session` без базы сам открывает пустую SQLite и оставляет её процессу. Сверка входа дашборда
спрашивала бы такую базу о закрытых входах и отвечала 503, в зависимости от порядка файлов.
Файл, где запросы идут с cookie входа, берёт фикстуру: `from no_database import no_database  # noqa: F401`.
"""
import pytest


@pytest.fixture(autouse=True)
def no_database(monkeypatch):
    import vera_shared.db.engine as engine_mod
    monkeypatch.setattr(engine_mod, "_engine", None)
    monkeypatch.setattr(engine_mod, "AsyncSessionLocal", None)
