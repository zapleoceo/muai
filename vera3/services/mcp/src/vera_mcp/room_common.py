"""Общие типы аргументов и проверка комнаты для MCP-инструментов комнаты агентов."""
from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    ValidatorFunctionWrapHandler,
    WrapValidator,
)
from vera_shared.office.decision_kind import GUIDE, Kind
from vera_shared.room.task_refs import MAX_REFS, InvalidRefs, validate_refs
from vera_shared.text_limits import MAX_TEXT_CHARS

from vera_mcp.auth import allowed_rooms
from vera_mcp.room_oauth import configured_agents

Room = Annotated[str, Field(pattern=r"^[a-z0-9_-]{1,64}$")]
Ident = Annotated[str, Field(min_length=1, max_length=128)]
Agent = Annotated[str, Field(min_length=1, max_length=64)]
Consumer = Annotated[str, Field(pattern=r"^[a-z0-9_.-]{1,64}$")]
Project = Annotated[str, Field(pattern=r"^[A-Za-z0-9_.-]{1,64}$")]
Paths = Annotated[list[Annotated[str, Field(max_length=500)]], Field(max_length=50)]
# handle экземпляра из room_instance_hello; без него — старый режим аренды (legacy)
Instance = Annotated[str | None, Field(max_length=200)]
# сколько карточек исполнитель готов взять сразу; больше своего предела сервер не даёт
Batch = Annotated[int | None, Field(ge=1, le=100)]
# имя, которое владелец дал исполнителю; пульт показывает его вместо составного
DisplayName = Annotated[str | None, Field(max_length=128)]



class WaitCi(BaseModel):
    """Задание основного CI проекта на PR, которое ждёт карточка. SHA сервер берёт из GitHub, head_sha только сверяется."""
    model_config = ConfigDict(extra="forbid")
    repo: Literal["muai", "AIbroker", "sniffer"]
    pr: Annotated[int, Field(ge=1)]
    check: Annotated[str, Field(min_length=1, max_length=200)]
    head_sha: Annotated[str | None, Field(pattern=r"^[0-9a-fA-F]{40}$")] = None


def _explain_refs(value: Any, handler: ValidatorFunctionWrapHandler) -> Any:
    """Отказ по форме приходит раньше инструмента: отдаём ту же причину, что и комната."""
    try:
        return handler(value)
    except ValidationError:
        try:
            validate_refs(value)
        except InvalidRefs as exc:
            raise ValueError(f"invalid_refs: {exc}") from exc
        raise


#: Вид решения: кто отвечает на вопрос
Matter = Annotated[Kind | None, Field(description=f"Вид решения: {GUIDE}. На work отвечают агенты, на остальные владелец")]
Refs = Annotated[list[dict[str, Any]] | None, Field(max_length=MAX_REFS), WrapValidator(_explain_refs)]
#: Шаги большой работы внутри карточки: список целиком и номер шага для отметки (счёт с единицы)
Steps = Annotated[list[dict[str, Any] | str] | None, Field(
    description="Шаги большой работы, список заменяется целиком: [{text, done?, ref?: ссылка на PR}] или строки")]
#: Связи «связана» и «дубль»; «блокирует» передают в depends_on
Links = Annotated[list[dict[str, str]] | None, Field(
    description="Связи, список заменяется целиком: [{task_id, kind: related|duplicate}]. Что блокирует карточку, пиши в depends_on")]
StepDone = Annotated[int | None, Field(ge=1, description="Номер шага, который сделан, счёт с единицы")]
MAX_BODY_CHARS = MAX_TEXT_CHARS
DEFAULT_LEASE_S = 900
MAX_LEASE_S = 4 * 3600


def _room(room: str) -> str:
    if room not in allowed_rooms():
        raise ValueError(f"room {room!r} is not open to room tokens")
    return room


def check_session(me: str, session: str | None) -> str | None:
    """Метка сессии не может совпасть с именем другого агента или занять dispatcher: у vera."""
    if session is None or session == me:
        return session
    if session in configured_agents() or (session.startswith("dispatcher:") and me != "vera"):
        raise ValueError("session label is reserved for another agent")
    return session
