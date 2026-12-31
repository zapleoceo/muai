"""The centered chart uses only synthetic balances and already-derived calendar entries."""
from __future__ import annotations

import shutil
import subprocess
from datetime import date
from pathlib import Path

import pytest
from console_kit import client, console_app
from dashboard.console.finance import balance_forecast, ledger
from test_finance_calendar_month import dump, journal

TODAY = date(2026, 12, 31)
RATES = {"USD": {"rate": "1", "gap": False}, "EUR": {"rate": None, "gap": True}}


def account(key, name, source="Журнал", currency="USD", values=("10", "12", "20")):
    option = {"id": key, "name": name, "source": source, "currency": currency, "owner": "self"}
    points = {"account": name, "values": values, "excluded": False, "estimated": [False] * len(values)}
    return option, points


def overview(*accounts, items=()):
    currencies = {}
    for option, points in accounts:
        currencies.setdefault(option["currency"], {"accounts": []})["accounts"].append(points)
    return {"account_options": [option for option, _ in accounts], "items": list(items),
            "balances": {"days": ["2026-12-29", "2026-12-30", "2026-12-31"], "currencies": currencies}}


def payment(title, **kw):
    return {"title": title, "kind": "План", "account_id": "a", "amount": "6", "min": None, "max": None,
            "currency": "USD", "day": "2027-01-02", "status": "expected", "outside": False,
            "unconfirmed": False, "estimate": False, "direction": "out", **kw}


def chart(data, entries=(), **kwargs):
    return balance_forecast.build(data, list(entries), TODAY, 2, rate_details=RATES,
                                  currency=kwargs.pop("currency", "ALL"), **kwargs)


def test_centered_day_uses_confirmed_balance_then_a_range_and_no_unplaced_or_floating_money():
    data = overview(account("a", "Счёт A"))
    result = chart(data, [
        payment("Подтверждённый план"),
        payment("Историческая серия", amount="4", min="2", max="8", estimate=True,
                due_start="2027-01-01", due_end="2027-01-02"),
        payment("Долг с плавающим сроком", floating=True),
        payment("Неизвестный счёт", account_id=None),
        payment("Нет даты и суммы", amount=None),
        payment("Возможно, оплачено", unconfirmed=True),
    ])
    assert result["dates"] == ["2026-12-29", "2026-12-30", "2026-12-31", "2027-01-01", "2027-01-02"]
    assert result["actual"] == ["10", "12", "20"]
    assert [(p["low"], p["center"], p["high"]) for p in result["forecast"]] == [("12", "20", "20"), ("6", "10", "12")]
    assert result["forecast"][0]["items"] == [{"title": "Историческая серия", "kind": "План"}]
    assert result["coverage"] == {"selected": 1, "anchored": 1, "planned": 1, "estimated": 1,
                                  "unmodelled": 3, "unassigned": 1, "ambiguous": 0, "missing_rates": []}


def test_source_and_account_intersection_reaggregates_without_using_another_accounts_payments():
    result = chart(overview(account("a", "Белый", "Mono"), account("b", "Чёрный", "Журнал")),
                   [payment("Только A"), payment("Только B", account_id="b", amount="3")],
                   sources=frozenset({"Журнал"}), account_ids=frozenset({"a", "b"}))
    assert result["actual"][-1] == "20"
    assert result["forecast"][-1]["center"] == "17"
    assert result["forecast"][-1]["items"] == [{"kind": "План", "title": "Только B"}]


def test_no_balance_or_missing_fx_cannot_turn_into_zero_and_same_name_accounts_are_not_merged():
    a, pa = account("a", "Счёт", "Mono")
    b, pb = account("b", "Счёт", "Журнал")
    c, pc = account("c", "Другой", "Журнал", "EUR")
    result = chart(overview((a, pa), (b, pb), (c, pc)), [payment("A"), payment("B", account_id="b")])
    assert result["actual"] == [None] * 3
    assert result["coverage"]["anchored"] == 1
    assert result["coverage"]["ambiguous"] == 2
    assert result["coverage"]["missing_rates"] == ["EUR"]
    assert result["forecast"][-1]["center"] is None
    assert chart(overview((c, pc)), currency="EUR")["actual"][-1] == "20"


def test_idle_zero_is_hidden_and_zero_with_forecast_is_retained():
    data = overview(account("a", "Был расход", values=("0", "0", "0")), account("b", "Нет движения", values=("0", "0", "0")))
    result = chart(data, [payment("Известное списание")])
    assert [a["id"] for a in result["accounts"]] == ["a"]
    assert result["forecast"][-1]["center"] == "-6"


def test_zero_with_actual_movement_is_visible_without_a_fabricated_forecast():
    row = {"movement_day": "2026-12-30", "account_id": "a", "origin": "ledger", "kind": "expense",
           "amount": "4", "currency": "USD"}
    result = chart(overview(account("a", "Счёт", values=("0", "0", "0")), items=[row]))
    assert [a["id"] for a in result["accounts"]] == ["a"]
    assert result["actual"][-1] == "0" and result["forecast"][-1]["center"] is None


