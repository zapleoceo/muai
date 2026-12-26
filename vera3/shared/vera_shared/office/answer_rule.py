"""One rule for answers of agents and of the owner (DLV-12, Pult stage 3).

It is the same for a question of an Office card (`room.questions`) and for a question about an inbox message
(`inbox.clarification`):

1. DOT, Claude Duet and the other agents answer a work question, the answer counts at once under the agent's name.
2. A later answer of the owner replaces the answer of an agent. The old one stays in the history, and whoever already
   works by it is told.
3. Another answer of an agent never replaces the owner's, nor an answer that is already there.
4. What only the owner decides (money, access, deletion, a message to a new person, consent) an agent does not close.
   The word lists are the old ones from `pm_consent`, nothing is added or removed here.
5. Answers at the same time: both places lock the question row, so the owner's answer wins in either order and the
   agent's one stays in the history.
"""
from __future__ import annotations

from vera_shared.office.pm_consent import owner_decides, question_needs_owner
from vera_shared.office.pm_engine import stand_in
from vera_shared.pult_bridge import ACTOR
from vera_shared.room.personal import plain_agent, private_recipient

OWNER = "owner"
#: The verdicts of `verdict`.
FIRST, REPLACES, AGAIN, KEPT = "first", "replaces", "again", "kept"
#: An agent tried to close what only the owner decides.
REFUSED = ("Этот вопрос решает только Дима: деньги, доступы, удаление, сообщения новым людям или его согласие. "
           "Ответ агента не записан, вопрос ждёт владельца.")


def caller() -> str | None:
    """The agent behind the current Pult request. None: the owner's own login, the bot or a job."""
    return plain_agent(ACTOR.get()) or None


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
