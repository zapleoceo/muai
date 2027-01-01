"""Экран «Агенты»: расчёты без DOM из agents-screen-data.js (docs/console-agents-screen.md)."""
from __future__ import annotations

import pytest
import test_console_browser as browser

served = browser.served
chromium = browser.chromium
pytestmark = pytest.mark.asyncio


async def test_calculations_without_dom(served, chromium) -> None:
    page, errors = await browser.open_console(chromium, served, 1280)
    try:
        found = await page.evaluate("""async () => {
          const data = await import('./static/js/views/agents-screen-data.js');
          const {ago, accountTitle, backlogFacts, brokerChain, modelEvidence, roster} = data;
          const queues = [{name: 'agent.dispatcher', active_version: 2, versions: [
            {version: 1, steps: [{provider: 'old'}]},
            {version: 2, steps: [{provider: 'claude', model: 'sonnet', tier: 'paid'},
                                 {provider: 'groq', tier: 'free'}, {provider: 'x', tier: 'other'}, {model: 'нет'}]}]}];
          const person = (reference, name, more = {}) => ({online: true, confirmed: true,
            registration_reference: reference, name, ...more});
          const people = roster({accounts: [], generated_at: '2026-12-26T12:00:00', pulseReceivedAt: 0, people: [
            person('r-2', 'Бета', {state: 'busy', tasks: [{room: 'main', task_id: 't-1', title: 'Т'}]}),
            person('r-1', 'Альфа'), person('r-3', 'Двойник'), person('r-3', 'Двойник 2'),
            person('r-4', 'Вне сети', {online: false})]});
          return {
            chain: brokerChain(queues, 'agent.dispatcher'),
            chainMissing: [brokerChain(null, 'a'), brokerChain(queues, 'other'),
              brokerChain([{name: 'a', active_version: null, versions: []}], 'a')],
            asked: modelEvidence({model: 'claude-sonnet'}),
            none: modelEvidence({}),
            same: modelEvidence({model: 'anthropic/claude-sonnet', model_served: 'claude-sonnet'}, ' · t'),
            other: modelEvidence({model: 'gpt-5', model_served: 'claude-sonnet'}),
            title: [accountTitle({label: 'a@b.c', provider: 'claude', plan: 'max'}),
              accountTitle({broker_account: 'pool-1'}), accountTitle(null)],
            ago: [ago(null, 0), ago('2026-12-26T11:50:00', Date.parse('2026-12-26T12:00:00Z'))],
            backlogEmpty: backlogFacts(null),
            backlog: backlogFacts({at: '2026-12-26T11:00:00', done: 3, total: 5, unknown: 2, asked: 1, left: 2,
              reasons: {new: 1, strange: 1}, result: {reviewed: 3}, rules_version: 'v7',
              events: {total: 5,done: 2,waiting_owner: 0,left: 3,reviewer_outcomes: {candidate: 1,unresolved: 1,verified_already_recorded: 1}}}).map(([k, v]) => [k, v]),
            people: people.map(p => [p.label, p.status, p.cards_in_work ?? null, p.presence]),
          };
        }""")
        assert found["chain"] == ["claude · sonnet · paid", "groq · free", "x"]
        assert found["chainMissing"] == [None, None, None]
        assert found["asked"] == ["Запрошенная модель", "claude-sonnet · провайдер не подтвердил модель ответа"]
        assert found["none"] is None
        assert found["same"] == ["Модель ответа", "claude-sonnet · t"]
        assert found["other"] == ["Модель ответа", "claude-sonnet · запрошена gpt-5"]
        assert found["title"] == ["a@b.c · claude · max", "Брокер · pool-1", ""]
        assert [text.replace("\u00a0", " ") for text in found["ago"]] == ["нет отчёта", "10 мин назад"]
        assert found["backlogEmpty"] == []
        backlog = dict(found["backlog"])
        assert backlog["Объяснено операций"] == "3 из 5"
        assert backlog["Проверено, объяснения нет"] == "2 · ждут вашего ответа: 1 · вы решили не отвечать: 1"
        assert backlog["Осталось"] == "2 · ещё не разбирались: 1, strange: 1"
        assert backlog["Последний проход очереди"].endswith(" · разобрано моделью: 3")
        assert backlog["Версия правил"] == "v7"
        assert backlog["Сверка DOT/Duet"] == "кандидат, не подтверждён: 1, не хватает доказательства: 1, уже учтено (подтверждено): 1"
        assert "решено 2 из 5" in backlog["Финансовые события"]
        # Сессия с неоднозначной регистрацией и сессия не на связи в список не попадают.
        assert found["people"] == [["Альфа", "instance_only", None, "working"], ["Бета", "busy", 1, "working"]]
        assert errors == []
    finally:
        await page.context.close()
