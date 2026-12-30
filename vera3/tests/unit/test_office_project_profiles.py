"""Grouped project editor, policy parity, isolation and optimistic concurrency."""
import pytest
from console_kit import client, console_app
from dashboard.console import projects
from dashboard.console.inbox.rules_editor import rules_document, save_rules
from vera_shared.inbox.policy import load_policy

pytestmark = pytest.mark.asyncio
ROOT = "/console/api/office-projects"
URL = ROOT + "/itstep?scope=itstep"


async def test_profile_authorization_and_conflict(sqlite_db):
    app = console_app()
    async with client(app, signed_in=False) as guest:
        assert (await guest.get(ROOT)).status_code == 401
    doc = rules_document("itstep")
    await save_rules(doc, "Сохранённое правило")
    draft = {"area": "work", "rules": "Тест", "description": "Описание", "expected_rules": "Сохранённое правило", "rev": 0}
    async with client(app) as owner:
        assert (await owner.put(URL, json=draft, headers={"origin": "https://wrong.invalid"})).status_code == 403
        view = await owner.get(ROOT)
        assert view.headers["cache-control"] == "no-store"
        by_key = {p["key"]: p for p in view.json()["projects"]}
        assert by_key["sim"]["area"] == "work"
        assert by_key["itstep"]["rules"]["itstep"] == draft["expected_rules"]
        assert (await owner.put(ROOT + "/sim?scope=itstep", json=draft)).status_code == 404
        assert (await owner.put(URL, json={**draft, "rules": "a" * 200_001})).status_code == 422
        assert (await owner.put(URL, json=draft)).json()["rev"] == 1
        assert "Тест" in (await load_policy("itstep", "dispatcher")).project_rules
        assert "Тест" in (await load_policy("itstep", "finance")).project_rules
        assert (await owner.put(URL, json={**draft, "expected_rules":"Тест"})).status_code == 409
        await save_rules(doc, "Внешняя правка")
        assert (await owner.put(URL, json={**draft, "rev":1, "expected_rules":"Тест"})).status_code == 409
        assert "Внешняя правка" in (await load_policy("itstep", "finance")).project_rules


async def test_area_has_no_effect_on_agent_rules(sqlite_db):
    before = await load_policy("veranda", "finance")
    async with client(console_app()) as owner:
        result = await owner.put(ROOT + "/veranda?scope=veranda", json={
            "area": "work", "description": "Только справка", "rules": "", "expected_rules": "", "rev": 0})
        assert result.status_code == 200
    areas, groups = await projects.project_index()
    assert areas["веранда"] == areas["veranda"] == "work"
    assert groups["muai"] == "vera" and groups["sinos"] == "itstep"
    assert before == await load_policy("veranda", "finance")
