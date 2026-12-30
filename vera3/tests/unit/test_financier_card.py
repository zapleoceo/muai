"""F8: карточка Финансиста в «Агентах» и проходы службы — включены по умолчанию, ночь раз в сутки."""
from datetime import UTC, datetime, timedelta

import pytest
from dashboard.console.finance import api as finance_api
from dashboard.console.financier import api as financier_api
from dashboard.console.financier import (
    card,
    passes,
    runs,
    schema,
    service,
    suggestions,
)
from dashboard.console.financier.gate import Engine
from fastapi import HTTPException
from financier_support import NOW, create_tables, sql

pytestmark = pytest.mark.asyncio


async def test_card_without_runs_says_no_data(sqlite_db, monkeypatch):
    monkeypatch.delenv("FINANCIER", raising=False)
    await create_tables()
    got = await card.financier_card(NOW)
    assert (got.enabled, got.available, got.alive, got.queue) == (True, True, None, 0)
    monkeypatch.setenv("FINANCIER", "off")
    assert (await card.financier_card(NOW)).enabled is False
    assert (await financier_api.get_financier()).alive is None
    assert await financier_api.get_suggestions() == {"items": []}
    assert any(str(getattr(r, "path", "")).endswith("/financier") or getattr(r, "original_router", None) is financier_api.router
               for r in finance_api.router.routes)


async def test_card_without_the_journal_of_runs_shows_the_rest(sqlite_db, caplog):
    await create_tables()
    await suggestions.suggest("question", "1", {"question": "что это?"})
    await sql(sqlite_db, "DROP TABLE financier_runs")
    got = await financier_api.get_financier()
    assert (got.available, got.alive, got.last_daily_at, got.open_suggestions) == (False, None, None, 1)
    assert "журнал прогонов Финансиста не прочитан" in caplog.text


async def test_card_shows_last_nightly_summary_and_errors(sqlite_db, monkeypatch):
    monkeypatch.setenv("FINANCIER", "on")
    await create_tables()
    earlier = NOW - timedelta(hours=8)
    await runs.record("nightly", earlier, earlier, "ok", {"suggested": 3, "created": 2, "unknown": 1, "text": "Сутки"},
                      model="deep-model")
    await runs.record("daily", NOW, NOW, "error", {}, error_kind="TimeoutError")
    await runs.record("daily", NOW, NOW, "partial", {"cursor": 7})
    got = await card.financier_card(NOW + timedelta(minutes=1))
    assert got.enabled and got.available and got.alive
    assert got.model == "deep-model" and got.last_nightly_at == earlier and got.last_daily_at == NOW
    assert (got.nightly["suggested"], got.nightly["created"], got.nightly["unknown"]) == (3, 2, 1)
    assert [(e.kind, e.error_kind) for e in got.errors] == [("daily", "TimeoutError")]
    assert (await card.financier_card(NOW + timedelta(hours=2))).alive is False
    assert await runs.last_value("daily", "cursor") == 7  # запись с ошибкой курсор не сбрасывает


@pytest.fixture
def checked(monkeypatch):
    """Таблицы уже сверены при старте."""
    monkeypatch.setattr(schema, "_checked", True)


async def test_service_cycle_does_nothing_when_off_and_nightly_once(sqlite_db, monkeypatch, checked):
    monkeypatch.setenv("FINANCIER", "off")
    assert await service.cycle(datetime(2026, 12, 19, 20, 0, tzinfo=UTC)) == []
    monkeypatch.delenv("FINANCIER", raising=False)  # включён по умолчанию
    monkeypatch.setenv("FINANCIER_BACKLOG", "off")
    monkeypatch.setenv("FINANCIER_NIGHT_HOUR", "3")
    await create_tables()
    seen = []
    night = datetime(2026, 12, 19, 20, 5, tzinfo=UTC)  # 03:05 20.12 по Хошимину

    async def refs():
        return {"mono:k1"}

    async def fake(kind):
        async def run(ctx, engine):
            assert isinstance(engine, Engine) and not engine.backlog
            seen.append((kind, ctx.today.isoformat()))
            await runs.record(kind, NOW, night.replace(tzinfo=None), "ok", {})
            return {}
        return run

    monkeypatch.setattr(service.scope, "confirmed_refs", refs)
    monkeypatch.setattr(passes, "daily_pass", await fake("daily"))
    monkeypatch.setattr(passes, "nightly_pass", await fake("nightly"))
    assert await service.cycle(night) == ["daily", "nightly"]
    assert await service.cycle(night) == ["daily"]  # ночной за эти сутки уже есть в журнале
    assert ("nightly", "2026-12-20") in seen
    assert await service.cycle(night.replace(hour=5)) == ["daily"]


async def test_card_keeps_last_forecast_after_daytime_runs(sqlite_db):
    await create_tables()
    earlier = NOW - timedelta(hours=8)
    forecast = {"days": 30, "net_usd": "500"}
    await runs.record("nightly", earlier, earlier, "partial", {"forecast_30d": forecast})
    await runs.record("nightly", NOW, NOW, "error", {}, error_kind="TimeoutError")
    for offset in range(51):
        at = NOW - timedelta(minutes=5 * offset)
        await runs.record("daily", at, at, "ok", {})
    result = await card.financier_card(NOW)
    assert result.last_nightly_at == earlier and result.nightly["forecast_30d"] == forecast


async def test_service_records_failed_pass(sqlite_db, monkeypatch, checked):
    monkeypatch.setenv("FINANCIER", "on")
    monkeypatch.setenv("FINANCIER_BACKLOG", "off")
    await create_tables()

    async def refs():
        return set()

    async def boom(ctx, engine):
        raise TimeoutError

    monkeypatch.setattr(service.scope, "confirmed_refs", refs)
    monkeypatch.setattr(passes, "daily_pass", boom)
    with pytest.raises(TimeoutError):
        await service.cycle(datetime(2026, 12, 19, 5, 0, tzinfo=UTC))
    assert (await runs.recent("daily", 1))[0]["error_kind"] == "TimeoutError"
    monkeypatch.setenv("FINANCIER_NIGHT_HOUR", "x")
    assert service.night_hour() == 3


async def test_suggestions_api_lists_and_rejects(sqlite_db):
    await create_tables()
    await suggestions.suggest("question", "1", {"question": "что это?"})
    items = (await financier_api.get_suggestions())["items"]
    assert [i["kind"] for i in items] == ["question"]
    assert await financier_api.reject_suggestion(financier_api.Refusal(seen=items[0]["seen"]), items[0]["id"]) == {"ok": True}
    with pytest.raises(HTTPException):
        await financier_api.reject_suggestion(financier_api.Refusal(seen=items[0]["seen"]), items[0]["id"])
    assert (await card.financier_card(NOW)).open_suggestions == 0
