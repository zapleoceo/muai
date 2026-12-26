"""Расчёты и подписи экрана Финансов без DOM (`finance-figures.js`, `finance-words.js`). Все суммы синтетические."""
from __future__ import annotations

import pytest
import test_console_browser as browser

served = browser.served
chromium = browser.chromium
pytestmark = pytest.mark.asyncio

FIGURES = """async () => {
  const f = await import('./static/js/views/finance-figures.js');
  const rows = [
    {id:'a', kind:'expense', title:'Кофе', category:'', day:'2026-01-05', currency:'USD', amount:'3'},
    {id:'b', kind:'income', title:'Зарплата', purpose:'ACME', day:'2026-01-10', currency:'USD', amount:'100'},
    {id:'c', kind:'bill', title:'Аренда', category:'Дом', day:'2026-01-03', currency:'USD', amount:'50'},
    {id:'d', kind:'expense', title:'Подарок', category:'Дом', day:'2026-01-07', currency:'USD', amount:'20', payer:'other'},
    {id:'e', kind:'budget', title:'Лимит', day:'2026-01-01', currency:'USD', amount:'500'},
    {id:'f', kind:'expense', title:'Такси', category:'Дом', day:'2025-12-30', currency:'USD', amount:'5'},
  ];
  const pick = o => f.bookEntries(rows, {kind:'', category:'', personalOnly:'', search:'', jump:null, month:'2026-01', ...o})
    .map(r => r.id);
  const drafts = [
    {id:1, currency:'USD', kind:'income', amount:'10', source:'Почта'},
    {id:2, currency:'USD', kind:'expense', amount:'2.5', source:'Почта'},
    {id:3, currency:'USD', kind:'expense', amount:'1.25', source:'Telegram'},
    {id:4, currency:'USD', kind:'expense', amount:'100', source:'Почта', possible_duplicate:true},
    {id:5, currency:'USD', kind:'expense', amount:'100', source:'Почта', classification:'unverified'},
    {id:6, currency:'USD', kind:'expense', amount:'100', source:'Почта', payer:'other'},
    {id:7, currency:'USD', kind:'expense', amount:'100', source:'Почта', classification:'hold'},
    {id:8, currency:'VND', kind:'income', amount:'100', source:'Почта'},
  ];
  const preview = f.previewFacts(drafts, 'USD');
  const typed = {fields:{kind:'bill', title:'Аренда', amount:'50', currency:'USD', day:'2026-02-03', account:'Карта',
      category:'Дом', settled:'2026-02-04', target:'', target_currency:null, target_amount:null},
    monthly:true, payer:'self', owner:'self', separate:false, recipient:'', unlink:false};
  const series = {id:'r', kind:'bill', title:'Аренда', amount:'50', currency:'USD', day:'2026-01-03',
    series_start:'2026-01-03', repeat:'monthly', payments:{'2026-01':'2026-01-03'}};
  const plain = {id:'x', kind:'expense', title:'Чек', amount:'7', currency:'USD', day:'2026-01-02', account:'Карта'};
  const s = {drafts:[], attached:{}, seen:new Set(), signatures:new Set()};
  const base = {day:'2026-01-05', currency:'USD', amount:'12', kind:'expense', payer:'self', account_owner:'self'};
  const first = f.foldSuggestions(s, {items:[
    {...base, id:'evt-1-0', proof:'p1', evidence:['evt-1-0'], others:[]},
    {...base, id:'evt-2-0', proof:'p1', evidence:['evt-2-0'], others:[{id:'evt-2-1'}, {id:'evt-1-3'}]},
    {...base, id:'evt-3-0', proof:'p3', evidence:['evt-3-0'], others:[]},
    {...base, id:'evt-4-0', proof:'p3', evidence:['evt-4-0'], others:[], payer:'other'},
  ], attached:{k:{others:[{id:'o'}], evidence:['k', 'e2']}}});
  const again = f.foldSuggestions(s, {items:[{...base, id:'evt-1-0', proof:'p1', evidence:['evt-1-0'], others:[]}]});
  const joined = f.withCandidates({items:[{id:'a', movement_day:'2026-01-02'}, {id:'b', movement_day:'2026-01-09'}], next:null},
    [{id:'a', day:'2026-01-02'}, {id:'c', day:'2026-01-05'}], {a:{others:[1]}});
  return {
    all: pick({}), mine: pick({personalOnly:'yes'}), outside: pick({personalOnly:'no'}),
    uncategorised: pick({jump:{category:'без категории'}}), origin: pick({jump:{kind:'income', origin:'ACME'}}),
    search: pick({search:'  ДОМ '}), category: pick({category:'Дом', kind:'expense'}),
    preview: {items: preview.items.map(r => r.id), income: preview.income, expense: preview.expense, sources: preview.sources},
    noIncome: f.previewFacts(drafts.filter(r => r.kind === 'expense'), 'USD').income,
    monthly: f.entryPayload(series, typed, false),
    monthlyKeys: Object.keys(f.entryPayload(series, typed, false)),
    unpaid: f.entryPayload({...series, payments:{'2026-02':'2026-02-01'}}, {...typed, fields:{...typed.fields, settled:null}}, false),
    original: f.entryPayload(plain, {...typed, recipient:'КОД', unlink:true}, true),
    numbers: [f.number('1 234,5'), f.number(' 12,30 ')],
    first, again, attached: s.attached.k.evidence,
    drafts: s.drafts.map(d => [d.id, d.possible_duplicate, d.evidence.length, d.payer]),
    others: s.drafts[0].others.map(o => o.id), reason: s.drafts[1].reason,
    joined: joined.items.map(r => [r.id, r.origin || null, r.others?.length ?? 0]), next: joined.next,
    peaks: [f.peak([{income:'5', expense:'-20'}]), f.peak([])], heights: [f.height('-5', 20, 4), f.height('0.1', 20, 4)],
    days: [f.daysIn('2026-02'), f.daysIn('2024-02'), f.daysIn('2026-12')],
    empty: [f.emptyBook({summaries:{}, balances:null}), f.emptyBook({summaries:{USD:{}}, balances:null})],
    currencies: f.currencies({balances:{currencies:{UAH:{}}}, summaries:{USD:{}}, archived:[{currency:'EUR'}]},
      [{currency:'USD'}, {currency:'VND'}], 'USD'),
    matching: rows.concat([{id:'t', currency:'VND', target_currency:'USD'}]).filter(f.inCurrency('USD')).length,
  };
}"""

