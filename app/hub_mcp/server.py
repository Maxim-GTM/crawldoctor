"""CrawlDoctor's MCP server, used by Claude through GTM Hub (hub slug crawldoctor, prefix crawl, /api/mcp).

Each tool calls the functions the dashboard's API routes call (app/api/analytics.py, app/api/admin.py),
with the same checks: admin-only stays admin-only, by the hub member's role. They run apart from website
tracking (runtime.py). What each screen does and which tool does it, or why none does: README "Claude (MCP)".
"""
from __future__ import annotations

import asyncio
import functools
import json
import threading
from datetime import datetime, timedelta, timezone
from typing import Annotated, Any, Awaitable, Callable, Literal, Optional

import structlog
from mcp.server import MCPServer
from mcp.types import CallToolResult, TextContent
from pydantic import Field, ValidationError
from sqlalchemy import func
from sqlalchemy.exc import DBAPIError, TimeoutError as PoolTimeout

from app.config import settings
from app.hub_mcp import ask, exports
from app.hub_mcp.gtm_mcp import HubMcp, HubMember, current_member, rule
from app.hub_mcp.privacy import mask_row, mask_rows
from app.hub_mcp.runtime import Busy, Refused, db_session, in_slot
from app.services import hub as hub_sso

logger = structlog.get_logger()

INSTRUCTIONS = """CrawlDoctor (crawldoctor-app.agitracker.io): first-party analytics for getmaxim.ai and getbifrost.ai. It tells people from AI crawlers, search engines and other bots, follows each person (a client ID) across sessions and both sites, and records the forms they submit (leads).

Periods. Every report takes days (as the screens' "Last N days": from N days ago to today) or start and end (YYYY-MM-DD). Days are UTC, as on the screens. A report called without a period returns a question instead of data: put it to the user unless their request already says or implies the period; if they leave it to you, choose and say what you chose.

Which tool:
- overview: page views, unique visitors, humans and bots, conversions, with the change on the period before; top sources and campaigns; daily trend on request.
- top_pages, channels (where people come from), ai_referrals (ChatGPT, Perplexity, Claude, Gemini, Copilot), companies (organisations behind human visits, from IP lookups), tracking_health (when each site last sent data).
- list_activity: sessions, people, or the live event stream. list_journeys: first touch to conversion. list_leads: form submissions.
- get_visitor: one person (client ID) or one session, in full: their timeline, attribution and everything they typed into forms.
- funnels: conversion steps, time between them, and who reached or dropped off at a step. edit_funnel changes them.
- export: a CSV of leads, journeys, visits or events, as the screens export them, by a download link.

People. Lists mask names and emails and leave out form answers; get_visitor shows a person in full. Use the details for the task at hand only.

Numbers. Page views count every page load. Visitors are client IDs (a session when there is none). Conversions are people who submitted a real form (search boxes and analytics posts don't count). Lists are paged: say when there are more.

Funnels are each member's own, as on the Funnels screen. Before edit_funnel, ask the user which funnel and its steps (ask_first with topic edit_funnel gives the questions with real options); it refuses until you send decidedBy. Remove a funnel only when asked: the answer keeps its definition so it can be added back.

Admins only: maintenance rebuilds lead and journey summaries, or looks up more visitor IPs with the IP lookup service (it uses the day's lookups). Call it with dryRun first to see what it would do; the hub then asks the user to confirm.

Not here, on purpose: deleting visit data, sign-in, API keys, and the install snippet (the Install tracking screen).

Reports run a few at a time beside website tracking. If one answers busy, wait a minute and retry; if one took too long, narrow the period or add filters."""

mcp_server = MCPServer("crawldoctor", instructions=INSTRUCTIONS)
hub = HubMcp(mcp_server, app=settings.hub_app_slug, hub_url=hub_sso.hub_internal_url())

BUSY = "CrawlDoctor is answering other Claude calls right now (they run a few at a time, beside website tracking). Try again in a minute."
SLOW = f"That took longer than {settings.mcp_statement_timeout_ms // 1000} seconds and was stopped. Narrow the period or add filters."

# ── Results ───────────────────────────────────────────────────────────────────


def _json(data: Any) -> str:
    return json.dumps(data, separators=(",", ":"), default=str, ensure_ascii=False)


def answer(message: str, data: Any = None) -> CallToolResult:
    text = message if data is None else f"{message}\n{_json(data)}"
    return CallToolResult(content=[TextContent(type="text", text=text)])