@pytest.mark.parametrize("amount,expected", [("7", ["18.25", "16.50"]), ("8.01", ["17.99", "15.99"])])
def test_weekly_amount_is_accumulated_only_as_daily_projection(amount, expected):
    # The synthetic estimate already represents a partial window in this calendar month.
    item = payment("По истории", key="window", amount=amount, min=amount, max=amount, estimate=True,
                   day="2027-01-01", window_start="2027-01-01", window_end="2027-01-04")
    result = chart(overview(account("a", "Счёт")), [item])
    assert [p["center"] for p in result["forecast"]] == expected


@pytest.mark.asyncio
async def test_centered_route_is_owner_read_only_and_forwards_repeated_filters(sqlite_db, monkeypatch):
    args = []

    async def read(*filters):
        args.append(filters)
        return {"today": TODAY.isoformat()}

    monkeypatch.setattr(balance_forecast, "read", read)
    app = console_app()
    url = "/console/api/finance/balance/centered"
    async with client(app, signed_in=False) as guest:
        assert (await guest.get(url)).status_code == 401
    async with client(app) as owner:
        parameters = {"days": 7, "currency": "USD", "source": ["Mono", "Журнал"], "account": ["a", "b"]}
        assert (await owner.get(url, params=parameters)).json() == {"today": TODAY.isoformat()}
        assert (await owner.get(url, params={"days": 31})).status_code == 422
    assert args == [(7, "USD", frozenset({"Mono", "Журнал"}), frozenset({"a", "b"}))]


@pytest.mark.asyncio
async def test_read_route_composes_synthetic_calendar_and_ledger_without_writing(sqlite_db, monkeypatch):
    monkeypatch.setattr(ledger, "today", lambda: TODAY)
    monkeypatch.setenv("FINANCE_READ", "kv")
    await journal("opening", kind="opening", title="Остаток", amount="100", day="2026-12-31", account="Счёт")
    await journal("plan", kind="bill", title="Аренда", amount="20", day="2027-01-01", account="Счёт")
    before = await dump()
    async with client(console_app()) as owner:
        response = await owner.get("/console/api/finance/balance/centered", params={"days": 1, "currency": "USD"})
    assert response.status_code == 200
    result = response.json()
    assert result["dates"] == ["2026-12-30", "2026-12-31", "2027-01-01"]
    assert result["actual"] == [None, "100"]
    assert result["forecast"][0]["center"] == "80"
    assert result["forecast"][0]["items"] == [{"kind": "Платёж по плану", "title": "Аренда"}]
    assert await dump() == before


def test_graph_shows_the_center_desktop_hover_mobile_touch_and_keyboard_detail():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is required for the balance graph rendering check")
    component = Path("services/dashboard/src/dashboard/console/static/js/views/finance-centered.js").resolve().as_uri()
    script = r"""
import assert from 'node:assert/strict';
class Element {
  constructor(tag) { this.tag=tag; this.children=[]; this.attrs={}; this.style={}; }
  append(...children) { this.children.push(...children); }
  replaceChildren(...children) { this.children=children; this.textContent=''; }
  setAttribute(key,v) { this.attrs[key]=String(v); }
  getBoundingClientRect() { return {left:0,width:400}; }
}
globalThis.document = {createElement:tag=>new Element(tag),createElementNS:(_,tag)=>new Element(tag)};
const {financeCentered} = await import(process.argv[1]);
const calls=[];
const root=financeCentered(async url=>{
  calls.push(url);
  return {today:'2026-12-31',radius:1,dates:['2026-12-30','2026-12-31','2027-01-01'],
    actual:['90','100'],actual_coverage:[1,1],forecast:[{low:'92',center:'94',high:'97',items:[{kind:'План',title:'Тест'}],item_count:1}],
    accounts:[{id:'a',name:'Счёт A',source:'Журнал',currency:'USD'}],
    coverage:{selected:1,anchored:1,planned:1,estimated:0,unmodelled:0,unassigned:0,missing_rates:[]}};
});
await new Promise(resolve=>setImmediate(resolve));
const nodes=n=>n instanceof Element?[n,...n.children.flatMap(nodes)]:[];
const by=predicate=>nodes(root).find(predicate);
assert.deepEqual(calls,['/balance/centered?days=14&currency=ALL']);
assert.equal(by(n=>n.attrs.class==='fin-centered-today').attrs.x1,'500');
assert.ok(by(n=>n.attrs.class==='fin-centered-actual') && by(n=>n.attrs.class==='fin-centered-band'));
const detail=by(n=>n.id==='fin-centered-detail');
const plot=by(n=>n.className==='fin-lines-plot');
const slider=by(n=>n.type==='range');
assert.match(detail.textContent,/сегодня.*Факт.*100/);
plot.onpointermove({type:'pointermove',pointerType:'mouse',clientX:400});
assert.match(detail.textContent,/Прогноз.*94.*92.*97/);
plot.onpointerdown({type:'pointerdown',pointerType:'touch',clientX:0});
assert.match(detail.textContent,/Факт.*90/);
slider.value=2;
slider.oninput();
assert.match(slider.attrs['aria-valuetext'],/Прогноз.*94/);
assert.equal(by(n=>n.attrs['aria-label']==='Позиции прогноза на день').children[0].children[0],'План · Тест');
"""
    subprocess.run([node, "--input-type=module", "-e", script, component], check=True,
                   capture_output=True, text=True, encoding="utf-8", timeout=10)
