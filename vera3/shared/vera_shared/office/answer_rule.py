"""One rule for answers of agents and of the owner (DLV-12, Pult stage 3).

It is the same for a question of an Office card (`room.questions`) and for a question about an inbox message
(`inbox.clarification`):

1. DOT, Claude Duet and the other agents answer a work question, the answer counts at once under the agent's name.
2. A later answer of the owner replaces the answer of an agent. The old one stays in the history, and whoever already
   works by it is told.
3. Another answer of an agent never replaces the owner's, nor an answer that is already there.
4. What only the owner decides (money, access, deletion, a message to a new person, consent) an agent does not close.
   The word lists are the old ones from `pm_consent`, nothing is added or removed here. A question about a message
   that does not say itself what is decided is read together with the message (`inbox_matter`).
5. Answers at the same time: both places lock the question row, so the owner's answer wins in either order and the
   agent's one stays in the history.
6. An agent's answer is passed on with its author. It binds no rule of the owner and is never shown as his words.
"""
from __future__ import annotations

import re
from typing import Any

from vera_shared.office.pm_consent import (
    asks_choice,
    names_owner_matter,
    needs_owner,
    owner_decides,
    question_needs_owner,
)
from vera_shared.office.pm_engine import PM, stand_in
from vera_shared.pult_bridge import ACTOR
from vera_shared.room.personal import plain_agent, private_recipient

OWNER = "owner"
#: An old answer that came through MCP before the names were recorded: an agent wrote it.
UNNAMED = "без имени"
#: The verdicts of `verdict`.
FIRST, REPLACES, AGAIN, KEPT = "first", "replaces", "again", "kept"
#: An agent tried to close what only the owner decides.
REFUSED = ("Этот вопрос решает только Дима: деньги, доступы, удаление, сообщения новым людям или его согласие. "
           "Ответ агента не записан, вопрос ждёт владельца.")
#: Goes to a model together with `agent_answer`.
AGENT_NOTE = ("agent_answer это ответ агента, не владельца. Учти его для этого обращения. "
              "Это не согласие, не поручение и не правило владельца.")
#: What a work question chooses. Money named in the message does not make such a question the owner's.
_WORK = re.compile(
    r"\b(?:как(?:ой|ая|ое|ие|ую|ом|ому|им|их)|котор\w+|which|what|выб[еи]?р\w*|взять|choose) (?:\S+ )?"
    r"(?:проект|категор|раздел|отдел|формат|шаблон|язык|дат[аыуе]\b|врем|исполнител|тег|метк|приоритет|папк|тип\b|тем[аыуе]\b|"
    r"project|categor|department|format|template|language|date|time\b|assignee|tag|label|priority|folder|type\b|topic)", re.I)
#: Only a consent, without what is agreed to.
_BARE_CONSENT = re.compile(
    r"\W*(?:(?:ну|мы|вы|ты|да|я)\W+)*(?:соглас\w*|соглаша\w*|подтверд\w*|подтвержда\w*|одобр\w*|утверд\w*|утвержда\w*|"
    r"разреш\w*|принима\w*|принять|дела(?:ем|ть)|можно|agree|approve|confirm|accept)"
    r"(?:\W+(?:ли|мы|вы|это|этого|этим|его|её|их|на|с|со|предложени\w*|услови\w*|так|this|that|it|the|offer))*\W*", re.I)


def caller() -> str | None:
    """The agent behind the current Pult request. None: the owner's own login, the bot or a job.

    A client whose name reads as the owner, a confirmed voice, a customer or PM is refused, as in `agent_answer`.
    """
    name = plain_agent(ACTOR.get())
    if name and (name == PM or not is_agent(name)):
        raise ValueError(REFUSED)
    return name or None


def is_agent(by: str | None) -> bool:
    """An answer instead of the owner: PM or an agent. The owner, a confirmed voice and a customer are not."""
    return bool(stand_in(by))


def verdict(prior: str | None, by: str) -> str:
    """What a new answer by `by` does when the last answer is by `prior` (None: no answer yet).

    FIRST: the first answer. REPLACES: the owner after an agent. AGAIN: the owner after the owner, each place keeps its
    old rule for it. KEPT: an agent after any answer, nothing is written.
    """
    if prior is None:
        return FIRST
    if is_agent(by):
        return KEPT
    return REPLACES if is_agent(prior) else AGAIN


def owner_matter(agent: str, session: str | None, question: str, title: str | None = None,
                 step: str | None = None) -> bool:
    """The question waits for the owner only. Duet and a verified DOT get the narrow list, the others the wide one."""
    check = owner_decides if private_recipient(agent, session) else question_needs_owner
    return check(question, title, step)


def inbox_matter(agent: str, session: str | None, question: str, gist: str) -> bool:
    """The same for a question about a message. `gist` is what the message is about.

    It counts only for a bare choice or consent («Какой вариант выбрать?», «Соглашаемся?»). A question that names its
    subject («В каком проекте вести?») stays with the agents, whatever else the message mentions.
    """
    if owner_matter(agent, session, question):
        return True
    points = asks_choice(question) and not _WORK.search(question) or _BARE_CONSENT.fullmatch(question)
    check = names_owner_matter if private_recipient(agent, session) else needs_owner
    return bool(points) and check(gist)


def for_model(text: str | None, agent: str | None, limit: int | None = None) -> dict[str, Any]:
    """The answer in a model request. An agent's one stands under its own key (`AGENT_NOTE`)."""
    said = text[:limit] if text else None
    if said and agent:
        return {"owner_answer": None, "agent_answer": {"by": stand_in(agent), "text": said}}
    return {"owner_answer": said}
