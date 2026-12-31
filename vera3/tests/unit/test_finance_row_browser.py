"""Строка «Истории транзакций»: цвет суммы по виду операции, перевод двумя строками, служебное по нажатию.

Данные вымышленные, без сети."""
from __future__ import annotations

from datetime import UTC, datetime

import pytest
import test_console_browser as browser
import test_finance_deposit_expense as money
import test_finance_poster as kit
from dashboard.console.finance import ledger, poster, poster_sync
from dashboard.console.studio_team import state as st

chromium, served = browser.chromium, browser.served
server, cafe = kit.server, kit.cafe
pytestmark = pytest.mark.asyncio
COLOR = "node => getComputedStyle(node.querySelector('.fin-value')).color"


async def record(key: str, kind: str, title: str, amount: str, **fields) -> None:
    row = ledger.Record(rev=0, kind=kind, title=title, amount=amount, currency="VND", day=money.DAY, account="Карта банка", **fields)
    await st.edit(ledger.STORE, key, 0, {**row.clean(), "source": "Почта"})


@pytest.mark.parametrize("width", [375, 1280])
async def test_amount_colour_follows_the_kind_and_details_open_on_click(served, chromium, cafe, width):
    money.deposit(cafe, money.BANK)
    cafe.flows["70"].append(kit.flow("9", "70", 30000, "Test Owner topped up the e-Wallet in cash", money.BANK))
    await record("funding", "expense", "Перевод в кафе", "140", category="Еда и кафе")
    await record("lunch", "expense", "Обед", "30", category="Еда и кафе")
    await record("salary", "income", "Зарплата", "900")
    await record("moved", "transfer", "Перевод на накопления", "70", target="Накопления")
    await poster_sync.tick()
    page, errors = await browser.open_console(chromium, served, width, "#finance")
    try:
        history = browser.window(page, "finance").locator(".fin-page").get_by_role("region", name="История транзакций")
        entry = lambda text: history.locator(".fin-entry").filter(has_text=text)  # noqa: E731
        lunch, salary, moved = entry("Обед"), entry("Зарплата"), entry("Перевод на накопления")
        await lunch.wait_for()
        await page.wait_for_load_state("networkidle")  # догрузка перерисовывает экран
        red, green, white = [await row.evaluate(COLOR) for row in (lunch, salary, moved)]
        assert len({red, green, white}) == 3
        # Оплата с депозита — расход того же цвета, что обычная покупка.
        for number in ("11", "12"):
            paid = history.locator(f'.fin-entry[data-key="deposit:deposit_charge-{number}"]')
            assert (await paid.get_attribute("data-tone"), await paid.evaluate(COLOR)) == ("expense", red)
            assert (await paid.locator(".fin-value").inner_text()).startswith("− ")
        # Пополнение и списание банка — один перевод: минус и плюс стоят рядом, строки банка отдельно нет.
        topup = history.locator('.fin-entry[data-key="deposit:deposit_topup-1"]')
        assert await topup.locator(".fin-value").all_inner_texts() == ["− 140 VND", "+ 140 VND"]
        assert await topup.locator(".fin-label").all_inner_texts() == ["Пополнение депозита, операция № 1\nКарта банка", "Депозит Veranda"]
        assert (await topup.get_attribute("data-tone"), await topup.evaluate(COLOR)) == ("transfer", white)
        assert await topup.get_attribute("data-attention") is None
        assert "Перевод в кафе" not in await history.locator(".fin-entry strong").all_inner_texts()
        assert await moved.locator(".fin-value").all_inner_texts() == ["− 70 VND", "+ 70 VND"]
        # Перевод без второй стороны не белый и просит внимания.
        alone = history.locator('.fin-entry[data-key="deposit:deposit_topup-9"]')
        assert await alone.get_attribute("data-attention") == "" and await alone.get_attribute("data-tone") == "none"
        assert await alone.evaluate(COLOR) not in (red, green, white)
        assert "Вторая сторона перевода не найдена" in await alone.inner_text()
        # В строке только название, сумма, счёт и категория; служебное открывается нажатием.
        assert (await lunch.inner_text()).split("\n") == ["Обед", "Карта банка · Еда и кафе", "− 30 VND"]
        assert await lunch.get_attribute("data-attention") is None
        await lunch.locator("summary").first.click()
        opened = await lunch.inner_text()
        assert "В журнале" in opened and "Источник: Почта" in opened
        assert await lunch.get_by_role("button", name="Изменить запись", exact=True).is_visible()
        await topup.locator("summary").first.click()
        assert "Списание со счёта: Перевод в кафе" in await topup.inner_text()
        await history.get_by_label("Направление", exact=True).select_option("expense")
        assert sorted(await history.locator(".fin-entry strong").all_inner_texts()) == ["Veranda, чек № 11", "Veranda, чек № 12", "Обед"]
        assert await history.get_by_label("Направление", exact=True).locator("option").all_inner_texts() == [
            "Все операции", "Доход", "Расход", "Перевод", "Не подтверждено", "Отказы и предложения"]
        await browser.shot(page, f"synthetic-finance-row-{width}")
        assert await browser.no_sideways_scroll(page)
        assert not errors
    finally:
        await page.context.close()