WORDS = """async () => {
  const w = await import('./static/js/views/finance-words.js');
  const space = text => text.replace(/\\s/g, ' ');
  return {
    late: w.lineFacts({kind:'bill', day:'2026-01-03', category:'Дом', account:'Карта', repeat:'monthly'}, '2026-01-05', false),
    paid: w.lineFacts({kind:'expense', day:'2026-01-03', payer:'other', settled:'2026-01-04'}, '2026-01-05', true),
    unsure: w.proposalFacts({classification:'unverified', kind:'expense', day:'2026-01-05', source:'Почта'}),
    hold: w.proposalFacts({classification:'hold', kind:'expense', day:'2026-01-05', source:'Bybit', payer:'other'}),
    income: w.proposalFacts({kind:'income', day:'2026-01-05', source:'Почта', possible_duplicate:true}),
    money: [space(w.money(1234.56789, 'USD')), space(w.money('0.5', 'VND'))],
    date: w.date('2026-01-05'), month: w.monthTitle('2026-11'), now: /^\\d{4}-\\d{2}-\\d{2}$/.test(w.now()),
  };
}"""


async def test_figures_keep_every_rule_of_the_screen(served, chromium):
    page, errors = await browser.open_console(chromium, served, 1280)
    try:
        found = await page.evaluate(FIGURES)
        assert found["all"] == ["a", "b", "c", "d", "f"]
        assert found["mine"] == ["a", "b", "f"]  # неоплаченный план и чужой плательщик вне баланса
        assert found["outside"] == ["c", "d"]
        assert found["uncategorised"] == ["a"] and found["origin"] == ["b"]
        assert found["search"] == ["c", "d", "f"] and found["category"] == ["d", "f"]
        assert found["preview"] == {"items": [1, 2, 3], "income": 10, "expense": 3.75,
                                    "sources": [["Почта", 2], ["Telegram", 1]]}
        assert found["noIncome"] is None
        assert found["monthly"] == {
            "kind": "bill", "title": "Аренда", "amount": "50", "currency": "USD", "day": "2026-01-03",
            "account": "Карта", "category": "Дом", "settled": None, "target": "", "target_currency": None,
            "target_amount": None, "payer": "self", "account_owner": "self", "repeat": "monthly", "separate": False,
            "payments": {"2026-01": "2026-01-03", "2026-02": "2026-02-04"}, "recipient_code": "", "remove_link": False}
        assert found["monthlyKeys"] == ["kind", "title", "amount", "currency", "day", "account", "category", "settled",
                                        "target", "target_currency", "target_amount", "payer", "account_owner",
                                        "repeat", "separate", "payments", "recipient_code", "remove_link"]
        assert found["unpaid"]["payments"] == {} and found["unpaid"]["day"] == "2026-01-03"
        assert found["original"] == {
            "kind": "expense", "title": "Чек", "amount": "7", "currency": "USD", "day": "2026-01-02",
            "account": "Карта", "category": "", "settled": None, "target": "", "target_currency": None,
            "target_amount": None, "payer": "self", "account_owner": "self", "repeat": "once", "separate": False,
            "payments": {}, "recipient_code": "", "remove_link": False}
        assert found["numbers"] == ["1234.5", "12.30"]
        assert (found["first"], found["again"], found["attached"]) == (True, False, ["k", "e2"])
        assert found["drafts"] == [["evt-1-0", False, 2, "self"], ["evt-3-0", True, 2, "unknown"]]
        assert found["others"] == ["evt-1-3"]  # цитата того же письма не прикрепляется
        assert found["reason"].startswith("В подтверждениях есть расхождения")
        assert found["joined"] == [["b", None, 0], ["c", "candidate", 0], ["a", None, 1]] and found["next"] is None
        assert found["peaks"] == [20, 0.01] and found["heights"] == ["25%", "4%"]
        assert found["days"] == [28, 29, 31]
        assert found["empty"] == [True, False]
        assert found["currencies"] == ["UAH", "USD", "EUR", "VND"]
        assert found["matching"] == 7
        assert errors == []
    finally:
        await page.context.close()


