"""Отчёт пилота правил: охват истории по источникам, итоги запусков и точность. Только чтение и только числа."""
from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import text

from vera_shared.db.engine import get_session
from vera_shared.knowledge.accounts import load_accounts
from vera_shared.knowledge.events_view import WITHDRAWN_STATUSES, scope_account
from vera_shared.knowledge.extraction import RULE, UNMARKED_RULE
from vera_shared.knowledge.facts_pass_repo import Run, last_run

# Не взятое в `knowledge_events` (архив не дочитан, источник был закрыт) проход не видит: это тоже граница охвата.
_COVERAGE = """
SELECT e.source, e.account, e.metadata->>'board_id', count(*), count(k.event_key),
       count(*) FILTER (WHERE k.facts_rule = :rule AND k.facts_seq = k.seq),
       min(e.occurred_at) FILTER (WHERE k.facts_rule = :rule AND k.facts_seq = k.seq),
       max(e.occurred_at) FILTER (WHERE k.facts_rule = :rule AND k.facts_seq = k.seq)
FROM events e LEFT JOIN knowledge_events k ON k.event_row_id = e.id AND NOT k.retracted
WHERE e.triage_status <> ALL(CAST(:withdrawn AS varchar[])) GROUP BY 1, 2, 3"""
# Каждый факт считается один раз: последнее состояние и последнее решение человека.
_FACTS = """
WITH mine AS (SELECT DISTINCT fact_id FROM knowledge_facts WHERE rule IN (:rule, :unmarked)),
seen AS (SELECT DISTINCT ON (f.fact_id) f.fact_id, f.verdict FROM knowledge_facts f JOIN mine USING (fact_id)
         WHERE f.verdict IS NOT NULL AND f.rule IN (:rule, :unmarked) ORDER BY f.fact_id, f.version DESC)
SELECT f.status, seen.verdict, count(*) FROM knowledge_facts f JOIN mine USING (fact_id)
LEFT JOIN seen USING (fact_id) WHERE f.current GROUP BY 1, 2"""
_RUNS = ("SELECT count(*) FILTER (WHERE undone_at IS NULL), count(*) FILTER (WHERE undone_at IS NOT NULL)"
         " FROM knowledge_fact_runs WHERE rule = :rule")


@dataclass
class Coverage:
    """События одного вида источника: всего, учтено очередью, разобрано правилом и сколько закрыто сейчас."""
    events: int = 0
    known: int = 0
    examined: int = 0
    closed: int = 0
    oldest: datetime | None = None
    newest: datetime | None = None


@dataclass(frozen=True)
class PilotReport:
    rule: str
    coverage: dict[str, Coverage]
    statuses: Counter[str] = field(default_factory=Counter)
    verdicts: Counter[str] = field(default_factory=Counter)
    runs: int = 0
    undone: int = 0
    last: Run | None = None

    @property
    def candidates(self) -> int:
        return self.statuses.total()

    @property
    def reviewed(self) -> int:
        return self.verdicts.total()

    @property
    def precision(self) -> float | None:
        """Доля подтверждённых среди тех, о ком человек решил. Без решений точность неизвестна, а не равна нулю."""
        return self.verdicts["confirmed"] / self.reviewed if self.reviewed else None


async def read_report() -> PilotReport:
    params = {"rule": RULE, "unmarked": UNMARKED_RULE}
    async with get_session() as s:
        await s.execute(text("SET TRANSACTION READ ONLY"))
        is_open = (await load_accounts(s)).is_open
        coverage: dict[str, Coverage] = {}
        for source, account, board, events, known, examined, oldest, newest in await s.execute(
                text(_COVERAGE), {**params, "withdrawn": sorted(WITHDRAWN_STATUSES)}):
            part = coverage.setdefault(source, Coverage())
            part.events, part.known, part.examined = part.events + events, part.known + known, part.examined + examined
            part.closed += 0 if is_open(source, scope_account(source, account, board)) else events
            part.oldest = min(filter(None, (part.oldest, oldest)), default=None)
            part.newest = max(filter(None, (part.newest, newest)), default=None)
        statuses, verdicts = Counter[str](), Counter[str]()
        for status, verdict, count in await s.execute(text(_FACTS), params):
            statuses[status] += count
            if verdict:
                verdicts[verdict] += count
        runs, undone = (await s.execute(text(_RUNS), params)).one()
        return PilotReport(RULE, coverage, statuses, verdicts, runs, undone, await last_run(s))


_OUTCOMES = {"facts": "дали кандидатов", "empty": "без решений и ответов", "noise": "шум", "review": "на проверку отсева",
             "personal": "личные", "code": "с кодом входа",
             "model": "уже разобраны моделью", "closed": "источник закрыт или разбор не закончен",
             "changed": "изменились", "gone": "скрыты или удалены", "no_question": "ответ без видимого вопроса"}


def format_run(run: Run) -> str:
    parts = [f"{label} {run.counts[key]}" for key, label in _OUTCOMES.items() if run.counts[key]]
    end = "история кончилась, следующий начнёт сверху" if run.next_id == 0 else f"дальше с события {run.next_id}"
    return (f"Запуск {run.id}: событий {run.counts['events']} из {run.asked}, с {run.from_id}, {end}."
            f" Кандидатов {run.counts['candidates']}. {', '.join(parts) or 'разбирать нечего'}.")


def _days(part: Coverage) -> str:
    return f", с {part.oldest:%d.%m.%Y} по {part.newest:%d.%m.%Y}" if part.oldest and part.newest else ""


def _sources(coverage: dict[str, Coverage]) -> Iterable[str]:
    for source, part in sorted(coverage.items()):
        yield (f"  {source}: разобрано {part.examined} из {part.events}{_days(part)}; учтено очередью {part.known},"
               f" в закрытых источниках {part.closed}")


def format_report(report: PilotReport) -> str:
    waiting = report.statuses["proposed"] + report.statuses["disputed"]
    withdrawn = report.statuses["superseded"] + report.statuses["retracted"]
    lines = [f"Правило {report.rule}. Запусков {report.runs}, отменено {report.undone}.",
             f"Разобрано событий: {sum(part.examined for part in report.coverage.values())}. По источникам:",
             *_sources(report.coverage),
             f"Кандидатов всего {report.candidates}: ждут {waiting}, подтверждено {report.verdicts['confirmed']},"
             f" отклонено {report.verdicts['rejected']}, снято {withdrawn}."]
    if report.precision is None:
        lines.append("Точность: решений ещё нет, считать не из чего.")
    else:
        lines.append(f"Точность: {report.precision:.0%} = {report.verdicts['confirmed']} подтверждённых"
                     f" из {report.reviewed} решённых; решено {report.reviewed} из {report.candidates}.")
    if report.last:
        lines.append(format_run(report.last))
    return "\n".join(lines)