async def test_calendar_counts_deposit_payments_as_spent(served, chromium, cafe):
    money.deposit(cafe, money.CASH)
    cafe.answers[poster.CHECKS]["response"] = [{**c, "date_close": str(int(datetime.now(UTC).timestamp() * 1000))}
                                                for c in cafe.answers[poster.CHECKS]["response"]]
    await poster_sync.tick()
    page, errors = await browser.open_console(chromium, served, 1280, "#finance")
    try:
        view = browser.window(page, "finance").locator(".fin-page")
        await view.get_by_role("button", name="Календарь", exact=True).click()
        spent = view.locator(".fin-month-totals").get_by_text("Расходы", exact=True).locator("..")
        await spent.get_by_text("140 VND", exact=False).wait_for()
        assert not errors
    finally:
        await page.context.close()


async def test_every_kind_of_row_has_one_colour_rule_and_a_marker_only_for_a_question(served, chromium):
    page, errors = await browser.open_console(chromium, served, 1280, "#finance")
    try:
        found = await page.evaluate("""async () => {
          const {historyRow} = await import('./static/js/views/finance-row.js');
          const base = {movement_day:"2026-01-07", day:"2026-01-07", amount:"5", currency:"USD", account:"Карта", title:"Строка"};
          const rows = {
            expense:{origin:"ledger", kind:"expense"}, income:{origin:"ledger", kind:"income"},
            refund:{origin:"ledger", kind:"refund"}, bill:{origin:"ledger", kind:"bill"},
            transfer:{origin:"ledger", kind:"transfer", target:"Вклад"},
            hold:{origin:"statement", kind:"expense", status:"hold"},
            hint:{origin:"statement", kind:"expense", status:"transfer_hint"},
            foreign:{origin:"statement", kind:"expense", status:"bank", outside_owner:true},
            declined:{origin:"candidate", kind:"expense", classification:"declined", needs_review:false},
            owed:{origin:"candidate", kind:"expense", classification:"bill", needs_review:false},
            asked:{origin:"candidate", kind:"expense", classification:"receipt", payer:"self", account_owner:"self"},
            second:{origin:"ledger", kind:"expense", ref:"a", pair:{counted:false, links:[]}},
            stranger:{origin:"deposit", kind:"deposit_topup", poster_direction:"unknown", sign:"", status:"cancelled",
              note:"Не ваша операция · нигде не учтена", review:"decided"},
            explained:{origin:"ledger", kind:"expense", confirmed:true, explanation:"Обед с командой",
              txs:[{id:1, at:"2026-01-07T05:00:00Z", status:"explained", explained_by:"owner", explanation:"Обед с командой", links:[]}]},
          };
          const out = {};
          for (const [name, row] of Object.entries(rows)) {
            const [node] = historyRow({...base, id:name, ...row}, {}, {open:""});
            const summary = node.querySelector("summary");
            out[name] = {tone:node.dataset.tone, marked:"attention" in node.dataset, value:[...summary.querySelectorAll(".fin-value")].map(n => n.textContent),
              second:summary.querySelector("small").textContent, warning:summary.querySelector(".fin-row-warning")?.textContent || "",
              text:node.textContent};
          }
          return out;
        }""")
        tones = {name: row["tone"] for name, row in found.items()}
        assert tones == {"expense": "expense", "income": "income", "refund": "income", "bill": "expense", "transfer": "transfer",
                         "hold": "none", "hint": "expense", "foreign": "expense", "declined": "none", "owed": "none", "asked": "expense",
                         "second": "none", "stranger": "none", "explained": "expense"}
        assert {name for name, row in found.items() if row["marked"]} == {"hint", "asked"}
        assert found["transfer"]["value"] == ["− 5 USD", "+ 5 USD"]
        assert (found["refund"]["value"], found["refund"]["second"]) == (["+ 5 USD"], "Карта · Возврат")
        assert found["hold"]["second"] == "Карта · Удержание, списание не подтверждено" and found["hold"]["value"] == ["5 USD"]
        assert found["declined"]["second"] == "Карта · Отклонено, деньги не списаны"
        assert found["owed"]["second"] == "Карта · Счёт к оплате, не расход"
        assert found["foreign"]["second"] == "Карта · Другой владелец"
        assert found["second"]["second"] == "Карта · уже посчитана в другой строке"
        assert found["stranger"]["second"] == "Карта · Не ваша операция · нигде не учтена"
        assert found["hint"]["warning"] == "Похоже на перевод, вторая сторона не найдена: пока считается расходом"
        assert found["asked"]["warning"] == "Требует подтверждения"
        assert found["explained"]["text"].count("Обед с командой") == 1  # объяснение не повторяется
        assert found["stranger"]["text"].count("Не ваша операция") == 1
        assert not errors
    finally:
        await page.context.close()


async def test_external_reimbursement_replaces_the_transfer_in_the_console(served, chromium, cafe):
    await poster_sync.tick()
    page, errors = await browser.open_console(chromium, served, 1280, "#finance")
    try:
        view = browser.window(page, "finance").locator(".fin-page")
        row = view.locator(f'.fin-entry[data-key="deposit:{kit.TOPUP}-1"]')
        await row.locator("summary").first.click()
        await row.get_by_role("button", name="Внешнее возмещение расходов", exact=True).click()
        await page.wait_for_function("""() => document.querySelector(
            '.fin-entry[data-key="deposit:deposit_topup-1"]')?.dataset.direction === 'income'""")
        assert await row.locator(".fin-pair-lines").count() == 0
        assert "свои наличные и банк не списываются" in await row.inner_text()
        await row.get_by_role("button", name="Из своих денег", exact=True).click()
        await page.wait_for_function("""() => document.querySelector(
            '.fin-entry[data-key="deposit:deposit_topup-1"]')?.dataset.direction === 'transfer'""")
        assert await row.locator(".fin-pair-lines").count() == 1
        assert not errors
    finally:
        await page.context.close()
