"""JSON API пульта (чтение) и отдача оболочки."""
from __future__ import annotations

from asyncio import to_thread
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, StreamingResponse
from vera_shared.db.engine import get_session
from vera_shared.office.name_book import executor_names
from vera_shared.timeutil import utc_naive_now

from dashboard.console import (
    agent_connectors,
    agent_prompts,
    assignments,
    deps,
    live,
    projects,
    prompt_proposals,
    server_developers,
    session,
)
from dashboard.console.activity import ActivityView, activity_view
from dashboard.console.agent_activity import AgentActivityView, agent_activity
from dashboard.console.agent_usage import agent_usage
from dashboard.console.agents_contracts import AgentsScreen
from dashboard.console.agents_screen import agents_screen
from dashboard.console.areas import Area
from dashboard.console.attention_summary import AttentionSummary, attention_summary
from dashboard.console.cloudflare_rum import AnalyticsError
from dashboard.console.contracts import (
    CompletedQueue,
    GuardsView,
    OwnerQuestions,
    QueueChanges,
    QueueView,
    SlaView,
    TaskCard,
)
from dashboard.console.desktop_gantt import DesktopGantt, Period, desktop_gantt
from dashboard.console.overview import overview
from dashboard.console.overview_contracts import Overview
from dashboard.console.owner_questions import owner_questions
from dashboard.console.pages import (
    SECURITY_HEADERS,
    STATIC_VERSION,
    login_page,
    shell_page,
)
from dashboard.console.ports import GuardStore
from dashboard.console.prompt_code_rules import code_rules
from dashboard.console.queue_changes import queue_changes
from dashboard.console.queue_search import search_view
from dashboard.console.queue_view import (
    board_view,
    completed_view,
    queue_view,
    task_card,
)
from dashboard.console.server_load import Period as LoadPeriod
from dashboard.console.server_load import ServerLoad, load_view
from dashboard.console.sites import DEFAULT_HOST, SiteAnalytics
from dashboard.console.sites_contracts import SitesView
from dashboard.console.sla import sla_view
from dashboard.console.stuck_view import StuckView, stuck_view
from dashboard.console.task_origin import task_origin
from dashboard.console.task_source import task_source

router = APIRouter()
api = APIRouter(prefix="/console/api", dependencies=[Depends(session.require_console)])
api.include_router(agent_connectors.router)
api.include_router(assignments.router)
api.include_router(projects.router)
api.include_router(prompt_proposals.router)
# nginx и прокси не должны копить поток: событие уходит в браузер сразу
STREAM_HEADERS = {"X-Accel-Buffering": "no", "Cache-Control": "no-store"}
UNAVAILABLE_PAGE = ("<!doctype html><html lang=ru><meta charset=utf-8><title>Пульт</title>"
                    '<meta name=viewport content="width=device-width, initial-scale=1">'
                    f"<link rel=stylesheet href=static/{STATIC_VERSION}/css/desk.css>"
                    f"<link rel=stylesheet href=static/{STATIC_VERSION}/css/glass.css><body class='signin dark'>"
                    "<main><p>Проверка входа сейчас недоступна. Обнови страницу через минуту.</p></main>")


@router.get("/console/", response_class=HTMLResponse)
async def console_index(request: Request) -> HTMLResponse:
    # отозванный вход — страница входа, а не оболочка, иначе API ответит 401 и страница зациклится
    try:
        signed_in = await session.active_session(request.cookies.get(session.CONSOLE_COOKIE)) is not None
    except session.SessionCheckUnavailable:
        return HTMLResponse(UNAVAILABLE_PAGE, status_code=503, headers=SECURITY_HEADERS)
    return HTMLResponse(shell_page() if signed_in else login_page(), headers=SECURITY_HEADERS)


@router.get("/console/people", include_in_schema=False)
async def retired_people_page() -> RedirectResponse:
    """Old address of the participants page. The console itself decides who may see the map."""
    return RedirectResponse(f"{session.console_base_url()}/#agents-live", status_code=303,
                            headers={"Cache-Control": "private, no-store", "Referrer-Policy": "no-referrer"})


@api.get("/server-load")
async def get_server_load(period: LoadPeriod = "day") -> ServerLoad:
    return await to_thread(load_view, period)


@api.get("/activity", response_model=ActivityView)
async def get_activity() -> ActivityView:
    return await activity_view()


@api.get("/names")
async def get_names() -> dict[str, str]:
    """Человеческие имена исполнителей по учётке, метке сессии или подписи в карточке."""
    async with get_session() as s:
        return await executor_names(s, utc_naive_now())


@api.get("/desktop/gantt", response_model=DesktopGantt)
async def get_desktop_gantt(period: Period = "day", offset: Annotated[int, Query(ge=0)] = 0) -> DesktopGantt:
    return await desktop_gantt(period, offset)


@api.get("/desktop/questions", response_model=OwnerQuestions)
async def get_owner_questions() -> OwnerQuestions:
    return await owner_questions()


@api.get("/desktop/attention", response_model=AttentionSummary)
async def get_attention_summary() -> AttentionSummary:
    return await attention_summary()


@api.get("/queue", response_model=QueueView)
async def get_queue(tab: str = "work", area: Area | None = None,
                    project: str | None = None) -> QueueView:
    return await queue_view(tab, area=area, project=project)