def failure(message: str, data: Any = None) -> CallToolResult:
    text = message if data is None else f"{message}\n{_json(data)}"
    return CallToolResult(content=[TextContent(type="text", text=text)], is_error=True)


def _timed_out(err: BaseException) -> bool:
    text = str(err).lower()
    return "statement timeout" in text or "canceling statement" in text or "querycanceled" in type(err).__name__.lower()


def tool(level: str, title: str, **extra: Any) -> Callable[[Callable[..., Awaitable[Any]]], Callable[..., Awaitable[Any]]]:
    """Registers a tool with the hub, turning refusals, a full queue and timeouts into answers Claude can act on."""

    def register(fn: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
        @functools.wraps(fn)
        async def guarded(*args: Any, **kwargs: Any) -> Any:
            try:
                return await fn(*args, **kwargs)
            except Refused as err:
                return failure(str(err))
            except Busy:
                return failure(BUSY)
            except PoolTimeout:
                return failure(BUSY)
            except DBAPIError as err:
                if _timed_out(err):
                    return failure(SLOW)
                logger.error("Claude tool failed in the database", tool=fn.__name__, error=type(err.orig).__name__ if err.orig else type(err).__name__)
                return failure("CrawlDoctor's database refused that call. It was logged.")
            except Exception as err:
                logger.exception("Claude tool failed", tool=fn.__name__, error=type(err).__name__)
                return failure("CrawlDoctor couldn't answer that because of an internal error. It was logged.")

        hub.tool(level=level, title=title, structured_output=False, **extra)(guarded)  # type: ignore[arg-type]
        return fn

    return register


async def run(work: Callable[[Any], Any], write: bool = False) -> Any:
    """work(db) in one of Claude's slots, on Claude's own connections."""

    def go() -> Any:
        with db_session(write=write) as db:
            return work(db)

    return await in_slot(go)


def checked(data: Any) -> Any:
    """The services answer some failures as {"error": ...}; a timeout among them is the caller's to fix."""
    if isinstance(data, dict) and data.get("error"):
        if _timed_out(Exception(str(data["error"]))):
            raise Refused(SLOW)
        logger.error("Claude report failed", error=str(data["error"])[:200])
        raise Refused("CrawlDoctor couldn't build that report. It was logged.")
    return data


def _services():
    from app.api.analytics import analytics_service, reports_service

    return analytics_service, reports_service


def need_period(days: Optional[int], start: Optional[str], end: Optional[str]) -> ask.Period:
    p = ask.period(start, end, days)
    if p is None:
        raise _Ask([ask.period_question()])
    return p


class _Ask(Exception):
    def __init__(self, questions: list[dict[str, Any]], note: str = "Nothing was read.") -> None:
        self.questions, self.note = questions, note


def asks(fn: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
    """A tool that may answer with questions instead (a missing period or funnel)."""

    @functools.wraps(fn)
    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return await fn(*args, **kwargs)
        except _Ask as q:
            return answer("A choice for the user first.", ask.asking(q.questions, q.note))

    return wrapper


Days = Annotated[Optional[int], Field(description="Last N days, as the screens' presets (0 = today).", ge=0, le=400)]
Start = Annotated[Optional[str], Field(description="First day, YYYY-MM-DD (UTC).")]
End = Annotated[Optional[str], Field(description="Last day, YYYY-MM-DD; today if left out.")]
Limit = Annotated[int, Field(ge=1, le=100)]
Offset = Annotated[int, Field(ge=0)]


def paged(rows: list[Any], total: Optional[int], limit: int, offset: int) -> dict[str, Any]:
    out: dict[str, Any] = {"shown": len(rows), "offset": offset}
    if total is not None:
        out["total"] = total
        out["more"] = offset + len(rows) < total
    return out


# ── Ask first ─────────────────────────────────────────────────────────────────


def member_user(db: Any, member: HubMember) -> Any:
    """The member's CrawlDoctor account, as their hub sign-in made it (None until they first use the app)."""
    from app.models.user import User

    user = db.query(User).filter(User.hub_user_id == member.id).first()
    if user is None:
        user = db.query(User).filter(func.lower(User.email) == member.email.strip().lower()).first()
    return user if user is not None and user.is_active else None


def member_funnels(db: Any, member: HubMember) -> dict[str, Any]:
    analytics_service, _ = _services()
    user = member_user(db, member)
    from app.services.analytics import DEFAULT_FUNNEL_CONFIG

    return analytics_service.get_funnel_config(db, user.id) if user else DEFAULT_FUNNEL_CONFIG


def goal_paths(db: Any) -> list[dict[str, Any]]:
    _, reports_service = _services()
    since = datetime.now(timezone.utc) - timedelta(days=90)
    return reports_service.facet(db, "leads.captured_path", since, None, limit=5).get("values", [])


@tool("read", "Questions to ask first")
async def ask_first(topic: Annotated[Literal["report", "funnel", "edit_funnel", "maintenance"], Field(description="What you are about to do.")]) -> CallToolResult:
    """The choices that are the user's to make before a report, a funnel look-up, a funnel change or maintenance, with their real options. Put them to the user in one go, skipping what their request already answered."""
    member = current_member()

    def work(db: Any) -> list[dict[str, Any]]:
        if topic == "report":
            return [ask.period_question()]
        if topic == "maintenance":
            return [{
                "id": "maintenance", "header": "Maintenance", "question": "What should be run?",
                "options": [
                    {"label": "Rebuild 30 days", "description": "Recompute lead and journey summaries for people who submitted a form in the last 30 days (the Overview's menu).", "set": {"action": "rebuild_summaries", "days": 30}},
                    {"label": "Rebuild 90 days", "description": "The same, for 90 days.", "set": {"action": "rebuild_summaries", "days": 90}},
                    {"label": "Look up IPs", "description": f"Up to {settings.ip_enrichment_batch_size} more visitor IPs per batch, within the day's lookups.", "set": {"action": "enrich_ips", "batches": 2}},
                ],
            }]
        funnels = member_funnels(db, member).get("funnels", [])
        if topic == "funnel":
            return [ask.funnel_question(funnels), ask.period_question()]
        return [ask.funnel_question(funnels, new_option=True), ask.goal_question(goal_paths(db))]

    questions = await run(work)
    return answer("The user's choices. Each option's set holds the arguments it stands for.", {"ask": questions})


# ── Traffic ───────────────────────────────────────────────────────────────────


@tool("read", "Overview")
@asks
async def overview(days: Days = None, start: Start = None, end: End = None, daily: Annotated[bool, Field(description="Add page views per day by visitor kind.")] = False) -> CallToolResult:
    """The Overview screen: page views, unique visitors, humans and bots by kind, conversions and their rate, each with the period before for change; top sources and campaigns."""
    p = need_period(days, start, end)
    before = p.previous()
    analytics_service, reports_service = _services()

    def work(db: Any) -> dict[str, Any]:
        def summary(q: ask.Period) -> dict[str, Any]:
            s = checked(analytics_service.get_visitor_summary(db, start_date=q.start, end_date=q.end))
            s.pop("top_user_agents", None)
            s.pop("period_days", None)
            return s

        out: dict[str, Any] = {"period": p.as_args(), "now": summary(p), "before": {"period": before.as_args(), **summary(before)}}
        for side in ("now", "before"):
            for key in ("top_sources", "top_campaigns"):
                if side == "before":
                    out[side].pop(key, None)
                else:
                    out[side][key] = out[side][key][:10]
        if daily:
            out["daily"] = checked(reports_service.timeseries(db, p.start, p.end)).get("series", [])
        return out

    return answer(f"Overview for {p.label}.", await run(work))


@tool("read", "Top pages")
@asks
async def top_pages(
    days: Days = None, start: Start = None, end: End = None,
    domain: Annotated[Optional[str], Field(description="Exact site, e.g. www.getmaxim.ai.")] = None,
    path: Annotated[Optional[str], Field(description="Path contains.")] = None,
    humans_only: bool = True,
    limit: Limit = 25,
) -> CallToolResult:
    """The Pages screen: page views and unique visitors per page, most viewed first."""
    p = need_period(days, start, end)
    _, reports_service = _services()
    data = await run(lambda db: checked(reports_service.top_pages(db, p.start, p.end, humans_only=humans_only, domain=domain, path=path, limit=limit)))
    return answer(f"Top pages for {p.label}{'' if humans_only else ', bots included'}.", data)


@tool("read", "Channels")
@asks
async def channels(days: Days = None, start: Start = None, end: End = None) -> CallToolResult:
    """The Channels screen: human page views, visitors and leads by channel (Search, AI assistants, Social, Referral, Paid, Direct, Internal), with each channel's top sources."""
    p = need_period(days, start, end)
    _, reports_service = _services()

    def work(db: Any) -> dict[str, Any]:
        data = checked(reports_service.channels(db, p.start, p.end))
        for c in data.get("channels", []):
            c["sources"] = c.get("sources", [])[:8]
        return data

    return answer(f"Channels for {p.label}.", await run(work))


@tool("read", "AI referrals")
@asks
async def ai_referrals(days: Days = None, start: Start = None, end: End = None, daily: bool = False) -> CallToolResult:
    """The AI referrals screen: visits sent by AI assistants, by assistant and landing page, and the leads they brought (masked)."""
    p = need_period(days, start, end)
    _, reports_service = _services()

    def work(db: Any) -> dict[str, Any]:
        data = checked(reports_service.ai_referrals(db, p.start, p.end))
        data["pages"] = data.get("pages", [])[:25]
        data["leads"] = mask_rows(data.get("leads", []))
        if not daily:
            data.pop("daily", None)
        return data

    return answer(f"AI referrals for {p.label}.", await run(work))


@tool("read", "Companies")
@asks
async def companies(days: Days = None, start: Start = None, end: End = None, limit: Limit = 25) -> CallToolResult:
    """The Companies screen: organisations behind human visits (from IP lookups; ISPs, hosting, VPNs and proxies left out), with how much of the traffic could be looked up."""
    p = need_period(days, start, end)
    _, reports_service = _services()

    def work(db: Any) -> dict[str, Any]:
        data = checked(reports_service.companies(db, p.start, p.end, limit=limit))
        for c in data.get("companies", []):
            c["pages"] = c.get("pages", [])[:5]
        return data

    return answer(f"Companies for {p.label}.", await run(work))


@tool("read", "Tracking health")
async def tracking_health() -> CallToolResult:
    """The Tracking health screen: when each site and tracking ID last sent a page view (live: in the last day, quiet: the last week, stale: older)."""
    _, reports_service = _services()
    return answer("Tracking health now.", await run(lambda db: checked(reports_service.tracking_health(db))))


@tool("read", "Sessions, people or live events")
@asks
async def list_activity(
    view: Annotated[Literal["sessions", "people", "events"], Field(description="sessions: the Sessions screen; people: the Users screen; events: the newest tracking events (Live events, no period).")],
    days: Days = None, start: Start = None, end: End = None,
    visitor: Annotated[Optional[Literal["human", "bot"]], Field(description="sessions, people.")] = None,
    q: Annotated[Optional[str], Field(description="people: client ID, email or name contains.")] = None,
    converted: Annotated[bool, Field(description="people: only those who submitted a form.")] = False,
    source: Annotated[Optional[str], Field(description="people: a visit's source contains.")] = None,
    country: Annotated[Optional[str], Field(description="sessions: two-letter code.")] = None,
    referrer: Annotated[Optional[str], Field(description="sessions: entry referrer contains, or direct.")] = None,
    limit: Limit = 25,
    offset: Offset = 0,
) -> CallToolResult:
    """Sessions (newest first), people by client ID (masked), or the live event stream (heartbeats left out; form answers left out)."""
    analytics_service, _ = _services()
    if view == "events":
        rows = await run(lambda db: analytics_service.get_live_events(db, limit=limit))
        return answer("The newest tracking events.", {"events": mask_rows(rows), "shown": len(rows)})
    p = need_period(days, start, end)

    def work(db: Any) -> dict[str, Any]:
        if view == "sessions":
            data = checked(analytics_service.list_sessions(db, limit=limit, offset=offset, start_date=p.start, end_date=p.end, visitor=visitor, country=country, referrer=referrer))
            rows = [{k: v for k, v in s.items() if k != "ip_address"} for s in data.get("sessions", [])]
            return {"sessions": rows, **paged(rows, data.get("total_count"), limit, offset)}
        data = checked(analytics_service.list_unified_users(db, limit=limit, offset=offset, start_date=p.start, end_date=p.end, q=q, converted=converted, source=source, visitor=visitor))
        rows = mask_rows(data.get("users", []))
        return {"people": rows, **paged(rows, data.get("total_count"), limit, offset)}

    return answer(f"{view.capitalize()} active {p.label}.", await run(work))


@tool("read", "One person or session")
async def get_visitor(
    id: Annotated[str, Field(description="A client ID (a person) or a session ID.", min_length=4, max_length=200)],
    limit: Annotated[int, Field(ge=1, le=300, description="Timeline items.")] = 100,
    offset: Offset = 0,
) -> CallToolResult:
    """One person by client ID: attribution, sessions, every form they submitted with what they typed, and their timeline (paged, oldest first). Or one session by its ID. Shows names and emails in full."""
    analytics_service, _ = _services()

    def work(db: Any) -> Any:
        from app.models.visit import VisitSession

        session = db.query(VisitSession).filter(VisitSession.id == id).first()
        if session is not None and session.client_id != id:
            data = checked(analytics_service.get_session_detail(db, id))
            info = {k: v for k, v in (data.get("session") or {}).items() if k != "ip_address"}
            timeline = data.get("timeline", [])
            return "session", {"session": info, "timeline": timeline[offset:offset + limit], **paged(timeline[offset:offset + limit], len(timeline), limit, offset)}
        attribution = analytics_service.get_conversion_attribution(db, id)
        if attribution.get("status") == "no_visits" and not analytics_service.get_journey_form_fills(db, id):
            return None
        sessions = (
            db.query(VisitSession).filter(VisitSession.client_id == id).order_by(VisitSession.first_visit.desc()).limit(20).all()
        )
        lead = analytics_service.get_lead_detail(db, id, limit=limit, offset=offset)
        if lead.get("error"):
            journey = checked(analytics_service.get_journey_timeline(db, id, limit=limit, offset=offset))
            lead = {}
        else:
            journey = checked(lead.pop("journey"))
        attribution.pop("conversions", None)  # the form fills below hold them in full
        timeline = journey.get("timeline", [])
        return "person", {
            "client_id": id,
            "attribution": attribution,
            "sessions": [
                {"session_id": s.id, "first_visit": s.first_visit, "last_visit": s.last_visit, "visit_count": s.visit_count, "country": s.country, "city": s.city}
                for s in sessions
            ],
            **({"lead": lead} if lead else {}),
            "timeline": timeline,
            **paged(timeline, journey.get("total_count"), limit, offset),
        }

    found = await run(work)
    if found is None:
        return failure(f"No person or session {id!r}. Client IDs and session IDs are in list_activity, list_journeys and list_leads.")
    kind, data = found
    return answer(f"The {kind}, in full.", data)


# ── Conversion ────────────────────────────────────────────────────────────────


@tool("read", "Journeys")
@asks
async def list_journeys(
    days: Days = None, start: Start = None, end: End = None,
    target_path: Annotated[Optional[str], Field(description="Paths the journey went through; comma-separated means all of them.")] = None,
    captured_only: Annotated[bool, Field(description="Only journeys with a form submission.")] = False,
    source: Annotated[Optional[str], Field(description="First-touch source (direct for none).")] = None,
    campaign: Annotated[Optional[str], Field(description="First-touch campaign (none for none).")] = None,
    sort: Literal["last_seen", "first_seen", "visit_count", "form_fill_count"] = "last_seen",
    order: Literal["asc", "desc"] = "desc",
    limit: Limit = 25,
    offset: Offset = 0,
) -> CallToolResult:
    """The Journeys screen: each person's path from first touch to conversion, active in the period (masked)."""
    p = need_period(days, start, end)
    analytics_service, _ = _services()

    def work(db: Any) -> dict[str, Any]:
        data = checked(analytics_service.list_journey_summaries(
            db, target_path=target_path, with_captured_only=captured_only, start_date=p.start, end_date=p.end,
            limit=limit, offset=offset, source=source, campaign=campaign, sort=sort, order=order,
        ))
        rows = mask_rows(data.get("journeys", []))
        for r in rows:
            seq = r.get("path_sequence") or ""
            if len(seq) > 400:
                r["path_sequence"] = seq[:400] + "…"
        return {"journeys": rows, **paged(rows, data.get("total_count"), limit, offset)}

    return answer(f"Journeys active {p.label}.", await run(work))


@tool("read", "Leads")
@asks
async def list_leads(
    days: Days = None, start: Start = None, end: End = None,
    q: Annotated[Optional[str], Field(description="Name, email or a form answer (e.g. a company) contains.")] = None,
    captured_path: Annotated[Optional[str], Field(description="Form page path starts with, e.g. /demo.")] = None,
    source: Optional[str] = None,
    medium: Optional[str] = None,
    campaign: Optional[str] = None,
    limit: Limit = 25,
    offset: Offset = 0,
) -> CallToolResult:
    """The Leads screen: form submissions, newest first, with first-touch source and the company they typed (names and emails masked)."""
    p = need_period(days, start, end)
    analytics_service, _ = _services()

    def work(db: Any) -> dict[str, Any]:
        data = checked(analytics_service.list_leads(
            db, q=q, captured_path=captured_path, source=source, medium=medium, campaign=campaign,
            start_date=p.start, end_date=p.end, limit=limit, offset=offset,
        ))
        rows = mask_rows(data.get("leads", []))
        return {"leads": rows, **paged(rows, data.get("total_count"), limit, offset)}

    return answer(f"Leads seen {p.label}.", await run(work))


def _one_funnel(config: dict[str, Any], key: Optional[str]) -> Optional[dict[str, Any]]:
    return next((f for f in config.get("funnels", []) if (f.get("key") or f.get("label")) == key), None)


@tool("read", "Funnels")
@asks
async def funnels(
    days: Days = None, start: Start = None, end: End = None,
    funnel: Annotated[Optional[str], Field(description="A funnel's key: its stages and the time between them. Leave out for every funnel's stages.")] = None,
    step: Annotated[Optional[int], Field(ge=0, le=20, description="With funnel and people: the step (0 = first).")] = None,
    people: Annotated[Optional[Literal["reached", "dropped"]], Field(description="List who reached the step, or who reached it and went no further (masked).")] = None,
    limit: Limit = 25,
    offset: Offset = 0,
) -> CallToolResult:
    """The Funnels screen, with the member's own funnels: each funnel's stages, counts and step rates; for one funnel also the time each step takes; and who reached or dropped off at a step."""
    member = current_member()
    analytics_service, _ = _services()
    config = await run(lambda db: member_funnels(db, member))
    if (people is not None or step is not None) and not funnel:
        raise _Ask([ask.funnel_question(config.get("funnels", []))])
    p = need_period(days, start, end)
    chosen = _one_funnel(config, funnel) if funnel else None
    if funnel and chosen is None:
        keys = [f.get("key") for f in config.get("funnels", [])]
        return failure(f"No funnel {funnel!r}. Yours: {', '.join(map(str, keys)) or 'none'}.")
    if people and step is None:
        return failure("Say which step (0 = the first).")

    def work(db: Any) -> dict[str, Any]:
        if not chosen:
            return {"period": p.as_args(), **checked(analytics_service.get_funnel_summary(db, start_date=p.start, end_date=p.end, config=config))}
        if people:
            get = analytics_service.get_funnel_stage_users if people == "reached" else analytics_service.get_funnel_dropoffs
            data = get(db, funnel_key=funnel, step_index=step, config=config, start_date=p.start, end_date=p.end, limit=limit, offset=offset)
            if data.get("error") == "invalid_step":
                raise Refused(f"That funnel has {len(chosen.get('steps', []))} steps: step is 0 to {len(chosen.get('steps', [])) - 1}.")
            checked(data)
            rows = mask_rows(data.get("users", []))
            return {"funnel": funnel, "step": step, "people": people, "rows": rows, **paged(rows, data.get("total"), limit, offset)}
        summary = checked(analytics_service.get_funnel_summary(db, start_date=p.start, end_date=p.end, config={"funnels": [chosen]}))
        timing = checked(analytics_service.get_funnel_time_metrics(db, funnel_key=funnel, config=config, start_date=p.start, end_date=p.end, max_rows=5000))
        return {"period": p.as_args(), **(summary.get("funnels") or [{}])[0], "steps": chosen.get("steps"), "timing": timing.get("transitions", [])}

    return answer(f"Funnels for {p.label}.", await run(work))


@tool("change", "Change a funnel")
async def edit_funnel(
    action: Annotated[Literal["add", "change", "remove"], Field(description="add a funnel, change one (label and/or steps), or remove one.")],
    funnel: Annotated[Optional[str], Field(description="The funnel's key (change, remove; add: optional, made from the label).", max_length=80)] = None,
    label: Annotated[Optional[str], Field(max_length=120)] = None,
    steps: Annotated[Optional[list[dict[str, Any]]], Field(description='In order: {"label", "type": "page"|"event", "path" (prefix, starts with /), "event_type" (event: form_submit)}.', max_length=10)] = None,
    decidedBy: Annotated[Optional[Literal["user", "claude"]], Field(description="Who chose the funnel and its steps. user: they did, or their request said. claude: they told you to choose. Leave out until you've asked: you get the questions and nothing is saved.")] = None,
) -> CallToolResult:
    """Adds, changes or removes one of the member's own funnels (the Funnels screen's editor). The others stay as they are."""
    member = current_member()
    from app.api.analytics import FunnelDefinition

    if decidedBy is None:
        def questions(db: Any) -> list[dict[str, Any]]:
            fs = member_funnels(db, member).get("funnels", [])
            return [ask.funnel_question(fs, new_option=True)] + ([ask.goal_question(goal_paths(db))] if action != "remove" else [])

        return answer("A choice for the user first.", ask.asking(await run(questions), "Nothing was saved."))

    def work(db: Any) -> dict[str, Any]:
        analytics_service, _ = _services()
        current = json.loads(json.dumps(member_funnels(db, member)))  # a copy: the default config is shared
        fs: list[dict[str, Any]] = current.setdefault("funnels", [])
        index = next((i for i, f in enumerate(fs) if (f.get("key") or f.get("label")) == funnel), None) if funnel else None
        if action in ("change", "remove") and index is None:
            raise Refused(f"No funnel {funnel!r}. Yours: {', '.join(str(f.get('key')) for f in fs) or 'none'}.")
        if action == "remove":
            removed = fs.pop(index)  # type: ignore[arg-type]
            result: dict[str, Any] = {"removed": removed}
        else:
            base = fs[index] if index is not None else {}
            if action == "add":
                if not label or not steps:
                    raise Refused("A new funnel needs a label and its steps.")
                key = funnel or "_".join("".join(c if c.isalnum() else " " for c in label.lower()).split())[:60] or "funnel"
                if any(f.get("key") == key for f in fs):
                    raise Refused(f"There is already a funnel {key!r}: change it, or give another key.")
                base = {"key": key}
            definition = {"key": base.get("key") or funnel, "label": label or base.get("label"), "steps": steps if steps is not None else base.get("steps")}
            try:
                checked_def = FunnelDefinition(**definition).model_dump()
            except ValidationError as err:
                raise Refused("That funnel isn't valid: " + "; ".join(f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in err.errors()[:5])) from None
            if not checked_def["steps"]:
                raise Refused("A funnel needs at least one step.")
            for s in checked_def["steps"]:
                if not str(s["path"]).startswith("/"):
                    raise Refused(f"Step {s['label']!r}: a path starts with /.")
                if s["type"] == "event" and not s.get("event_type"):
                    s["event_type"] = "form_submit"
            if index is None:
                fs.append(checked_def)
            else:
                fs[index] = checked_def
            result = {"saved": checked_def}
        user = member_user(db, member) or _sign_in(db, member)
        analytics_service.save_funnel_config(db, user.id, current)
        logger.info("Funnel changed through Claude", action=action, funnel=funnel or result.get("saved", {}).get("key"), member=member.id, decided_by=decidedBy)
        result["funnels"] = [f.get("key") for f in fs]
        return result

    data = await run(work, write=True)
    verb = {"add": "Added", "change": "Changed", "remove": "Removed"}[action]
    return answer(f"{verb}. The Funnels screen shows it for {member.name}.", data)


def _sign_in(db: Any, member: HubMember) -> Any:
    """Their first change through Claude makes their CrawlDoctor account, as their first hub sign-in would."""
    from app.services.auth import AuthService

    user = asyncio.run(AuthService().sync_hub_user(db, {"id": member.id, "email": member.email, "name": member.name, "role": member.role}))
    if not user.is_active:
        raise Refused("Your CrawlDoctor account is turned off.")
    return user


# ── Export ────────────────────────────────────────────────────────────────────


@tool("read", "Export a CSV")
@asks
async def export(
    kind: Literal["leads", "journeys", "visits", "events"],
    days: Days = None, start: Start = None, end: End = None,
    q: Annotated[Optional[str], Field(description="leads: as list_leads.")] = None,
    captured_path: Annotated[Optional[str], Field(description="leads.")] = None,
    target_path: Annotated[Optional[str], Field(description="journeys.")] = None,
    captured_only: Annotated[bool, Field(description="journeys.")] = False,
    source: Annotated[Optional[str], Field(description="leads, journeys.")] = None,
    medium: Annotated[Optional[str], Field(description="leads.")] = None,
    campaign: Annotated[Optional[str], Field(description="leads, journeys.")] = None,
) -> CallToolResult:
    """A download link and curl command for the CSV the screens export (all columns, people in full). Works for a few minutes, for you only. Run the curl command, then tell the user where the file is."""
    p = need_period(days, start, end)
    member = current_member()
    filters = {k: v for k, v in {"q": q, "captured_path": captured_path, "target_path": target_path, "captured_only": captured_only or None, "source": source, "medium": medium, "campaign": campaign}.items() if v}
    filters.update(p.as_args())
    token, expires = exports.sign(kind, member.id, filters)
    url = exports.link(token)
    name = f"crawldoctor_{kind}_{filters['start']}_to_{filters['end']}.csv"
    logger.info("Export link made for Claude", kind=kind, member=member.id)
    return answer(f"A download link for {kind}, {p.label}.", {
        "curl": f'curl -fsSL -o "{name}" "{url}"',
        "expiresAt": datetime.fromtimestamp(expires, timezone.utc).isoformat(),
        "note": "Visits and events over long periods are large; the file streams.",
    })


# ── Maintenance (admins) ──────────────────────────────────────────────────────

_enriching = threading.Lock()


def _admin(member: HubMember) -> None:
    if member.role != "admin":
        raise Refused("Only GTM Hub admins can run maintenance, as on the dashboard.")


@tool(
    "delete",
    "Rebuild summaries or look up IPs (admins)",
    when=[rule("dryRun", "read", is_=True), rule("action", "outside", is_="enrich_ips")],
    preview={"args": {"dryRun": True}},
)
async def maintenance(
    action: Annotated[Literal["rebuild_summaries", "enrich_ips"], Field(description="rebuild_summaries: recompute lead and journey summaries of people with form fills in the last days (replaces them). enrich_ips: look up more visitor IPs with the IP lookup service (sends visitors' IPs to it, uses the day's lookups).")],
    days: Annotated[Optional[int], Field(ge=1, le=365, description="rebuild_summaries.")] = None,
    batches: Annotated[Optional[int], Field(ge=1, le=10, description=f"enrich_ips: batches of {settings.ip_enrichment_batch_size} IPs.")] = None,
    dryRun: Annotated[bool, Field(description="Only show what it would do.")] = False,
) -> CallToolResult:
    """Admins only. What the Overview's 'Rebuild summaries' does, and the IP lookup backfill. dryRun shows what would happen without doing it."""
    member = current_member()
    _admin(member)
    if action == "rebuild_summaries":
        if days is None:
            raise _AskOut("days")
        since = datetime.now(timezone.utc) - timedelta(days=days)
        from app.background.jobs.recompute_journey import RecomputeJourney

        payloads = await run(lambda db: RecomputeJourney().sweep(db, since))
        if dryRun:
            return answer(f"Would rebuild the summaries of {len(payloads)} people with form fills since {since.date().isoformat()}.", {"people": len(payloads), "days": days})
        from app.background.runner import job_runner

        queued = 0
        for payload in payloads:
            if await job_runner.enqueue("recompute_journey", payload, dedup_key=payload.get("client_id")):
                queued += 1
        logger.info("Summaries rebuilt through Claude", days=days, people=len(payloads), queued=queued, member=member.id)
        return answer(f"Rebuilding the summaries of {len(payloads)} people in the background ({queued} queued; the rest were already queued).", {"people": len(payloads), "queued": queued})

    if batches is None:
        raise _AskOut("batches")
    from app.services.ip_enrichment import IpEnrichmentService

    def status(db: Any) -> dict[str, Any]:
        service = IpEnrichmentService()
        paused = service._paused_until(db)
        used = service._lookups_today(db)
        return {
            "coverage": service.get_coverage_stats(db),
            "lookups_today": used,
            "daily_limit": service._daily_limit(),
            "paused_until": paused.isoformat() if paused else None,
            "running": _enriching.locked(),
        }

    state = await run(status)
    if dryRun:
        left = max(state["daily_limit"] - state["lookups_today"], 0)
        would = min(left, batches * settings.ip_enrichment_batch_size)
        return answer(f"Would look up up to {would} visitor IPs now ({left} lookups left today).", state)
    if not _enriching.acquire(blocking=False):
        return failure("A look-up is already running on this worker. Check it with dryRun in a few minutes.", state)

    def backfill() -> None:
        from app.database import SessionLocal

        db = SessionLocal()
        try:
            result = IpEnrichmentService().run_backfill(db, max_batches=batches)
            logger.info("IP look-up through Claude finished", member=member.id, **result)
        except Exception as err:
            logger.error("IP look-up through Claude failed", error=type(err).__name__)
        finally:
            db.close()
            _enriching.release()

    # It runs for minutes at the service's rate limit: in its own thread, off the tracker's loop.
    threading.Thread(target=backfill, name="claude-ip-lookup", daemon=True).start()
    logger.info("IP look-up started through Claude", batches=batches, member=member.id)
    return answer(f"Looking up up to {batches * settings.ip_enrichment_batch_size} visitor IPs in the background (about one a second). Check with dryRun.", state)


class _AskOut(Refused):
    def __init__(self, arg: str) -> None:
        super().__init__(
            "Say how many days to rebuild (the Overview's menu does 30); ask the user." if arg == "days"
            else f"Say how many batches of {settings.ip_enrichment_batch_size} IPs (the day allows {settings.ip_enrichment_daily_limit} lookups); ask the user."
        )
