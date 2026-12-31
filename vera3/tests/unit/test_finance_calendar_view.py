"""Calendar labels are rendered from server activity; legend symbols are not counts."""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest


def test_calendar_renders_activity_and_symbolic_legend() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is required for the calendar rendering check")
    source = Path(
        "services/dashboard/src/dashboard/console/static/js/views/finance-calendar.js"
    ).read_text()
    source = "\n".join(line for line in source.splitlines() if not line.startswith("import "))
    script = r'''
import assert from "node:assert/strict";
const h = (tag, attrs, ...children) => ({tag, attrs, children,
  replaceChildren(...next) { this.children = next; },
  querySelector() { return {scrollIntoView() {}}; }});
const icon = () => null;
const preserve = (_, draw) => draw();
const historyRow = () => [];
SOURCE
const sum = by => ({by, usd: Object.values(by)[0] || null, unpriced: []});
const empty = sum({});
const fact = {in:sum({USD:"105",VND:"2000000"}),out:sum({USD:"20"})};
const activity = {income:sum({USD:"100"}),expense:sum({USD:"20"}),
  refund:sum({USD:"5"}),debt_in:sum({VND:"2000000"}),debt_out:sum({UAH:"70"})};
const expected = {in:empty,out:empty};
const rows = ["income","expense","refund","receivable","payable"].map(kind =>
  ({kind,state:"fact",movement_day:"2026-12-01"}));
const data = {month:"2026-12",today:"2026-12-20",rows,expected:[],
  days:[{day:"2026-12-01",fact,activity,expected,review:7,awaited:9}],
  totals:{fact,activity,expected,review:{count:7,in:empty,out:empty}}};
data.expected.push({key:"variable:fixture",day:"2026-12-21",window_start:"2026-12-21",window_end:"2026-12-27",
  title:"Продукты",kind:"Нерегулярные расходы",direction:"out",amount:"70",min:"50",max:"90",
  currency:"USD",estimate:true,status:"expected",basis:"Недельная оценка"});
const daily = {...data.expected[0],day:"2026-12-22",window_day:true,amount:"10",min:"7.15",max:"12.86"};
data.days.push({day:daily.day,fact:{in:empty,out:empty},activity,expected:{in:empty,out:sum({USD:"10"})},
  review:0,awaited:1,entries:[daily]});
const root = financeCalendar({today:data.today,finance:async()=>data,rowActions:{}});
await new Promise(resolve => setTimeout(resolve, 0));
const text = n => n == null ? "" : typeof n === "object" ? n.children.map(text).join(" ") : String(n);
const nodes = n => n && typeof n === "object" ? [n,...n.children.flatMap(nodes)] : [];
assert.match(text(root), /21.12–27.12/);
assert.match(text(root), /Нерегулярные расходы/);
assert.match(text(root), /от −50 до −90 USD/);
assert.match(text(root), /ко всему указанному окну/);
const all = nodes(root);
const tile = label => all.find(n=>n.attrs.class?.startsWith("fin-tile") && text(n.children[0])===label);
assert.match(text(tile("Доходы")), /100 USD/);
assert.match(text(tile("Расходы")), /20 USD/);
assert.match(text(tile("Возвраты покупок")), /5 USD/);
assert.match(text(tile("Поступило по долгам")), /2.000.000 VND/);
assert.match(text(tile("Выплачено по долгам")), /70 UAH/);
const legend = text(all.find(n=>n.attrs.class==="fin-month-keys"));
assert.match(legend, /±/);
assert.match(legend, /\?/);
assert.doesNotMatch(legend, /\d/);
assert.match(text(root), /7 операций/);
const day = all.find(n=>n.attrs["data-key"]==="day:2026-12-01");
assert.match(day.attrs["aria-label"], /ожидается 9/);
day.attrs.onclick();
assert.match(text(root), /Доходы и расходы · 2/);
assert.match(text(root), /Возвраты покупок · 1/);
assert.match(text(root), /Расчёты по долгам · 2/);
const variableDay = nodes(root).find(n=>n.attrs["data-key"]==="day:2026-12-22");
assert.match(text(variableDay), /10/);
assert.doesNotMatch(text(variableDay), /70/);
variableDay.attrs.onclick();
const panel = nodes(root).find(n=>n.attrs["aria-label"]==="Выбранный день");
assert.match(text(panel), /доля окна за день/);
assert.match(text(panel), /Показана доля выбранного дня/);
assert.match(text(panel), /7,15/);
assert.doesNotMatch(text(panel), /от −50 до −90/);
'''.replace("SOURCE", source)
    subprocess.run([node, "--input-type=module", "-e", script], check=True,
                   capture_output=True, text=True, timeout=10)