@api.get("/queue/changes", response_model=QueueChanges)
async def get_queue_changes(since: Annotated[int, Query(ge=0)], active_only: bool = False) -> QueueChanges:
    return await queue_changes(since, active_only=active_only)


@api.get("/queue/board", response_model=QueueView)
async def get_board_queue() -> QueueView:
    return await board_view()


@api.get("/queue/completed", response_model=CompletedQueue)
async def get_completed_queue(before: Annotated[str | None, Query(max_length=2048)] = None,
                              area: Area | None = None, project: Annotated[str, Query(max_length=128)] = "",
                              count_only: bool = False) -> CompletedQueue:
    try:
        return await completed_view(before, area=area or "", project=project, count_only=count_only)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@api.get("/queue/search", response_model=CompletedQueue)
async def search_queue(q: Annotated[str, Query(max_length=200)],
                       before: Annotated[str | None, Query(max_length=2048)] = None) -> CompletedQueue:
    try:
        return await search_view(q, before)
    except ValueError as exc:
        raise HTTPException(422, "Некорректный запрос или курсор поиска") from exc


@api.get("/tasks/{room}/{task_id}", response_model=TaskCard)
async def get_task(room: str, task_id: str) -> TaskCard:
    card = await task_card(room, task_id)
    if card is None:
        raise HTTPException(404, "задача не найдена")
    return card


api.add_api_route("/tasks/{room}/{task_id}/source", task_source, methods=["GET"])
api.add_api_route("/tasks/{room}/{task_id}/origin", task_origin, methods=["GET"])


@api.get("/sla", response_model=SlaView)
async def get_sla(days: Annotated[int, Query(ge=1, le=90)] = 7) -> SlaView:
    return await sla_view(days)


@api.get("/guards", response_model=GuardsView)
async def get_guards(store: Annotated[GuardStore, Depends(deps.guard_store)],
                     before: Annotated[int | None, Query(ge=1, lt=2**63)] = None) -> GuardsView:
    return await store.view(before)


@api.get("/sites", response_model=SitesView)
async def get_sites(
        analytics: Annotated[SiteAnalytics, Depends(deps.site_analytics)],
        host: Annotated[str, Query(max_length=253, pattern=r"^[a-z0-9.-]+$")] = DEFAULT_HOST,
        days: Annotated[int, Query(ge=1, le=30)] = 7) -> SitesView:
    try:
        return await analytics.report(host, days)
    except AnalyticsError as e:
        raise HTTPException(502, str(e)) from e


@api.get("/agent-usage")
async def get_agent_usage(days: Annotated[int, Query(ge=1, le=30)] = 7,
                          offset_minutes: Annotated[int, Query(ge=-720, le=840)] = 0):
    return await agent_usage(days, offset_minutes)


api.add_api_route("/agents/roles", agent_prompts.roles, methods=["GET"])
api.add_api_route("/agents/roles", agent_prompts.save_role, methods=["POST"], dependencies=agent_prompts.WRITE)
api.add_api_route("/agents/prompts", agent_prompts.prompts, methods=["GET"])
api.add_api_route("/agents/prompts", agent_prompts.save, methods=["POST"], dependencies=agent_prompts.WRITE)
api.add_api_route("/agents/prompts/compare", agent_prompts.compare, methods=["GET"])
api.add_api_route("/agents/prompts/choice", agent_prompts.choose, methods=["POST"], dependencies=agent_prompts.WRITE)
api.add_api_route("/agents/prompts/code-rules", code_rules, methods=["GET"])
api.add_api_route("/agents/developers", server_developers.developers, methods=["GET"])
api.add_api_route("/agents/developers/sample", server_developers.sample, methods=["GET"])
api.add_api_route("/agents/developers", server_developers.save, methods=["POST"], dependencies=server_developers.WRITE)
api.add_api_route("/agents/developers/reserve", server_developers.save_reserve, methods=["POST"], dependencies=server_developers.WRITE)


@api.get("/agents", response_model=AgentsScreen)
async def get_agents(desk: bool = False) -> AgentsScreen:
    return await agents_screen(desk)


@api.get("/agents/activity", response_model=AgentActivityView)
async def get_agent_activity() -> AgentActivityView:
    return await agent_activity()


@api.get("/overview", response_model=Overview)
async def get_overview(desk: bool = False) -> Overview:
    return await overview(desk)


@api.get("/stuck", response_model=StuckView)
async def get_stuck() -> StuckView:
    return await stuck_view()


@api.get("/stream", response_class=StreamingResponse)
async def get_stream(request: Request,
                     after: Annotated[str | None, Query(max_length=20)] = None) -> StreamingResponse:
    cursor = live.parse_cursor(request.headers.get("last-event-id") or after)
    async def allowed() -> bool:
        # проверка недоступна — поток закрывается: данные без проверки входа не отдаём
        try:
            return await session.active_session(request.cookies.get(session.CONSOLE_COOKIE)) is not None
        except session.SessionCheckUnavailable:
            return False

    return StreamingResponse(live.change_stream(cursor, request.is_disconnected, allowed),
                             media_type="text/event-stream", headers=STREAM_HEADERS)