async def test_words_of_entries_and_proposals(served, chromium):
    page, errors = await browser.open_console(chromium, served, 1280)
    try:
        found = await page.evaluate(WORDS)
        assert found["late"] == {"late": True, "detail": "Платёж по плану · Дом · Карта · 03.01.2026 · Ежемесячно · "
                                                         "Владелец счёта · Я · Плательщик · Я · Просрочено"}
        assert found["paid"] == {"late": False, "detail": "Расход · 03.01.2026 · Владелец счёта · Я · Плательщик · Другой"
                                                          " · Исполнено 04.01.2026"}
        assert found["unsure"] == {"direction": "neutral", "sign": "", "info": "05.01.2026 · Почта", "text": "Расход?"}
        assert found["hold"] == {"direction": "neutral", "sign": "", "info": "05.01.2026 · Bybit · Другой участник",
                                 "text": "Удержание"}
        assert found["income"] == {"direction": "income", "sign": "+ ", "info": "05.01.2026 · Почта · Возможный повтор",
                                   "text": "Доход"}
        assert found["money"] == ["1 234,56789 USD", "0,5 VND"]  # до восьми знаков, как в журнале
        assert (found["date"], found["now"]) == ("05.01.2026", True)
        assert found["month"].startswith("ноябрь 2026") and not found["month"].endswith("г.")
        assert errors == []
    finally:
        await page.context.close()
